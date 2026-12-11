# PR Review Agent — How It Works

> **Migration status:** the platform layer uses OpenShell chart `0.1.8`, Agent Sandbox `v1.0.11`, chart-managed TLS/mTLS, and no privileged SCC binding. The payload calls EnMaaS directly through OpenAI-compatible Chat Completions, and the sandbox uses attached endpoint-bearing providers with fail-closed Landlock enforcement.

## What it is

A long-running Python daemon inside an OpenShell sandbox on OpenShift. It watches GitHub repos for open PRs, generates senior-engineer-level code reviews using an EnMaaS Chat Completions model, and posts them back to GitHub as native GitHub Reviews with inline diff comments. No human in the loop.

---

## OpenShell's role

OpenShell is the security boundary. It wraps the agent in a hardened Linux sandbox with three enforcement layers:

**Landlock** — filesystem isolation. The agent can only read/write paths OpenShell allows. `/sandbox` is the runtime volume (state, repos). `/app` is read-only code baked into the image.

**seccomp** — syscall filtering. Prevents the agent (or any subprocess it spawns) from making unexpected kernel calls.

**L7 network policy** (`policy.yaml`) — the most important layer for this agent. OpenShell intercepts all outbound TCP and enforces per-binary, per-host, per-method/path rules:

| Binary | Host | What's allowed |
|---|---|---|
| `gh` | `api.github.com:443` | `GET /user`, `/rate_limit`, `/repos/**`; `POST` PR reviews |
| `git` | `github.com:443` | clone and fetch only — no push |
| Python/OpenAI SDK | `api.enmaas.devshift.net:443` | `POST /v1/chat/completions` |

The real GitHub token never enters the sandbox. The OpenShell proxy intercepts outgoing `gh` requests and transparently substitutes the real PAT. The EnMaaS API key is likewise provider-backed. The endpointless GitHub profile is bound explicitly to the two separately restricted policy endpoints; the EnMaaS profile supplies its endpoint and credential injection. Landlock compatibility is `hard_requirement`.

---

## Image and payload layout

The Containerfile builds on Python 3.11 Slim (Debian Bookworm) and installs `git`, the `gh` CLI, and the OpenAI Python SDK. Two paths matter at runtime:

- `/app/payload/` — agent code (`entrypoint.py`, `review.py`, `lib/`, `prompts/`)
- `/app/pr-review-agent/config.yaml` — baked-in config (repos to watch, review settings)
- `/sandbox/` — volume-mounted by OpenShell at runtime; holds mutable state and cloned repos

---

## Payload files

### `entrypoint.py` — main loop

Runs as PID 1 in the sandbox. Startup sequence:

1. Validates the GitHub provider with `gh api user` — exits hard if the provider isn't attached or its token is invalid.
2. Calls `gh api user --jq .login` to resolve `BOT_LOGIN` — the authenticated GitHub identity used in the heal check.
3. Loads `config.yaml`.
4. Does an initial `git clone --depth=1` of every watched repo into `/sandbox/pr-review-agent/repos/`.
5. Enters the main polling loop.

Each loop iteration:

- Writes a heartbeat timestamp to `/sandbox/pr-review-agent/state/heartbeat`.
- Reloads config (picks up changes without restart).
- Fans out repo polling across a `ThreadPoolExecutor` — one task per repo — so a slow `git fetch` on one repo doesn't stall the others.
- Calls `state.cleanup()` to prune state entries older than 30 days.
- Sleeps for `polling_interval_seconds`.

**`_poll_one_repo()`** runs the per-repo skip gauntlet for each open PR:

1. **Already reviewed** — `is_reviewed()` checks `reviewed.json` for `org/repo/pr_number/head_sha`.
2. **Retry cap** — `retry_cap_exceeded()` skips PRs that have failed `max_retries` consecutive times at the same SHA.
3. **Ignored labels** — `should_skip_pr()` fetches PR labels and checks against `ignore_labels`.
4. **Heal check** — fetches prior reviews the first time a `(org, repo, pr_number, head_sha)` tuple is seen and again after each failed attempt. A review with `commit_id == head_sha` and `user.login == BOT_LOGIN` rebuilds local state and prevents a duplicate post. A failed history lookup defers the attempt; human reviews do not suppress the agent.
5. **In-flight** — `in_flight` set (protected by a lock) prevents submitting the same PR twice across overlapping poll cycles.

