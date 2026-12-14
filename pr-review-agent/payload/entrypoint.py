#!/usr/bin/env python3
"""Main polling loop for the PR review agent."""
import logging
import os
import json
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("entrypoint")

PAYLOAD_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(PAYLOAD_DIR, "lib"))

from config import load_config
from github import list_open_prs, should_skip_pr, get_prior_reviews
from repos import clone_or_fetch
from state import (
    cleanup,
    get_failure_count,
    is_reviewed,
    mark_reviewed,
    record_failure,
    retry_cap_exceeded,
)

STATE_DIR = "/sandbox/pr-review-agent/state"
REPOS_BASE = "/sandbox/pr-review-agent/repos"
HEARTBEAT_FILE = os.path.join(STATE_DIR, "heartbeat")

CONFIG_FALLBACK = "/app/pr-review-agent/config.yaml"

in_flight: set[tuple] = set()
in_flight_lock = threading.Lock()
state_write_lock = threading.Lock()

BOT_LOGIN: str | None = None
review_cfg: dict = {}
max_outstanding: int
executor: ThreadPoolExecutor

# Remember the failure count last reconciled for each key. A new failed attempt
# may have posted successfully despite a lost response, so it needs a recheck.
_heal_checked: dict[tuple, int] = {}


def handle_signal(sig, frame):
    log.info("Received signal %d, shutting down.", sig)
    sys.exit(0)


def run_review_subprocess(
    org: str, repo: str, pr_number: int, head_sha: str, review_timeout: int,
    log_prefix: str = "review",
) -> bool | None:
    try:
        proc = subprocess.Popen(
            ["python3", os.path.join(PAYLOAD_DIR, "review.py"),
             org, repo, str(pr_number), head_sha],
            stdout=None,  # inherit — review.py logs flow straight to pod stdout in real time
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={**os.environ, "REPOS_BASE": REPOS_BASE,
                 "REVIEW_LOG_PREFIX": log_prefix,
                 "REVIEW_STATE_DIR": STATE_DIR,
                 "ENMAAS_REQUESTS_PER_HOUR": str(review_cfg.get("enmaas_requests_per_hour", 10)),
                 "LOG_LEVEL": os.environ.get("LOG_LEVEL", "INFO")},
        )
        try:
            _, stderr = proc.communicate(timeout=review_timeout + 30)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            log.error("Review subprocess timed out for %s/%s#%s.", org, repo, pr_number)
            return False
        if proc.returncode == os.EX_TEMPFAIL:
            return None
        if proc.returncode != 0:
            if stderr:
                log.error("[review stderr]\n%s", stderr)
            return False
        return True
    except Exception as e:
        log.error("Review subprocess error for %s/%s#%s: %s", org, repo, pr_number, e)
        return False


def _review_and_record(
    key: tuple, org: str, repo: str, pr_number: int, head_sha: str,
    review_timeout: int, max_retries: int,
) -> None:
    log_prefix = f"{org}/{repo}#{pr_number}"
    try:
        ok = run_review_subprocess(org, repo, pr_number, head_sha, review_timeout, log_prefix)
        if ok is None:
            return
        if ok:
            with state_write_lock:
                mark_reviewed(STATE_DIR, org, repo, pr_number, head_sha)
            log.info("OK %s/%s#%s reviewed.", org, repo, pr_number)
        else:
            with state_write_lock:
                record_failure(STATE_DIR, org, repo, pr_number, head_sha)
            count = get_failure_count(STATE_DIR, org, repo, pr_number, head_sha)
            log.error(
                "ERROR %s/%s#%s: review failed. Attempt %d/%d.",
                org, repo, pr_number, count, max_retries,
            )
    finally:
        with in_flight_lock:
            in_flight.discard(key)


