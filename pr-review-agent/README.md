# PR Review Agent

A persistent, sandboxed agent that watches GitHub repositories for open pull requests, generates senior-engineer-level code reviews using an EnMaaS Chat Completions model, and posts them as GitHub PR reviews with inline diff comments.

The agent runs as an OpenShell sandbox on OpenShift (ROSA). It polls GitHub on a configurable interval, starts a fresh review subprocess per PR, and resets context between reviews to avoid drift. Reviews run in parallel across multiple PRs and repos.

## Acknowledgments

Thanks to Roland Huss, creator of `cc-review`, and its contributors. Their review workflow informed this agent’s structured findings and emphasis on concrete evidence. [Upstream cc-review project](https://github.com/rhuss/cc-review)

## How it works

```
┌────────────────────────────────────────────────────────────────┐
│  OpenShell Sandbox (persistent)                                │
│                                                                │
│  entrypoint.py ──poll──► list_open_prs()                       │
│       │                       │                                │
│       │               [new SHA detected]                       │
│       │                       │                                │
│       │          ThreadPoolExecutor (parallel reviews)         │
│       │                       │                                │
│       │               review.py (subprocess)                   │
│       │                  │          │                          │
│       │             fetch diff   codebase analysis             │
│       │                  │       (symbol → usages)             │
│       │            _process_diff()                             │
│       │                  │                                     │
│       │            EnMaaS Chat Completions                     │
│       │            (full prompt as one user message)           │
│       │                       ↓                                │
│       │              _parse_output()                           │
│       │            ┌────────────────┐                          │
│       │            │ review prose   │                          │
│       │            │ <!-- FINDINGS  │                          │
│       │            │  [{file,line,  │                          │
│       │            │    body}]  --> │                          │
│       │            └────────────────┘                          │
│       │              _split_findings()                         │
│       │            ┌──────────┬───────────┐                    │
│       │         inline      snap to     prose fallback         │
│       │        comments   nearest line   (no valid file)       │
│       │                        │                               │
│       └── state/ ◄──────── post_review()                      │
│           (SHA-keyed)      GitHub Reviews API                  │
└────────────────────────────────────────────────────────────────┘
          │  api.enmaas.devshift.net/v1/chat/completions
          ▼
   OpenShell Provider ──► EnMaaS
```

### Review lifecycle

1. **Poll** — `entrypoint.py` fetches open PRs for each watched repo every `polling_interval_seconds`. Each PR is keyed by `org/repo/number/head_sha`. Already-reviewed SHAs are skipped.

2. **State heal** — On sandbox restart, the agent checks GitHub's review history for each pending PR. If a review was already posted by this agent (matched by the authenticated GitHub login and the current SHA), it records it locally and skips — no duplicate reviews. Human reviews on the same commit do not suppress the agent.

3. **Parallel reviews** — The worker pool accepts up to three running and three waiting reviews by default. Eligible PRs beyond that capacity are reconsidered on later polls while open. Repos rotate admission priority. On the first poll with fresh state, existing open PR heads are recorded as the baseline. Set `backfill: true` on a repo to include those heads.
4. **EnMaaS budget** — The worker reserves one request immediately before each Chat Completions API attempt, including compatibility fallback attempts. When the rolling budget is exhausted, the review is deferred without counting as a failure. The budget survives process restarts as long as the sandbox state directory is retained.

4. **Subprocess isolation** — Each review runs as a separate `review.py` subprocess with `start_new_session=True`, so one review cannot leak state into another. A configurable request timeout aborts the EnMaaS call; the failure is recorded for retry on the next cycle.

5. **Codebase-aware analysis** — Before calling the model, the agent fetches the PR branch head (`refs/pull/N/head`) and extracts removed or renamed public symbols from the diff's `-` lines. It then greps that PR-head tree for usages of those symbols in files not touched by the PR. Matching snippets are injected into the review context so the model can detect broken callers outside the diff. Supported languages: Python, Go, TypeScript/JavaScript, Rust.

6. **Diff annotation** — The raw unified diff is annotated with `[N]` prefixes on every context and addition line, giving the model explicit new-file line-number anchors to reference in its findings.

7. **AI review** — The full prompt — instructions (`review-system.md`), context (PR description, CONTRIBUTING.md, cross-file snippets), and the annotated diff — is assembled in memory and sent to EnMaaS as a streaming Chat Completions request per batch. Batch instructions focus on regressions supported by the current diff slice and related snippets. SDK-level retries are disabled so the existing per-PR retry loop remains authoritative.

8. **Structured output parsing** — The model output is split at the `<!-- FINDINGS [...] -->` sentinel. The prose can include actionable PR description gaps, testing gaps, and cross-file issues; the JSON array contains inline findings.

9. **Inline comment placement** — Each finding is validated against the set of valid right-side diff lines. If the exact line is in the diff it goes inline. If the line is off by a small amount, the agent snaps it to the nearest valid line in the same file. Only if the file has no diff lines at all does it fall back to a prose bullet in the review body.

10. **Post** — A single GitHub Reviews API call posts the prose and all inline comments atomically.

For a detailed walkthrough of every component and the end-to-end flow, see [OVERVIEW.md](OVERVIEW.md).

## Prerequisites

- OpenShift cluster with `oc` CLI configured
- Helm 3.13 or later
- OpenShell CLI `v0.1.8` or newer
- Python 3 on the machine running teardown
- Agent Sandbox `v1.0.11` or newer (installed by the platform script)
- For later migration phases: an EnMaaS API key, an EnMaaS model ID, and a GitHub token with access to the watched repositories

## Setup

### 1. Deploy the OpenShell gateway

```bash
bash scripts/deploy.sh
```

For a legacy manifest-managed installation, back up the gateway data and run
`MIGRATE_LEGACY_OPENSHELL=1 bash scripts/deploy.sh`. This replaces the old
gateway StatefulSet, Service and service account and causes gateway downtime
during installation. Legacy PVCs are retained; the new chart may use different
storage and does not automatically migrate gateway data. Reconfigure providers
and the review sandbox after migration. Migration rotates the legacy TLS bundle;
existing clients must obtain the new chart-generated credentials. Back up any
needed certificates first. The known legacy privileged SCC binding is removed.
Conflicting resources must have their expected legacy gateway or sandbox labels.
Inspect and manually remove any conflicting unlabeled resources before deploying.
If a restored provider named `github-pr-reviewer` still uses the legacy `github`
type, setup and deployment stop. After confirming the old provider is no longer
needed, delete it with `bash scripts/gateway-cli.sh provider delete github-pr-reviewer`
and rerun provider setup to create it with the `github-pr-reviewer` type.

This will:
1. Install Agent Sandbox `v1.0.11` CRDs and controller
2. Create the `openshell` namespace
3. Install OpenShell chart `0.1.8` with schema-v2 gateway settings
4. Keep chart-default TLS, mTLS, and authenticated users enabled
5. Apply a gateway ingress NetworkPolicy

To configure providers later, forward the gateway locally:

```bash
oc port-forward service/openshell 18080:8080 -n openshell
```

### 2. Configure providers

With the port-forward running in another terminal:

```bash
OPENAI_API_KEY=your-enmaas-key GITHUB_TOKEN=your-github-token \
  bash scripts/configure-providers.sh
```

`GITHUB_TOKEN` may be omitted if `gh auth token` returns the desired credential. The helper:

1. Extracts chart-generated client TLS material into a temporary OpenShell CLI config.
2. Lints and imports the scoped EnMaaS and GitHub provider profiles.
3. Creates `pr-review-enmaas` and `github-pr-reviewer` if they do not already exist.
4. Stores credentials with OpenShell without writing them to the repository.

To replace existing profile definitions with the checked-in versions, set `UPDATE_PROVIDER_PROFILES=1`. Existing provider credentials are not rotated automatically. Update an existing GitHub profile before deploying this version: older definitions grant both GitHub endpoints to all three GitHub binaries.

### 3. Configure repos to watch

Edit `config.yaml` before building the image — config is baked in at build time:

```yaml
polling_interval_seconds: 120

repos:
  - org: my-org
    repo: my-repo
    ignore_drafts: true
    ignore_labels:
      - do-not-review
      - wip

review_settings:
  model: "rits/zai-org/glm-5-3"
  max_diff_lines: 8000
  max_files_changed: 50
  review_timeout_seconds: 600
  max_retries: 3
  max_concurrent_reviews: 3
  max_queued_reviews: 3
  enmaas_requests_per_hour: 10
  enmaas_max_output_tokens: null
  comment_prefix: |-
    > [!NOTE]
    > ### 🤖 AI PR Review
  codebase_aware: true
  max_related_files: 10
  max_related_lines_per_file: 30
  max_related_lines: 300
```

| Field | Default | Description |
|---|---|---|
| `polling_interval_seconds` | `120` | How often to check for new PRs |
| `model` | `rits/zai-org/glm-5-3` | EnMaaS Chat Completions model ID |
| `max_diff_lines` | `8000` | PRs with larger diffs are skipped |
| `max_files_changed` | `50` | PRs touching more files are skipped |
| `review_timeout_seconds` | `600` | Per-PR EnMaaS request timeout |
| `max_retries` | `3` | Consecutive failures before a PR is paused |
| `max_concurrent_reviews` | `3` | Parallel review subprocesses |
| `max_queued_reviews` | `3` | Waiting reviews across watched repos |
| `enmaas_requests_per_hour` | `10` | API attempts per rolling hour across workers sharing sandbox state |
| `enmaas_max_output_tokens` | `null` | Uses the EnMaaS generation budget. Set a number for an explicit request cap. An absent key falls back to `4096`. |
| `comment_prefix` | GitHub Note banner: 🤖 AI PR Review | Markdown prefix added to every review body; customizable |
| `codebase_aware` | `true` | Enable cross-file broken-caller detection |
| `max_related_files` | `10` | Max unique files pulled in for codebase analysis |
| `max_related_lines_per_file` | `30` | Max lines per file after range merging |
| `max_related_lines` | `300` | Hard global line cap for codebase context (~2500 tokens) |

### 4. Build and push the image

```bash
podman build --platform linux/amd64 -t your-registry/pr-review-agent:latest .
podman push your-registry/pr-review-agent:latest
```

### 5. Launch the agent

With the gateway port-forward still running and the image pushed:

```bash
AGENT_IMAGE=your-registry/pr-review-agent:latest \
  bash scripts/deploy-agent.sh
```

This will:

1. Verify OpenShell CLI `0.1.8` or newer.
2. Extract the chart-generated client TLS material into an isolated CLI config.
3. Run `scripts/configure-providers.sh` unless `SKIP_PROVIDER_SETUP=1`.
4. Verify both providers exist and the GitHub provider uses the scoped profile.
5. Refuse to replace an existing `pr-reviewer` sandbox by default, because deleting it destroys its polling state.
6. Create a persistent sandbox from `AGENT_IMAGE`.
7. Attach `pr-review-enmaas` and `github-pr-reviewer`.
8. Apply `policy.yaml`.
9. Start `python3 /app/payload/entrypoint.py` detached with `--restart-policy always`.

Only non-secret environment variables are passed explicitly; provider credentials are attached through OpenShell.

### 6. Verify

```bash
oc get pods -n openshell
oc get networkpolicy -n openshell
bash scripts/gateway-cli.sh provider list
bash scripts/gateway-cli.sh sandbox get pr-reviewer
```

`scripts/gateway-cli.sh` extracts the chart-generated client TLS material into a temporary OpenShell CLI config. It does not require a persistently selected gateway and does not modify your global gateway registrations.

## Updating config

Config is baked into the image at `/app/pr-review-agent/config.yaml`. Replacing the sandbox deletes its state, including pending retries and the request budget. Automatic state migration is not yet supported. The deploy script refuses replacement by default. Setting `ALLOW_REVIEW_STATE_RESET=1` explicitly discards the state; the new baseline can skip pending PRs. To change the repos list, review settings, or any other option:

1. Edit `config.yaml`
2. Rebuild: `podman build --platform linux/amd64 -t your-registry/pr-review-agent:latest . && podman push your-registry/pr-review-agent:latest`
3. If discarding that state is acceptable, redeploy: `ALLOW_REVIEW_STATE_RESET=1 AGENT_IMAGE=your-registry/pr-review-agent:latest bash scripts/deploy-agent.sh`

## File structure

```
pr-review-agent/
├── Containerfile               # Python 3.11 Slim with git, gh CLI, OpenAI SDK
├── config.yaml                 # Repos to watch and review settings (baked into image)
├── providers/
│   ├── enmaas.yaml             # Endpoint-scoped EnMaaS provider profile
│   └── github.yaml             # Endpoint-scoped GitHub API/git provider profile
├── policy.yaml                 # Sandbox network allowlist (L7 enforcement)
├── scripts/
│   ├── deploy.sh               # Install Agent Sandbox and official OpenShell chart
│   ├── deploy-agent.sh         # Create or replace the persistent PR reviewer sandbox
│   ├── configure-providers.sh  # Import profiles and create EnMaaS/GitHub providers
│   └── teardown.sh             # Remove the reviewer sandbox and providers
├── manifests/
│   ├── 00-namespace.yaml
│   ├── 01-helm-values.yaml     # OpenShell v0.1.8 OpenShift chart values
│   └── 02-network-policy.yaml  # Gateway ingress policy
└── payload/                    # Baked into the image at /app/payload/
    ├── entrypoint.py           # Main polling loop, parallel dispatch, state management
    ├── review.py               # Per-PR review orchestration and EnMaaS inference
    ├── requirements.txt        # Python dependencies
    ├── prompts/
    │   └── review-system.md    # Review instructions and structured output format
    └── lib/
        ├── config.py           # Config loading and validation
        ├── github.py           # gh CLI wrappers (PRs, diffs, reviews, rate limiting)
        ├── llm.py              # OpenAI-compatible EnMaaS Chat Completions client
        ├── repos.py            # Git clone/fetch and codebase symbol analysis
        └── state.py            # Reviewed/failure state with atomic JSON writes
```

## Teardown

With the gateway port-forward running, remove the reviewer sandbox and its two
providers:

```bash
bash scripts/teardown.sh
```

This deletes the review state. The shared gateway, `openshell` namespace,
network policy, and Agent Sandbox controller remain in place. The old `--full`
option is no longer supported. Coordinate any shared infrastructure removal
separately after all workloads using it have been removed.

## Security

The sandbox `policy.yaml` enforces a network allowlist at L7 using OpenShell's enforcement engine. Only the declared binaries can make outbound connections, and only to the declared hosts with the declared HTTP method and path patterns:

| Endpoint | Binary | Allowed |
|---|---|---|
| `api.github.com:443` | `gh` | GET `/user`, `/rate_limit`, `/repos/**`; POST PR reviews |
| `github.com:443` | `git`, `git-remote-https` | git clone/fetch smart-HTTP only (no push) |
| `api.enmaas.devshift.net:443` | Python/OpenAI SDK | POST `/v1/chat/completions` |

Real GitHub credentials never enter the sandbox. The OpenShell proxy substitutes the real token transparently. The endpointless GitHub profile supplies credentials, with explicit bindings and separate binary restrictions in the sandbox policy. The EnMaaS provider supplies its endpoint and credentials. Startup validates GitHub access with the policy-approved `GET /user` request; `gh auth status` is avoided because it makes a GraphQL request outside the allowlist.

Landlock compatibility is `hard_requirement`, so unsupported nodes fail closed rather than silently weakening filesystem isolation. The policy also restricts Python network access to the Python 3.11 Slim runtime path.

## Troubleshooting

**Agent not posting reviews**
```bash
bash scripts/gateway-cli.sh sandbox connect pr-reviewer  # stream live logs
```

**Check reviewed/failure state**
```bash
bash scripts/gateway-cli.sh sandbox exec pr-reviewer -- cat /sandbox/pr-review-agent/state/reviewed.json | python3 -m json.tool
bash scripts/gateway-cli.sh sandbox exec pr-reviewer -- cat /sandbox/pr-review-agent/state/failures.json | python3 -m json.tool
```

**PR hitting retry cap**

A PR stops being retried after `max_retries` consecutive failures at the same SHA. It automatically resumes when a new commit is pushed. Inspect which PRs are capped:
```bash
bash scripts/gateway-cli.sh sandbox exec pr-reviewer -- cat /sandbox/pr-review-agent/state/failures.json | python3 -m json.tool
```

**Provider configuration**

Run `scripts/configure-providers.sh` after forwarding the gateway. It imports the checked-in EnMaaS and GitHub profiles and creates provider-backed credentials without storing secrets in Git.

**Large review prompts**

`review_settings.review_batch_diff_chars` defaults to 48000 annotated diff
characters per batch. Characters are a sizing estimate. The prompt also
includes review instructions and shared context. The worker preserves file and
hunk boundaries, splits truncated batches where possible, and posts one review
after all batches complete. A single hunk can exceed the target. Completed
batches and split decisions are checkpointed in sandbox state so deferred
reviews can resume. Each request counts toward the hourly EnMaaS budget.

**EnMaaS request timing out mid-review**

The request timeout is controlled by `review_timeout_seconds` (default 600s). EnMaaS responses stream back to avoid long idle connections; the agent logs a 30-second heartbeat and, when the endpoint provides usage metadata, logs `finish_reason` and prompt/completion/total token counts. SDK-level retries are disabled; the agent's existing per-PR retry loop handles transient failures. If reviews still consistently time out, reduce `max_diff_lines` or use smaller PRs.

**Gateway unreachable after cluster restart**
```bash
bash scripts/gateway-cli.sh status
oc -n openshell get pods         # check gateway pod health
```

**Gateway PKI**

TLS material is generated and managed by the OpenShell Helm chart. Do not create or replace it with the removed local certificate scripts.

## Testing

Unit tests cover the four core pure-Python layers: diff processing, output parsing, comment placement, symbol extraction, GitHub rate limiting, and state management. No sandbox or GitHub credentials are required — all subprocess calls are mocked.

### Setup

```bash
cd pr-review-agent
python3 -m venv .venv
source .venv/bin/activate
pip install pytest pyyaml 'openai>=1.30.0'
```

### Run

```bash
pytest tests/
```

Or against a specific module:

```bash
pytest tests/test_diff.py
pytest tests/test_llm.py
pytest tests/test_review.py
pytest tests/test_symbols.py
pytest tests/test_github.py
pytest tests/test_state.py
```

### What's tested

| Module | Coverage |
|---|---|
| `test_diff.py` | `_process_diff` — hunk offsets, multi-file, deletion exclusion, line numbering format; `_parse_output` — clean output, empty findings, prose-only fallback, and malformed findings rejection; `_split_findings` — exact match, nearest-line snapping, file-not-in-diff fallback |
| `test_llm.py` | EnMaaS streaming client construction, request payload, timeout/retry settings, base URL override, usage metadata fallback, missing key, empty/truncated responses, API error propagation |
| `test_review.py` | `run_review` prompt assembly, direct model invocation, findings parsing, inline comment placement, and GitHub posting |
| `test_symbols.py` | `extract_changed_symbols` — Python/Go/TypeScript/JavaScript/Rust/TSX, private symbol exclusion, addition-line exclusion, multi-file language switching, deduplication; `_merge_ranges`; `_extract_snippets` — line cap, truncation marker, boundary clamping |
| `test_github.py` | `check_rate_limit` — TTL caching, below-threshold sleep, graceful failure, thread-safety (single subprocess under concurrent callers); `list_open_prs` — draft filtering, pagination; `should_skip_pr` — label matching, no-API-call fast path |
| `test_state.py` | `mark_reviewed`/`is_reviewed`, `record_failure`/`retry_cap_exceeded`, old list-format migration, corrupted-file resilience, atomic write (no `.tmp` left behind), `cleanup` TTL pruning |

### What's not tested

End-to-end review flow (`run_review` in `review.py`) requires live GitHub credentials, a real git repo, and an attached EnMaaS provider. Test those paths manually via a sandbox or by running `review.py` directly against a test repo:

```bash
# Inside the sandbox, with the EnMaaS provider attached:
python3 /app/payload/review.py <org> <repo> <pr_number> <head_sha>
```
