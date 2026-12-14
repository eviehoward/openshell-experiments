#!/usr/bin/env python3
"""Per-PR review orchestration. Invoked as a subprocess by entrypoint.py."""
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time

PAYLOAD_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(PAYLOAD_DIR, "lib"))

from contextlib import closing
from itertools import accumulate

from config import load_config
from github import get_pr_diff, get_pr_metadata, post_review
from llm import ReviewTruncated, generate_review
from repos import RepoLockBusy, repo_dir as _repo_dir, repo_lock


def run_git(args, *, timeout):
    # Inherit the review's process group so the parent can cancel Git too.
    return subprocess.run(args, capture_output=True, check=True, timeout=timeout).stdout

log = logging.getLogger(os.environ.get("REVIEW_LOG_PREFIX", "review"))

# ── Cross-file analysis ───────────────────────────────────────────────────────

_EXT_TO_LANG = {
    ".py": "python", ".pyi": "python",
    ".go": "go",
    ".ts": "typescript", ".tsx": "typescript",
    ".js": "typescript", ".jsx": "typescript",
    ".rs": "rust",
}

# Only match public symbols (non-underscore start) on removed (-) diff lines.
_LANG_SYMBOL_RE: dict[str, re.Pattern] = {
    "python":     re.compile(r"^-\s*(?:async\s+)?(?:def|class)\s+([A-Za-z][A-Za-z0-9_]*)"),
    "go":         re.compile(r"^-\s*(?:func|type)\s+([A-Z][A-Za-z0-9_]*)"),
    "typescript": re.compile(r"^-\s*export\s+(?:function|class|const)\s+([A-Za-z][A-Za-z0-9_]*)"),
    "rust":       re.compile(r"^-\s*pub(?:\([^)]*\))?\s+(?:fn|struct|enum|trait|type)\s+([A-Za-z][A-Za-z0-9_]*)"),
}


def extract_changed_symbols(diff: str) -> list[str]:
    """Return public symbols removed/renamed in the diff (- lines only, deduplicated)."""
    symbols: list[str] = []
    current_lang: str | None = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            ext = os.path.splitext(line[6:])[1].lower()
            current_lang = _EXT_TO_LANG.get(ext)
        elif current_lang:
            pattern = _LANG_SYMBOL_RE.get(current_lang)
            if pattern:
                m = pattern.match(line)
                if m:
                    symbols.append(m.group(1))
    return list(dict.fromkeys(symbols))  # deduplicate, preserve insertion order


