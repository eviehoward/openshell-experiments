"""OpenAI-compatible Chat Completions client for PR review inference."""

import os
import time
import logging
import sqlite3
from contextlib import closing

from openai import BadRequestError, OpenAI


DEFAULT_ENMAAS_BASE_URL = "https://api.enmaas.devshift.net/v1"
log = logging.getLogger(__name__)


class ReviewModelError(RuntimeError):
    """Raised when the review model request or response is invalid."""


class ReviewTruncated(ReviewModelError):
    """The model exhausted its generation budget."""


def _stream_options_supported(base_url: str, rejected: bool = False) -> bool:
    state_dir = os.environ.get("REVIEW_STATE_DIR")
    if state_dir is None:
        return not rejected
    path = os.path.join(state_dir, "enmaas-budget.sqlite3")
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS unsupported_stream_options (base_url TEXT PRIMARY KEY)")
        if rejected:
            db.execute("INSERT OR IGNORE INTO unsupported_stream_options VALUES (?)", (base_url,))
            return False
        return db.execute(
            "SELECT 1 FROM unsupported_stream_options WHERE base_url = ?", (base_url,)
        ).fetchone() is None


def _reserve_request() -> None:
    state_dir = os.environ.get("REVIEW_STATE_DIR")
    if state_dir is None:
        return
    limit = int(os.environ["ENMAAS_REQUESTS_PER_HOUR"])
    path = os.path.join(state_dir, "enmaas-budget.sqlite3")
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS requests (started_at REAL NOT NULL)")
        now = time.time()
        db.execute("DELETE FROM requests WHERE started_at <= ?", (now - 3600,))
        count = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        if count >= limit:
            log.info("Hourly EnMaaS request budget exhausted. Deferring review.")
            raise SystemExit(75)
        db.execute("INSERT INTO requests VALUES (?)", (now,))


def generate_review(prompt: str, model: str, timeout: int, max_output_tokens: int | None = 4096) -> str:
    """Generate a review with EnMaaS and return the model's text output."""
    base_url = os.environ.get("OPENAI_BASE_URL", DEFAULT_ENMAAS_BASE_URL).rstrip("/")
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()

    if not api_key:
        raise ReviewModelError("OPENAI_API_KEY is required by the attached EnMaaS provider.")
    if not model:
        raise ReviewModelError("A review model ID is required.")

    client = OpenAI(
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
        max_retries=0,
    )
    started_at = time.monotonic()
    request_kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "stream": True,
    }
    if _stream_options_supported(base_url):
        request_kwargs["stream_options"] = {"include_usage": True}
    if max_output_tokens is not None:
        request_kwargs["max_tokens"] = max_output_tokens
    _reserve_request()
    try:
        stream = client.chat.completions.create(**request_kwargs)
    except BadRequestError as error:
        error_text = str(error).lower()
        if "stream_options" not in request_kwargs or ("stream_options" not in error_text and "include_usage" not in error_text):
            raise
        log.warning("EnMaaS does not support stream usage metadata; continuing without it.")
        _stream_options_supported(base_url, rejected=True)
        request_kwargs.pop("stream_options")
        _reserve_request()
        stream = client.chat.completions.create(**request_kwargs)

    content_parts: list[str] = []
    finish_reason = None
    usage = None

    for event in stream:
        if time.monotonic() - started_at >= timeout:
            raise ReviewModelError("Model response exceeded review_timeout_seconds.")
        if getattr(event, "usage", None) is not None:
            usage = event.usage

        choices = getattr(event, "choices", None)
        if not choices:
            continue

        choice = choices[0]
        if getattr(choice, "finish_reason", None):
            finish_reason = choice.finish_reason

        delta = getattr(choice, "delta", None)
        content = getattr(delta, "content", None)
        if isinstance(content, str):
            content_parts.append(content)

    elapsed = time.monotonic() - started_at
    log.info(
        "EnMaaS stream finished in %.1fs: finish_reason=%s, prompt_tokens=%s, "
        "completion_tokens=%s, total_tokens=%s, reasoning_tokens=%s, visible_chars=%d",
        elapsed,
        finish_reason,
        getattr(usage, "prompt_tokens", None),
        getattr(usage, "completion_tokens", None),
        getattr(usage, "total_tokens", None),
        getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None),
        sum(map(len, content_parts)),
    )

    if finish_reason == "length":
        raise ReviewTruncated("Model response was truncated before the review completed.")
    if finish_reason != "stop":
        raise ReviewModelError(f"Model response did not complete successfully: {finish_reason!r}.")

    content = "".join(content_parts)
    if not content.strip():
        raise ReviewModelError("Model response was empty.")

    return content