If all checks pass, the PR is submitted to the persistent `ThreadPoolExecutor` as `_review_and_record()`.

---

### `review.py` — per-PR review orchestration

The EnMaaS call streams tokens back as they are generated, logging a 30-second heartbeat and completion metadata while preserving the outer retry loop.

Runs as a **subprocess** of `entrypoint.py` with `start_new_session=True`, placing it in its own process group so one review cannot leak state into another. The direct Chat Completions call replaces the OpenCode child process tree; the SDK request uses the configured timeout and disables its own retries so the outer per-PR retry loop remains authoritative.

**`run_review()` steps:**

1. Fetch PR metadata and confirm the head still matches the queued SHA.
2. Check size limits — post an explanatory comment and skip if diff exceeds `max_diff_lines` or `max_files_changed`.
3. Fetch the raw unified diff from the GitHub REST API and recheck the head and base SHAs.
4. Fetch prior reviews for continuity context.
5. If codebase-aware analysis is enabled, fetch the PR head ref (`refs/pull/N/head`) with a timeout and verify the fetched SHA.
6. Run cross-file symbol analysis against the verified commit when available.
7. Annotate the diff and call EnMaaS.
8. Parse output, recheck the PR revision, and post with the queued SHA as the review's `commit_id`. If the revision changed, defer without counting a failure.

#### Cross-file symbol analysis

Before calling the model, the agent greps the live PR tree for usages of any public symbol that was renamed or removed in the diff:

- **`extract_changed_symbols()`** scans `-` (removed) lines for public symbol definitions — `def`/`class` in Python, exported `func`/`type` in Go, `export function/class/const` in TypeScript/JS, `pub fn/struct/enum/trait` in Rust. Private and unexported symbols are excluded.
- **`find_related_files()`** runs `git grep -wn -e {symbol} {head_sha} --` for each symbol, collecting `(file, line_number)` hits in files *not* in the diff. Test files are deprioritised.
- **`_extract_snippets()`** pulls file content from the git tree, extracts ±10 lines around each match, merges nearby ranges (gap ≤ 3 lines), and caps at `max_related_lines_per_file`. A global `max_related_lines` cap (~300 lines / ~2500 tokens) is enforced across all files.

The result is injected into the context as a `## Related files` section, telling the model exactly which external files call the changed symbols and on which lines.

#### Diff annotation

`_process_diff()` makes a single pass over the raw unified diff. Every context and addition line gets a `[N]` prefix with its new-file line number. Deleted lines get `[---]`. This gives the model explicit line number anchors it can read directly rather than counting lines itself. The function simultaneously builds `valid_right_lines`: the set of `(file, line_number)` pairs eligible for RIGHT-side inline comments.

#### EnMaaS Chat Completions invocation

Responses stream back while the model generates, which avoids a long idle HTTP response and provides a 30-second request heartbeat. When EnMaaS supports usage metadata, completion logs `finish_reason` plus prompt, completion, and total token counts; if `stream_options` is unsupported, the client retries once without usage metadata.

```
POST https://api.enmaas.devshift.net/v1/chat/completions
```

The full prompt — instructions, context (PR description, CONTRIBUTING.md, prior reviews, cross-file snippets), and the annotated diff — is assembled in memory and sent as one Chat Completions user message. This keeps all content in the model's initial context without requiring tool calls to read files.

`OPENAI_BASE_URL` defaults to `https://api.enmaas.devshift.net/v1`, and the attached provider supplies `OPENAI_API_KEY`. A heartbeat thread logs progress every 30 seconds. The request uses `review_timeout_seconds` and `max_retries=0`; failures propagate to the existing per-PR retry accounting.

#### Output parsing and comment placement

**`_parse_output()`** splits at the `<!-- FINDINGS` sentinel. Everything before it is the review prose. The JSON array inside contains the structured inline findings.

**`_split_findings()`** places each finding:
- **Exact match** in `valid_right_lines` → inline comment at that line.
- **Near miss** → snapped to the nearest valid line in the same file. Logged as a warning.
- **File not in diff** → appended as a prose bullet in the review body.