def _read_file_from_tree(repo_dir_path: str, tree_ish: str, path: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", repo_dir_path, "show", f"{tree_ish}:{path}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return []
    return result.stdout.splitlines()


def _merge_ranges(ranges: list[tuple[int, int]], gap: int = 3) -> list[tuple[int, int]]:
    if not ranges:
        return []
    sorted_ranges = sorted(ranges)
    out = [sorted_ranges[0]]
    for start, end in sorted_ranges[1:]:
        if start <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _extract_snippets(
    file_lines: list[str],
    match_lines: list[int],
    context: int = 10,
    max_lines: int = 30,
    max_line_chars: int = 500,
) -> tuple[list[tuple[int, int]], str]:
    """Return (used_ranges, snippet_text) capped at max_lines. Lines are 1-indexed."""
    n = len(file_lines)
    raw_ranges = [(max(1, ln - context), min(n, ln + context)) for ln in match_lines]
    merged = _merge_ranges(raw_ranges)

    parts: list[str] = []
    used_ranges: list[tuple[int, int]] = []
    total = 0
    truncated = False

    for start, end in merged:
        if total >= max_lines:
            truncated = True
            break
        if end - start + 1 > max_lines - total:
            end = start + (max_lines - total) - 1
            truncated = True
        def format_line(i: int) -> str:
            line = file_lines[i - 1]
            if len(line) > max_line_chars:
                line = line[:max_line_chars] + "... (line truncated)"
            return f"{i:>4} | {line}"

        chunk = "\n".join(format_line(i) for i in range(start, end + 1))
        parts.append(chunk)
        used_ranges.append((start, end))
        total += end - start + 1

    if truncated:
        parts.append("... (truncated, line cap reached)")

    return used_ranges, "\n".join(parts)


def find_related_files(
    symbols: list[str],
    repo_dir_path: str,
    tree_ish: str,
    diff_files: set[str],
    max_files: int,
    grep_timeout: int = 10,
) -> dict[str, list[int]]:
    """Return {filepath: sorted_line_numbers} for files referencing changed symbols."""
    file_hits: dict[str, list[int]] = {}

    for symbol in symbols:
        try:
            result = subprocess.run(
                ["git", "-C", repo_dir_path, "grep", "-wn", "-e", symbol, tree_ish, "--"],
                capture_output=True, text=True,
                timeout=grep_timeout,
            )
        except subprocess.TimeoutExpired:
            log.warning("git grep timed out for symbol %r — skipping.", symbol)
            continue

        if result.returncode not in (0, 1):  # 1 = no matches, not an error
            log.warning("git grep failed for symbol %r — skipping.", symbol)
            continue

        for line in result.stdout.splitlines():
            # Format with tree-ish: <hash>:path:lineno:content
            parts = line.split(":", 3)
            if len(parts) < 4:
                continue
            path, lineno_str = parts[1], parts[2]
            try:
                lineno = int(lineno_str)
            except ValueError:
                continue
            if path in diff_files:
                continue
            file_hits.setdefault(path, []).append(lineno)

    def _is_test(p: str) -> bool:
        return any(seg in p.lower() for seg in ("test", "tests", "spec", "_test."))

    ordered = sorted(file_hits, key=lambda p: (_is_test(p), p))
    return {f: sorted(set(file_hits[f])) for f in ordered[:max_files]}


def build_related_context(
    diff: str,
    repo_dir_path: str,
    tree_ish: str,
    review_cfg: dict,
) -> str:
    """Build the Related files context section; returns '' if disabled or nothing found."""
    if not review_cfg.get("codebase_aware", True):
        return ""

    max_files = review_cfg.get("max_related_files", 10)
    max_lines_per_file = review_cfg.get("max_related_lines_per_file", 30)
    max_lines_total = review_cfg.get("max_related_lines", 300)

    diff_files = {line[6:] for line in diff.splitlines() if line.startswith("+++ b/")}

    symbols = extract_changed_symbols(diff)
    if not symbols:
        log.debug("Cross-file: no changed public symbols found.")
        return ""

    log.info("Cross-file analysis: %d symbol(s): %s", len(symbols), symbols)

    file_hits = find_related_files(
        symbols, repo_dir_path, tree_ish, diff_files, max_files,
    )
    if not file_hits:
        log.debug("Cross-file: no usages found outside the diff.")
        return ""

    sections: list[str] = []
    total_lines = 0

    for path, match_lines in file_hits.items():
        remaining = max_lines_total - total_lines
        if remaining <= 0:
            break
        file_lines = _read_file_from_tree(repo_dir_path, tree_ish, path)
        if not file_lines:
            continue
        ranges, snippet = _extract_snippets(
            file_lines, match_lines,
            context=10,
            max_lines=min(max_lines_per_file, remaining),
        )
        if not ranges:
            continue
        range_str = ", ".join(f"{s}–{e}" for s, e in ranges)
        sections.append(f"\n### {path} (lines {range_str})\n```\n{snippet}\n```")
        total_lines += sum(e - s + 1 for s, e in ranges)

    if not sections:
        return ""

    shown = len(sections)
    dropped = len(file_hits) - shown
    summary = f"{shown} file(s) shown."
    if dropped > 0:
        summary += f" {dropped} file(s) dropped (global line cap reached)."

    header = (
        "## Related files (usages of changed symbols)\n\n"
        "The following files reference symbols that were removed or renamed in this diff "
        "but are not themselves part of the diff. They may contain broken callers. Review "
        f"them to assess cross-file impact.\n\n{summary}"
    )
    return header + "".join(sections)


# ── Review orchestration ──────────────────────────────────────────────────────


def render_instructions(template_path: str, org: str, repo: str,
                         pr_number: int, pr_title: str) -> str:
    with open(template_path) as f:
        t = f.read()
    return (
        t.replace("{{ORG}}", org)
         .replace("{{REPO}}", repo)
         .replace("{{PR_NUMBER}}", str(pr_number))
         .replace("{{PR_TITLE}}", pr_title)
    )


def _limit_context(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "\n[Context truncated]"


def build_context(meta: dict, repo_dir: str, related_context: str = "") -> str:
    parts = ["## PR Description\n\n", _limit_context(meta.get("body") or "(no description)", 4000), "\n"]

    contributing = os.path.join(repo_dir, "CONTRIBUTING.md")
    if os.path.exists(contributing):
        parts.append("\n## CONTRIBUTING.md\n\n")
        with open(contributing) as f:
            parts.append(_limit_context(f.read(4001), 4000))

    if related_context:
        parts.append("\n" + related_context + "\n")

    return "".join(parts)


_FINDINGS_SENTINEL = "<!-- FINDINGS"
_FINDINGS_END = "-->"
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "suggestion": 2}
_CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}
_DEFAULT_COMMENT_PREFIX = "> [!NOTE]\n> ### 🤖 AI PR Review"
_PR_FETCH_TIMEOUT_SECONDS = 15