def _poll_one_repo(r: dict, review_timeout: int, max_retries: int) -> None:
    org = r["org"]
    repo = r["repo"]
    ignore_drafts = r.get("ignore_drafts", True)
    ignore_labels = r.get("ignore_labels", [])

    log.info("Polling %s/%s...", org, repo)

    try:
        clone_or_fetch(org, repo, REPOS_BASE)
    except Exception as e:
        log.error("Fetch failed for %s/%s: %s", org, repo, e)
        return

    try:
        prs = list_open_prs(org, repo, ignore_drafts=False)
    except Exception as e:
        log.error("list_open_prs failed for %s/%s: %s", org, repo, e)
        return

    baseline_dir = os.path.join(STATE_DIR, "baselines", org.lower())
    os.makedirs(baseline_dir, exist_ok=True)
    baseline_path = os.path.join(baseline_dir, f"{repo.lower()}.json")
    if not os.path.exists(baseline_path):
        baseline = {} if r.get("backfill", False) else {
            str(pr["number"]): pr["head_sha"] for pr in prs
        }
        with open(baseline_path + ".tmp", "w") as f:
            json.dump(baseline, f)
        os.replace(baseline_path + ".tmp", baseline_path)
    with open(baseline_path) as f:
        baseline = json.load(f)

    for pr in prs:
        with in_flight_lock:
            if len(in_flight) >= max_outstanding:
                return
        if ignore_drafts and pr["draft"]:
            continue
        if not r.get("backfill", False) and baseline.get(str(pr["number"])) == pr["head_sha"]:
            continue
        pr_number = pr["number"]
        head_sha = pr["head_sha"]
        pr_title = pr["title"]

        if is_reviewed(STATE_DIR, org, repo, pr_number, head_sha):
            log.debug("SKIP %s/%s#%s: already reviewed at %s",
                      org, repo, pr_number, head_sha[:8])
            continue

        try:
            if should_skip_pr(org, repo, pr_number, ignore_labels):
                log.info("SKIP %s/%s#%s: ignored label.", org, repo, pr_number)
                continue
        except Exception as e:
            log.warning("Label check failed for %s/%s#%s: %s", org, repo, pr_number, e)

        # Heal state after sandbox restart: if the agent already posted a review
        # on this exact SHA (matched by the authenticated GitHub login, not just
        # any reviewer), mark it locally and skip without re-posting.
        # Check once per failure count to avoid burning API rate limit every cycle.
        key = (org, repo, pr_number, head_sha)
        with in_flight_lock:
            if key in in_flight:
                continue
        failures = get_failure_count(STATE_DIR, org, repo, pr_number, head_sha)
        if _heal_checked.get(key) != failures:
            try:
                prior = get_prior_reviews(org, repo, pr_number)
                _heal_checked[key] = failures
                if BOT_LOGIN and any(
                    rev.get("commit_id") == head_sha
                    and rev.get("user", {}).get("login") == BOT_LOGIN
                    for rev in prior
                ):
                    log.info(
                        "SKIP %s/%s#%s: agent review already posted at %s — healing state.",
                        org, repo, pr_number, head_sha[:8],
                    )
                    with state_write_lock:
                        mark_reviewed(STATE_DIR, org, repo, pr_number, head_sha)
                    continue
            except Exception as e:
                log.warning("Prior review check failed for %s/%s#%s: %s — deferring.",
                            org, repo, pr_number, e)
                continue

        if retry_cap_exceeded(STATE_DIR, org, repo, pr_number, head_sha, max_retries):
            log.debug("SKIP %s/%s#%s: retry cap exceeded for %s",
                      org, repo, pr_number, head_sha[:8])
            continue

        with in_flight_lock:
            # A worker may have finished since the first reviewed-state check.
            if key in in_flight or is_reviewed(STATE_DIR, org, repo, pr_number, head_sha):
                continue
            in_flight.add(key)

        log.info("Submitting review %s/%s#%s: %s", org, repo, pr_number, pr_title)

        executor.submit(
            _review_and_record,
            key, org, repo, pr_number, head_sha,
            review_timeout, max_retries,
        )


def main() -> int:
    global BOT_LOGIN, review_cfg, max_outstanding, executor

    log_level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(
        stream=sys.stdout,
        level=log_level,
        format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    signal.signal(signal.SIGTERM, handle_signal)

    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(REPOS_BASE, exist_ok=True)

    log.info("PR Review Agent starting.")

    try:
        _whoami = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True, text=True, check=True,
        )
        BOT_LOGIN = _whoami.stdout.strip()
        log.info("GitHub identity: @%s", BOT_LOGIN)
    except Exception as _e:
        detail = str(_e)
        if isinstance(_e, subprocess.CalledProcessError) and _e.stderr:
            detail += f"\n{_e.stderr.strip()}"
        log.error(
            "GitHub provider validation failed. Ensure github-pr-reviewer is attached and its token is valid.\n%s",
            detail,
        )
        return 1

    try:
        config = load_config(CONFIG_FALLBACK)
    except (ValueError, FileNotFoundError) as e:
        log.error("Config error: %s", e)
        return 1

    repos = config.get("repos", [])
    polling_interval = config.get("polling_interval_seconds", 120)
    review_cfg = config.get("review_settings", {})
    max_concurrent = review_cfg.get("max_concurrent_reviews", 3)
    max_outstanding = max_concurrent + review_cfg.get("max_queued_reviews", 3)

    executor = ThreadPoolExecutor(max_workers=max_concurrent)

    log.info("Performing initial clone of %d repo(s)...", len(repos))
    for r in repos:
        try:
            clone_or_fetch(r["org"], r["repo"], REPOS_BASE)
        except Exception as e:
            log.warning("Initial clone failed for %s/%s: %s", r["org"], r["repo"], e)

    # ── Main polling loop ─────────────────────────────────────────────────────────

    log.info("Starting polling loop (interval: %ds).", polling_interval)

    poll_iteration = 0
    while True:
        try:
            with open(HEARTBEAT_FILE, "w") as f:
                f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        except OSError as e:
            log.warning("Failed to write heartbeat: %s", e)

        try:
            config = load_config(CONFIG_FALLBACK)
        except Exception as e:
            log.error("Config reload failed: %s — continuing with previous config.", e)

        repos = config.get("repos", [])
        review_cfg = config.get("review_settings", {})
        polling_interval = config.get("polling_interval_seconds", 120)
        review_timeout = review_cfg.get("review_timeout_seconds", 600)
        max_retries = review_cfg.get("max_retries", 3)

        # Rotate admission priority each poll so a busy repo cannot own every slot.
        if repos:
            offset = poll_iteration % len(repos)
            for r in repos[offset:] + repos[:offset]:
                try:
                    _poll_one_repo(r, review_timeout, max_retries)
                except Exception:
                    log.exception("Unexpected error polling %s/%s.", r["org"], r["repo"])
        poll_iteration += 1

        with state_write_lock:
            cleanup(STATE_DIR, days=30)
        log.info("Cycle complete. Sleeping %ds...", polling_interval)
        time.sleep(polling_interval)


if __name__ == "__main__":
    sys.exit(main())