**`post_review()`** makes a single GitHub Reviews API call with the prose body and full inline comments array — atomic, either everything posts or nothing does.

---

### `lib/state.py` — durable state

Two JSON files, both written atomically via `os.replace()` on a `.tmp` file:

- `reviewed.json` — keyed by `org/repo/pr_number/head_sha`. Present = successfully reviewed. New SHA = new key = fresh review.
- `failures.json` — same key shape, stores `failure_count` and `last_failed_at`. Once `failure_count >= max_retries`, the PR is skipped until a new commit is pushed.

Both files handle migration from an older list format and silently reset on JSON corruption.

### `lib/llm.py` — EnMaaS inference client

The client uses Chat Completions streaming, disables SDK retries, applies `review_timeout_seconds`, and rejects empty or truncated responses.

`generate_review()` constructs an OpenAI SDK client against EnMaaS, sends the assembled review prompt as one Chat Completions user message, and returns the model's text. It disables SDK-level retries, applies `review_timeout_seconds`, and rejects empty or truncated responses so the outer per-PR retry loop can handle transient failures.

### `lib/github.py` — GitHub API wrapper

All GitHub calls go through `gh` CLI subprocesses. `check_rate_limit()` is called before every operation: it caches the remaining count with a 45-second TTL and is protected by a lock so concurrent threads don't each fire a subprocess — only the first caller through the lock makes the API call, the rest return immediately on the cached value.

### `lib/repos.py` — git mirrors

`clone_or_fetch()` maintains shallow mirrors under `/sandbox/pr-review-agent/repos/{org}/{repo}/`. Initial clone is `--depth=1`; subsequent fetches are `fetch --prune --depth=1 origin` followed by `checkout FETCH_HEAD`.

---

## Review prompt (`prompts/review-system.md`)

Instructs the review model to produce:

1. **Previous Review Follow-up** *(if prior reviews exist)* — explicitly states which earlier findings were addressed, partially addressed, or still open.
2. **PR Description** *(optional)* — a specific, actionable description gap or mismatch supported by the visible diff.
3. **Testing Gaps** *(optional)* — prose only, for defects without a specific diff line.
4. `<!-- FINDINGS [...] -->` — JSON array of structured inline findings.

Key model instructions:
- Read `[N]` line numbers directly from the bracket annotation — do not count lines.
- Only reference lines that appear in the diff.
- Cross-file broken callers (from the Related files section) go in prose only — they have no diff line and cannot be inline comments.

---

## End-to-end flow

```
Developer pushes a commit to a PR branch
         │
         ▼  (up to polling_interval_seconds later)
entrypoint.py: list_open_prs() detects new head_sha
         │
         ├─ is_reviewed()? → no (not in reviewed.json)
         ├─ retry_cap_exceeded()? → no
         ├─ should_skip_pr() (ignored labels)? → no
         ├─ heal check (BOT_LOGIN + SHA match in prior reviews)? → no
         └─ in_flight? → no → add to in_flight, submit to ThreadPoolExecutor
                  │
                  ▼  (runs concurrently with other PR reviews)
         _review_and_record() → run_review_subprocess()
                  │
                  ▼
         review.py subprocess (own process group, start_new_session=True)
          1. GitHub REST API → metadata, queued head and size checks
          2. GitHub REST API → raw unified diff, followed by revision check
          3. get_prior_reviews → prior review context
          4. Optional git fetch refs/pull/N/head → verify fetched SHA
          5. extract_changed_symbols(diff) → public symbols removed/renamed
          6. git grep -wn -e {symbol} {head_sha} -- → usages in files outside the diff
          7. _extract_snippets() from git tree → related_context injected into context.md
          8. _process_diff() → annotated diff with [N] line numbers + valid_right_lines set
          9. assemble full_prompt (instructions + context + annotated diff) in memory
         10. EnMaaS Chat Completions (one user message ← full_prompt; provider-backed OPENAI_API_KEY)
         11. _parse_output() → review prose + findings[]
         12. _split_findings() → inline comments (exact/snapped) + prose fallbacks
         13. post_review() → single GitHub Reviews API call (prose + all inline comments)
                  │
                  ▼
         mark_reviewed() → reviewed.json written atomically
         in_flight key removed
         └─ on failure → record_failure(); retry next cycle up to max_retries
```