class PrRevisionChanged(Exception):
    """The PR changed while a review was queued or running."""


def _process_diff(diff: str) -> tuple[str, set[tuple[str, int]]]:
    """Return (annotated_diff, valid_right_lines) in a single pass.

    annotated_diff prefixes each hunk line with its new-file line number so the
    model can reference lines precisely.  valid_right_lines is the set of
    (path, new_file_line) pairs eligible for RIGHT-side inline comments.
    """
    result: list[str] = []
    valid: set[tuple[str, int]] = set()
    current_file: str | None = None
    new_line = 0

    for raw in diff.splitlines(keepends=True):
        s = raw.rstrip("\n")
        if s.startswith("+++ b/"):
            current_file = s[6:]
            new_line = 0
            result.append(raw)
        elif s.startswith(("diff ", "index ", "--- ")):
            result.append(raw)
        elif s.startswith("@@ "):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", s)
            if m:
                new_line = int(m.group(1)) - 1
            result.append(raw)
        elif s.startswith("\\"):
            result.append(raw)
        elif s.startswith("-"):
            result.append(f"[---]{raw}")
        else:  # "+" addition or " " context
            new_line += 1
            result.append(f"[{new_line:>4}]{raw}")
            if current_file is not None:
                valid.add((current_file, new_line))

    return "".join(result), valid


def _normalize_findings(findings: object) -> list[dict]:
    """Validate and normalize the model's structured finding schema."""
    if not isinstance(findings, list):
        raise ValueError("FINDINGS must be a JSON array")

    normalized: list[dict] = []
    for index, finding in enumerate(findings):
        if not isinstance(finding, dict):
            raise ValueError(f"finding {index} must be an object")

        text_fields = ("file", "severity", "confidence", "body", "evidence", "impact", "fix")
        normalized_finding: dict[str, str | int] = {}
        for field in text_fields:
            value = finding.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"finding {index} field {field!r} must be a non-empty string")
            normalized_finding[field] = value.strip()

        line = finding.get("line")
        if not isinstance(line, int) or isinstance(line, bool) or line < 1:
            raise ValueError(f"finding {index} field 'line' must be a positive integer")
        normalized_finding["line"] = line

        if normalized_finding["severity"] not in _SEVERITY_ORDER:
            raise ValueError(f"finding {index} severity must be critical, warning, or suggestion")
        if normalized_finding["confidence"] not in _CONFIDENCE_ORDER:
            raise ValueError(f"finding {index} confidence must be high, medium, or low")

        normalized.append(normalized_finding)

    return normalized


def _render_finding(finding: dict) -> str:
    severity = str(finding["severity"]).title()
    confidence = str(finding["confidence"]).title()
    return (
        f"**{severity} · {confidence} confidence**\n\n"
        f"**Problem:** {finding['body']}\n\n"
        f"**Evidence:** {finding['evidence']}\n\n"
        f"**Impact:** {finding['impact']}\n\n"
        f"**Fix:** {finding['fix']}"
    )


def _finding_sort_key(finding: dict) -> tuple[int, int, str, int]:
    return (
        _SEVERITY_ORDER[str(finding["severity"])],
        _CONFIDENCE_ORDER[str(finding["confidence"])],
        str(finding["file"]),
        int(finding["line"]),
    )


def _parse_output(raw: str) -> tuple[str, list[dict]]:
    """Split model output into (prose_body, findings_list)."""
    if _FINDINGS_SENTINEL not in raw:
        log.warning("No FINDINGS block in model output — posting as prose.")
        return raw.strip(), []
    prose, remainder = raw.split(_FINDINGS_SENTINEL, 1)
    remainder = remainder.lstrip()
    findings, end = json.JSONDecoder().raw_decode(remainder)
    if not remainder[end:].lstrip().startswith(_FINDINGS_END):
        raise ValueError("FINDINGS block not closed")
    return prose.strip(), _normalize_findings(findings)


def _split_findings(
    findings: list[dict], valid: set[tuple[str, int]]
) -> tuple[list[dict], list[dict]]:
    """Partition findings into (inline_comments, fallback_prose_findings).

    When a finding's exact line isn't in the diff, snap to the nearest valid
    line in the same file rather than falling back to prose. Only falls back
    to prose when the file itself has no valid lines in this diff.
    """
    valid_by_file: dict[str, set[int]] = {}
    for path, ln in valid:
        valid_by_file.setdefault(path, set()).add(ln)

    inline, fallback = [], []
    for f in findings:
        path, line = f.get("file", ""), f.get("line")
        if not isinstance(line, int) or not path:
            fallback.append(f)
            continue
        if (path, line) in valid:
            inline.append({
                "path": path,
                "line": line,
                "side": "RIGHT",
                "body": _render_finding(f),
            })
        elif path in valid_by_file:
            snap = min(valid_by_file[path], key=lambda ln: abs(ln - line))
            log.warning("Finding at %s:%d not in diff — snapping to line %d.", path, line, snap)
            inline.append({
                "path": path,
                "line": snap,
                "side": "RIGHT",
                "body": _render_finding(f),
            })
        else:
            fallback.append(f)
    return inline, fallback


def _format_review_body(prefix: str, body: str, model: str) -> str:
    footer = (
        "> *This automated PR reviewer monitors the repo for new pull requests "
        f"and reviews their diffs with `{model}`. "
        "To trigger another review, push another commit.*"
    )
    return f"{prefix}\n\n{body.strip()}\n\n{footer}"


def _request_review(full_prompt: str, model: str, timeout: int, max_output_tokens: int | None) -> str:
    log.info(
        "Running EnMaaS Chat Completions in streaming mode (timeout %ds, prompt %d characters)...",
        timeout,
        len(full_prompt),
    )

    stop_heartbeat = threading.Event()
    start_time = time.monotonic()

    def _heartbeat():
        while not stop_heartbeat.wait(30):
            elapsed = int(time.monotonic() - start_time)
            log.info("EnMaaS request still running... %ds elapsed.", elapsed)

    heartbeat_thread = threading.Thread(target=_heartbeat, daemon=True)
    heartbeat_thread.start()

    try:
        return generate_review(full_prompt, model, timeout, max_output_tokens)
    finally:
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=1)



def _diff_sections(diff: str, max_chars: int) -> list[str]:
    """Keep files together unless their hunks exceed the batch target."""
    sections = []
    for file_diff in re.split(r"(?m)(?=^diff --git )", diff):
        if not file_diff:
            continue
        if len(file_diff) <= max_chars:
            sections.append(file_diff)
            continue
        header, *hunks = re.split(r"(?m)(?=^@@ )", file_diff)
        sections.extend(header + hunk for hunk in hunks)
        if not hunks:
            sections.append(header)
    return sections


def _pack_sections(sections: list[str], max_chars: int) -> list[str]:
    batches = []
    batch = ""
    for section in sections:
        if batch and len(batch) + len(section) > max_chars:
            batches.append(batch)
            batch = ""
        batch += section
    if batch:
        batches.append(batch)
    return batches


def _batch_checkpoint(key: str, value: str | None = None) -> str | None:
    state_dir = os.environ.get("REVIEW_STATE_DIR")
    if not state_dir:
        return None
    path = os.path.join(state_dir, "review-batches.sqlite3")
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS batches "
            "(key TEXT PRIMARY KEY, output TEXT NOT NULL, saved_at REAL NOT NULL)"
        )
        if value is not None:
            db.execute("DELETE FROM batches WHERE saved_at < ?", (time.time() - 30 * 86400,))
            db.execute("INSERT OR REPLACE INTO batches VALUES (?, ?, ?)", (key, value, time.time()))
            return value
        row = db.execute("SELECT output FROM batches WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def _review_batches(diff, instructions, context, model, timeout, output_tokens, target, revision):
    deadline = time.monotonic() + timeout
    annotated, valid_lines = _process_diff(diff)
    sections = _diff_sections(annotated, target)
    batches = _pack_sections(sections, target)
    pending = [(batch, len(batches) > 1) for batch in reversed(batches)]
    prose_parts = {}
    findings = {}

    while pending:
        batch, partial = pending.pop()
        scope = "Review scope: diff batch." if partial else "Review scope: full PR."
        prompt = f"{scope}\n\n{instructions}\n\n---\n\n{context}\n\n---\n\n## Diff\n\n{batch}"
        key_data = json.dumps([revision, model, output_tokens, prompt])
        key = hashlib.sha256(key_data.encode()).hexdigest()
        saved = _batch_checkpoint(key)
        cached = saved is not None
        try:
            if saved == "":
                raise ReviewTruncated("Previously truncated batch")
            if saved is None:
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    raise SystemExit(os.EX_TEMPFAIL)
                saved = _request_review(prompt, model, remaining, output_tokens)
            prose, batch_findings = _parse_output(saved)
            if partial and _FINDINGS_SENTINEL not in saved:
                raise ValueError("Batch response is missing its FINDINGS block")
            if not saved.strip():
                raise ValueError("EnMaaS produced empty output")
        except ReviewTruncated:
            pieces = _diff_sections(batch, 0)
            if len(pieces) < 2:
                raise
            _batch_checkpoint(key, "")
            sizes = list(accumulate(map(len, pieces)))
            middle = min(range(1, len(pieces)), key=lambda i: abs(2 * sizes[i - 1] - sizes[-1]))
            pending.append(("".join(pieces[middle:]), True))
            pending.append(("".join(pieces[:middle]), True))
            log.info("Retrying truncated review batch in two smaller requests.")
            continue

        if not cached:
            _batch_checkpoint(key, saved)
        if prose:
            prose_parts[prose] = None
        for finding in batch_findings:
            identity = (finding["file"], finding["line"], finding["body"])
            findings.setdefault(identity, finding)

    prose = "\n\n".join(prose_parts) or (
        "See the inline findings." if findings else "No issues found."
    )
    return prose, list(findings.values()), valid_lines


def run_review(org: str, repo: str, pr_number: int, head_sha: str,
               payload_dir: str, config: dict) -> bool:
    review_cfg = config.get("review_settings", {})
    model = review_cfg.get("model", "rits/zai-org/glm-5-3")
    max_diff_lines = review_cfg.get("max_diff_lines", 8000)
    max_files = review_cfg.get("max_files_changed", 50)
    timeout = review_cfg.get("review_timeout_seconds", 600)
    max_output_tokens = review_cfg.get("enmaas_max_output_tokens", 4096)
    comment_prefix = review_cfg.get("comment_prefix", _DEFAULT_COMMENT_PREFIX)
    repos_base = os.environ.get("REPOS_BASE", "/sandbox/pr-review-agent/repos")

    log.info("Starting review: %s/%s#%s (%s)", org, repo, pr_number, head_sha[:8])

    meta = get_pr_metadata(org, repo, pr_number)
    if meta["head_sha"] != head_sha:
        raise PrRevisionChanged(f"Queued head {head_sha[:8]} is no longer current.")

    def verify_revision() -> None:
        current = get_pr_metadata(org, repo, pr_number)
        if current["head_sha"] != head_sha or current["base_sha"] != meta["base_sha"]:
            raise PrRevisionChanged("PR head or base changed during review.")

    def publish_review(body: str, comments: list[dict] | None = None) -> None:
        verify_revision()
        post_review(org, repo, pr_number, _format_review_body(comment_prefix, body, model),
                    comments, commit_id=head_sha)

    total_lines = meta["additions"] + meta["deletions"]
    log.info("PR: \"%s\" | +%d/-%d lines | %d files",
             meta["title"], meta["additions"], meta["deletions"], meta["changedFiles"])

    if total_lines > max_diff_lines:
        log.warning("SKIP: diff too large (%d lines > %d)", total_lines, max_diff_lines)
        message = (f"This PR is too large to review automatically "
                   f"({total_lines} changed lines, limit {max_diff_lines}). "
                   "Please break it into smaller PRs.")
        publish_review(message)
        return True

    if meta["changedFiles"] > max_files:
        log.warning("SKIP: too many files (%d > %d)", meta["changedFiles"], max_files)
        message = (f"This PR touches too many files to review automatically "
                   f"({meta['changedFiles']} files, limit {max_files}).")
        publish_review(message)
        return True

    log.info("Fetching diff...")
    diff = get_pr_diff(org, repo, pr_number)
    verify_revision()
    if not diff.strip():
        log.info("SKIP: empty diff.")
        return True
    log.info("Diff: %d lines across %d file(s).",
             len(diff.splitlines()),
             sum(1 for ln in diff.splitlines() if ln.startswith("+++ b/")))

    repo_dir_path = _repo_dir(org, repo, repos_base)
    template = os.path.join(payload_dir, "prompts", "review-system.md")

    # Per-repo codebase_aware override takes precedence over the global setting.
    repo_cfg = next(
        (r for r in config.get("repos", []) if r.get("org") == org and r.get("repo") == repo),
        {}
    )
    effective_review_cfg = {**review_cfg}
    if "codebase_aware" in repo_cfg:
        effective_review_cfg["codebase_aware"] = repo_cfg["codebase_aware"]

    with repo_lock(org, repo, repos_base, blocking=False):
        related_context = ""
        if effective_review_cfg.get("codebase_aware", True):
            git = ["git", "-C", repo_dir_path]
            git_timeout = min(timeout, _PR_FETCH_TIMEOUT_SECONDS)
            try:
                run_git([*git, "fetch", "--depth=1", "origin", f"refs/pull/{pr_number}/head"],
                        timeout=git_timeout)
                fetched_sha = run_git([*git, "rev-parse", "--verify", "FETCH_HEAD"],
                                      timeout=git_timeout).decode().strip()
            except (OSError, subprocess.SubprocessError) as e:
                log.warning("Could not fetch PR head for cross-file analysis: %s — skipping.", e)
            else:
                if fetched_sha != head_sha:
                    raise PrRevisionChanged(f"Fetched head {fetched_sha[:8]} differs from {head_sha[:8]}.")
                try:
                    related_context = build_related_context(
                        diff, repo_dir_path, fetched_sha, effective_review_cfg,
                    )
                except Exception as e:
                    log.warning("Cross-file analysis failed: %s — continuing without it.", e)

        context_text = build_context(meta, repo_dir_path, related_context=related_context)

    instructions = render_instructions(template, org, repo, pr_number, meta["title"])
    try:
        prose, findings, valid_lines = _review_batches(
            diff, instructions, context_text, model, timeout, max_output_tokens,
            max(1, review_cfg.get("review_batch_diff_chars", 48000)),
            (org, repo, pr_number, head_sha, meta["base_sha"]),
        )
    except Exception as e:
        log.error("Review generation failed: %s", e)
        return False
    findings.sort(key=_finding_sort_key)
    inline_comments, fallback = _split_findings(findings, valid_lines)

    if fallback:
        log.warning("%d finding(s) not in diff — appending to prose.", len(fallback))
        prose += "\n\n**Additional findings (line not in diff):**"
        for f in fallback:
            loc = f"`{f.get('file')}:{f.get('line')}`" if f.get("file") else ""
            prose += f"\n\n{loc}\n\n{_render_finding(f)}" if loc else f"\n\n{_render_finding(f)}"

    log.info("Posting review: %d inline comment(s).", len(inline_comments))
    publish_review(prose, inline_comments or None)
    log.info("Review posted for %s/%s#%s.", org, repo, pr_number)
    return True


if __name__ == "__main__":
    _log_level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(
        stream=sys.stdout, level=_log_level,
        format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    provider_default = sys.argv[5:] == ["--provider-default-output"]
    if len(sys.argv) != 5 and not provider_default:
        log.error("Usage: review.py <org> <repo> <pr_number> <head_sha> [--provider-default-output]")
        sys.exit(1)

    org = sys.argv[1]
    repo = sys.argv[2]
    pr_number = int(sys.argv[3])
    head_sha = sys.argv[4]
    try:
        config = load_config("/app/pr-review-agent/config.yaml")
    except Exception as e:
        log.error("Failed to load config: %s", e)
        sys.exit(1)

    if provider_default:
        config.setdefault("review_settings", {})["enmaas_max_output_tokens"] = None

    try:
        success = run_review(org, repo, pr_number, head_sha, PAYLOAD_DIR, config)
    except (PrRevisionChanged, RepoLockBusy) as e:
        log.info("Deferring review of %s/%s#%s: %s", org, repo, pr_number, e)
        sys.exit(os.EX_TEMPFAIL)
    sys.exit(0 if success else 1)
