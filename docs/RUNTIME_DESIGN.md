# Circulex Agent Runtime — Technical Design & Implementation Specification

This document defines the internal architecture, EC2 host layout, source code structure, durability/recovery model, sandboxing boundaries, prompt versioning, data classification, and AI evaluation strategy for `circulex-agent-runtime`.

For the `circulex-backend` ↔ `circulex-agent-runtime` provisioning and Temporal contract, see [`ARCHITECTURE.md`](./ARCHITECTURE.md).

---

## 1. Core Architectural Principle: Trusted Outer Runtime vs. Sandboxed Coding & Verification Agents

`circulex-agent-runtime` runs as a **trusted Python process** (managed by `systemd`) on an isolated, per-circular EC2 instance. Only the Goose coding and verification subprocesses are untrusted and confined inside **`strands-agents/box`**.

| Capability / Component | Execution Context | Rationale |
| :--- | :--- | :--- |
| **Temporal Worker & Heartbeats** | Outer Python Runtime | Must continuously poll `TEMPORAL_TASK_QUEUE` and emit `activity.heartbeat()` every ~30s regardless of Goose subprocess behavior. |
| **S3 Client (`circulars/*`, `reports/*`)** | Outer Python Runtime | Uses EC2 IAM Role (`CirculexSandboxRole`); prevents sandboxed agents from reading arbitrary circulars or mutating S3 directly. |
| **Backend Token, MCP Config & Usage Clients** | Outer Python Runtime | Holds `SANDBOX_API_JWT`, 1-hour `ghs_...` GitHub tokens, and decrypted bank MCP headers in memory only, and flushes idempotent AI token metrics to `/usage`. |
| **Bank Remote MCP Client** | Outer Python Runtime | Connects to all active team MCP servers (`streamable_http`); `PolicyMapperAgent` queries bank policies/schemas and passes structured mappings into the task spec. |
| **Strands Agents (`CircularInterpreterAgent`, `PolicyMapperAgent`)** | Outer Python Runtime | Read-only structured Pydantic extraction and MCP-backed policy mapping (`SupervisorAgent` is available separately for offline evaluations). |
| **Git Clone, Branch, Commit, Push, PR Creation** | Outer Python Runtime | Injects short-lived tokens per command via `http.extraheader` (redacted on error), excludes `.circulex/`, and pushes/opens PRs only after deterministic checks and read-only verification pass. |
| **Repo Toolchain Setup (`mise`, `uv`, `pnpm`, `go`, `mvnw`/`gradlew`)** | Outer Python Runtime | Prepares language runtimes and dependencies in `/opt/circulex/workspace/<repo>` before coding starts. |
| **Coding Agent (`CodingRunner` + Goose)** | **Inside `strands-agents/box` (Read-Write)** | Confined by `policies/profile.toml` and `policies/dogwood.cedar` to `/opt/circulex/workspace/*`, local test commands, and AI Gateway env vars (`AWS_*`, `GITHUB_*`, `SANDBOX_API_JWT`, `TEMPORAL_*` stripped). Zero GitHub, S3, SSM, or MCP credentials. |
| **Deterministic Verification (`verifier.py`)** | Outer Python Runtime | Runs repo-detected check commands and captures `git diff` / changed files so test results are never self-reported by an LLM. |
| **Audit & PR Authoring (`VerificationRunner` + Goose)** | **Inside `strands-agents/box` (Read-Only Repo)** | Confined by `policies/verifier_profile.toml` and `policies/verifier_dogwood.cedar` with read-only repo access (writes permitted only under `/opt/circulex/workspace/.circulex/*`) to audit diffs, detect test tampering, and emit fail-closed `.circulex/verification_verdict.json`, `PR.md`/`PR_COMMENT.md`, and `commit_messages.json`. |

---

## 2. EC2 Host Filesystem Layout & Data Persistence

Each EC2 instance boots from the Ubuntu 24.04 LTS Golden AMI (`circulex-backend/infra/packer/sandbox.pkr.hcl`) with a **30 GB encrypted `gp3` root EBS volume** (`DeleteOnTermination=true`).

```text
/
├── etc/systemd/system/
│   └── circulex-agent-runtime.service   # Runs `uv run circulex-agent-runtime` as `ubuntu` with sandbox.env
├── var/log/
│   └── circulex-bootstrap.log           # cloud-init UserData stdout/stderr
├── home/ubuntu/
│   ├── .local/bin/
│   │   ├── uv                           # Python package & virtualenv manager
│   │   ├── mise                         # Polyglot toolchain manager (Node, Go, Java, Python, etc.)
│   │   ├── box                          # strands-agents/box CLI
│   │   └── goose                        # Headless coding & audit agent CLI
│   └── .ssh/
│       └── circulex_runtime_deploy_key  # Read-only GitHub deploy key from SSM (for runtime repo sync)
└── opt/circulex/
    ├── sandbox.env                      # Injected at boot by UserData
    ├── circulex-agent-runtime/          # Runtime repo checkout + `.venv/`
    │   ├── policies/
    │   │   ├── profile.toml             # Read-write coding box profile
    │   │   ├── dogwood.cedar            # Read-write coding Cedar policy
    │   │   ├── verifier_profile.toml    # Read-only repo verification box profile
    │   │   └── verifier_dogwood.cedar   # Read-only repo verification Cedar policy
    │   └── src/runtime/...
    ├── circulars/                       # Downloaded source circulars (outside Git workspace)
    │   └── <circular_id>/
    │       └── source.<ext>
    ├── state/                           # Stage checkpoints for crash recovery & stop/start resume
    │   └── <circular_id>/
    │       ├── 01_parsed_circular.json
    │       └── 02_implementation_spec.json
    ├── reports/                         # Generated bank-facing reports staged before S3 upload
    │   └── <circular_id>/
    │       └── compliance_report.json
    └── workspace/                       # Global workspace (persists across EC2 stop/start)
        ├── .circulex/
        │   ├── task.md                  # Global coding task spec outside all repo `.git` directories
        │   ├── verify_task.md           # Verification audit task spec
        │   ├── verification_verdict.json# Fail-closed verifier output
        │   ├── commit_messages.json     # Agent-authored Conventional Commit metadata
        │   └── prs/<repo_name>/
        │       ├── PR.md                # Generated PR description
        │       └── PR_COMMENT.md        # Generated PR feedback reply comment
        └── <repo_name>/                 # Each target bank repo cloned here
            └── .git/
                └── info/exclude         # Defense-in-depth exclusion for `.circulex/`
```

### Persistence & Lifecycle Matrix

| Directory / Artifact | Created By | Persists Across Process Crash / `systemd` Restart? | Persists Across EC2 Stop/Start (PR Review Wait)? | Destroyed On Termination? |
| :--- | :--- | :---: | :---: | :---: |
| `/opt/circulex/sandbox.env` | `cloud-init` UserData | Yes | Yes | Yes (EBS deleted) |
| `/opt/circulex/circulars/<id>/` | `infra/s3_client.py` | Yes | Yes | Yes (also in S3) |
| `/opt/circulex/state/<id>/` | `pipeline/checkpoints.py` | Yes | Yes | Yes |
| `/opt/circulex/workspace/<repo>/` | `infra/git_ops.py` + `CodingRunner` | Yes | Yes | Yes (code pushed to PR) |
| `/opt/circulex/workspace/.circulex/` | `CodingRunner` + `VerificationRunner` | Yes | Yes | Yes |
| `/opt/circulex/reports/<id>/` | `pipeline/compliance_pipeline.py` | Yes | Yes | Yes (uploaded to S3 `reports/*`) |
| GitHub Tokens & MCP Headers | `infra/backend_client.py` / `mcp_client.py` | **No** (memory only) | **No** (re-fetched on wake) | N/A |

---

## 3. Repository & Source Code Structure (`circulex-agent-runtime`)

```text
circulex-agent-runtime/
├── pyproject.toml                  # Script: `circulex-agent-runtime = "runtime.main:main"`
├── policies/
│   ├── profile.toml                # Read-write strands-agents/box profile for CodingRunner
│   ├── dogwood.cedar               # Default-deny Dogwood policy for CodingRunner
│   ├── verifier_profile.toml       # Read-only repo strands-agents/box profile for VerificationRunner
│   └── verifier_dogwood.cedar      # Default-deny Dogwood policy allowing writes only in `.circulex/*`
├── docs/
│   ├── ARCHITECTURE.md             # Backend <-> Runtime contract
│   └── RUNTIME_DESIGN.md           # This document
├── scripts/
│   ├── docker_test.py              # Docker smoke / box / shell test suites
│   └── local_run.py                # Local pipeline runner (`--coding-mode strands|mock|goose|box`)
├── src/runtime/
│   ├── __init__.py
│   ├── main.py                     # Entrypoint: validates Settings, configures logging, starts Temporal Worker
│   ├── config.py                   # Single source of truth: Settings, ModelTier StrEnum, model & path resolvers
│   ├── schemas/
│   │   ├── temporal.py             # TargetRepositorySpec, RunCompliancePipelineInput, PullRequestResult, ApplyPrFeedbackInput, Sandbox* models
│   │   ├── compliance.py           # ParsedCircular, RegulatoryClause, ParameterProposal, ObligationMapping, ImplementationSpec
│   │   └── reports.py              # CommandCheckResult, VerificationResult, VerificationVerdictReport, CommitMessage, BankComplianceReport
│   ├── worker/
│   │   ├── temporal_worker.py      # Connects Temporal Client, polls TEMPORAL_TASK_QUEUE
│   │   ├── activities.py           # `run_compliance_pipeline` & `apply_pr_feedback` (circular_id validation + heartbeat loop)
│   │   └── heartbeat.py            # Async background heartbeater (every 30s < 2m heartbeat_timeout)
│   ├── infra/
│   │   ├── s3_client.py            # Downloads CIRCULAR_S3_KEY; uploads compliance reports to S3 `reports/{team_id}/{circular_id}/`
│   │   ├── backend_client.py       # Calls POST /v1/internal/sandboxes/{id}/{github-token,mcp-servers,usage} with SANDBOX_API_JWT
│   │   ├── git_ops.py              # Clones repos, writes .git/info/exclude, branches, commits, pushes via ephemeral extraheader
│   │   ├── github_pr.py            # Opens/updates PRs and posts PR feedback comments
│   │   ├── mcp_client.py           # Connects to all active team MCP servers (`streamable_http`) via Strands MCPClient
│   │   └── usage_tracker.py        # Collects Strands EventLoopMetrics & Goose SQLite session usage and flushes to `/usage`
│   ├── prompts/
│   │   ├── versions.toml           # Default pinned prompt version per agent (overridable via `PROMPT_VERSION_*`)
│   │   ├── registry.py             # Loads `<agent>/v{N}.md`, parses YAML frontmatter, computes SHA-256 prefix, renders variables
│   │   ├── formatting.py           # Markdown formatting helpers for clauses, mappings, checks
│   │   ├── supervisor/v1.md
│   │   ├── interpreter/v1.md
│   │   ├── policy_mapper/v1.md
│   │   ├── coding_task/v1.md       # Renders `/opt/circulex/workspace/.circulex/task.md` for initial pipeline
│   │   ├── feedback_task/v1.md     # Renders `/opt/circulex/workspace/.circulex/task.md` for PR feedback
│   │   ├── verify_task/v1.md       # Renders `/opt/circulex/workspace/.circulex/verify_task.md` for initial audit
│   │   └── verify_feedback_task/v1.md # Renders `/opt/circulex/workspace/.circulex/verify_task.md` for feedback audit
│   ├── agents/
│   │   ├── model_factory.py        # Builds `OpenAIModel` or `GeminiModel` (`strands-agents`) from Settings
│   │   ├── supervisor.py           # Optional Strands Supervisor Agent ("Agents as Tools", used in offline evals)
│   │   ├── interpreter.py          # Parses circular Markdown chunks -> merged `ParsedCircular`
│   │   ├── policy_mapper.py        # Queries Bank MCP tools -> `ImplementationSpec` (mappings, proposals & impact analysis)
│   │   ├── box_runner.py           # `BoxGooseRunner` managing env stripping, policy permission normalization & subprocess timeouts
│   │   ├── coding_runner.py        # Renders `.circulex/task.md` & runs `BoxGooseRunner` with RW profile (`profile.toml`)
│   │   └── verification_runner.py  # Renders `.circulex/verify_task.md`, runs `BoxGooseRunner` with RO profile, parses verdict fail-closed
│   └── pipeline/
│       ├── checkpoints.py          # Atomic JSON checkpoint read/write under `/opt/circulex/state/{circular_id}/`
│       ├── document_loader.py      # PDF (`pymupdf4llm`), DOCX (`python-docx`), MD/TXT -> Markdown + chunking (`60_000` chars)
│       ├── toolchain.py            # Runs `mise install` / `uv sync` / `pnpm`/`yarn`/`npm` / `go mod download` / `mvnw`/`gradlew`
│       ├── check_detector.py       # Detects runnable check commands from repo manifests
│       ├── verifier.py             # Executes detected check commands & collects git diffs
│       ├── commit_message.py       # Loads agent-authored `.circulex/commit_messages.json` with deterministic Conventional Commit fallback
│       ├── errors.py               # Structured `ApplicationError` wrappers (`detail_payload`, `non_retryable` terminal handling)
│       ├── compliance_pipeline.py  # Orchestrates initial circular -> coding/verification loop -> per-repo PR & S3 report flow
│       └── feedback_pipeline.py    # Orchestrates PR review feedback -> coding/verification loop -> commit & PR comment flow
├── evals/                          # Offline AI Evals (`strands-agents-evals`, CI / local dev only)
│   ├── datasets/                   # `db_only/`, `rbi_ctr_kyc/`, `large_chunked_circular/`, `pr_feedback_cases/`
│   ├── evaluators.py               # Deterministic & LLM-as-a-Judge evaluators
│   ├── mcp_replay.py               # Loopback Streamable HTTP MCP server replaying `mcp_snapshot.json`
│   ├── runner.py                   # Writes score/latency/token/prompt-SHA reports to `.local_sandbox/eval_reports/`
│   ├── test_interpreter_evals.py
│   ├── test_policy_mapper_evals.py
│   ├── test_supervisor_evals.py
│   └── test_coding_e2e_evals.py
└── tests/                          # Unit & integration tests (mocked S3, Temporal, GitHub, MCP, `box`)
```

> **Important `pyproject.toml` Alignment:** `circulex-backend`'s `systemd` unit executes `uv run circulex-agent-runtime`, backed by `[project.scripts]` defining `circulex-agent-runtime = "runtime.main:main"`.

---

## 4. Temporal Worker, Heartbeats & Crash Recovery

### 4.1 Worker Lifecycle
1. `systemd` launches `uv run circulex-agent-runtime` with `EnvironmentFile=/opt/circulex/sandbox.env` and `Restart=always` (`RestartSec=5`).
2. `main.py` validates `Settings.validate_required()` and starts `temporal_worker.py`, polling `TEMPORAL_TASK_QUEUE` (`sandbox-{circular_id}`) for:
   - `run_compliance_pipeline` (`schedule_to_start_timeout = 300s`, `start_to_close_timeout = 2h`, `heartbeat_timeout = 2m`, `maximum_attempts = 2`)
   - `apply_pr_feedback` (`schedule_to_start_timeout = 300s`, `start_to_close_timeout = 1h`, `heartbeat_timeout = 2m`)
3. When `EC2_SANDBOX_STOP_ON_PR_WAIT=true`, `circulex-backend` stops the EC2 after `run_compliance_pipeline` returns and restarts it when PR review feedback arrives. `systemd` automatically restarts the worker on boot so it immediately picks up `apply_pr_feedback`.

### 4.2 Background Heartbeating (`worker/heartbeat.py`)
Because LLM calls, `goose` runs, and repo checks can take minutes without returning to the Temporal event loop, each activity wraps its execution in `heartbeat_scope`:
- Emits `activity.heartbeat({"stage": current_stage, "detail": current_detail})` every **30 seconds** (well inside the `2m` `heartbeat_timeout`).
- Propagates Temporal cancellation (`asyncio.CancelledError`) so running `box`/`goose` subprocesses are killed cleanly.

### 4.3 Stage Checkpointing (`pipeline/checkpoints.py`)
If the worker or EC2 crashes mid-activity and Temporal retries `run_compliance_pipeline`, non-coding agent outputs are preserved on EBS:
- After each initial analysis stage completes, the outer runtime atomically writes (`*.json.tmp` → `replace()`) to `/opt/circulex/state/{circular_id}/`:
  1. `01_parsed_circular.json` (`CircularInterpreterAgent` merged output across document chunks + input metadata overlay)
  2. `02_implementation_spec.json` (`PolicyMapperAgent` `ImplementationSpec` containing `ObligationMapping`s, `ParameterProposal`s, and `impact_analysis`)
- On activity entry, each stage loads its checkpoint if present instead of re-running LLM/MCP calls.

---

## 5. Pipeline & Multi-Agent Orchestration

### 5.1 Initial Compliance Pipeline (`pipeline/compliance_pipeline.py`)
`run_compliance_pipeline_impl` orchestrates initial compliance processing deterministically:
1. **Fetch & Parse (`fetching_circular` → `interpreting_circular`):** Downloads `CIRCULAR_S3_KEY` via `s3_client.py`. On checkpoint `01` miss, `document_loader.py` converts PDF (`pymupdf4llm`), DOCX (`python-docx`), or Markdown/text to Markdown, splits along headings (`max_chars=60_000`, `overlap_chars=1_500`), runs `CircularInterpreterAgent` (`ModelTier.EXTRACTION`), merges `RegulatoryClause`s by `clause_id`, overlays explicit metadata, and saves checkpoint `01`.
2. **MCP Obligation Mapping (`mapping_obligations`):** On checkpoint `02` miss, fetches active team MCP servers via `backend_client.get_mcp_servers()`, opens `mcp_tools_session`, and runs `PolicyMapperAgent` (`ModelTier.REASONING`) to produce `ImplementationSpec` (`ObligationMapping`s with optional `ParameterProposal`s plus `impact_analysis`). Saves checkpoint `02`.
3. **Repository & Toolchain Preparation (`preparing_repositories`):** Builds branch `circulex/{slug}-{short_id}` (`build_circular_branch_name`), fetches scoped GitHub tokens, clones target repos into `/opt/circulex/workspace/<repo_name>`, appends `.circulex/` to `.git/info/exclude`, and runs `prepare_repo_toolchain`.
4. **Coding, Deterministic Checks & Read-Only Verification Loop (`running_coding_agent` ↔ `verifying_repositories` ↔ `verifying_code_changes`, up to `MAX_CODING_ATTEMPTS=3`):**
   - `check_detector.py` infers runnable check commands from repo manifests.
   - `CodingRunner` (`ModelTier.CODING`, `coding_task/v1.md`) writes `.circulex/task.md` and runs Goose inside Read-Write `box` (`policies/profile.toml`) at `/opt/circulex/workspace`.
   - `verify_repository` deterministically runs detected checks (`status="skipped"` if a repo defines no check scripts) and captures `changed_files`, `diff_stat`, and `diff_patch`. Failures loop back to `CodingRunner` with `previous_failures`.
   - When checks pass and files changed, `VerificationRunner` (`ModelTier.REASONING`, `verify_task/v1.md`) runs Goose inside **Read-Only** `box` (`policies/verifier_profile.toml`) to audit diffs against the spec, detect test tampering (`tampered_or_missing_tests`), and write `.circulex/verification_verdict.json` (fail-closed if missing/invalid), `.circulex/prs/<repo>/PR.md`, and `.circulex/commit_messages.json`. Rejections loop back to `CodingRunner`.
5. **Selective PR Delivery, Compliance Report & Usage Flush (`pushing_and_opening_prs`):**
   - If neither code edits nor `ParameterProposal`s exist, raises non-retryable `no_changes_produced`.
   - For modified repos only, refreshes the GitHub token, resolves Conventional Commit messages (`commit_message.py`), commits, pushes, and opens/updates PRs (`GitHubPrClient.ensure_pull_request`).
   - Writes `BankComplianceReport` (`change_scope`: `db_only` | `code_and_db` | `code_only`) to `/opt/circulex/reports/{circular_id}/compliance_report.json` and uploads to `s3://{bucket}/reports/{team_id}/{circular_id}/compliance_report.json`.
   - Flushes `UsageTracker` token metrics via `track_pipeline_usage` to `POST /v1/internal/sandboxes/{circular_id}/usage`.

### 5.2 PR Feedback Pipeline (`pipeline/feedback_pipeline.py`)
`apply_pr_feedback_impl` handles reviewer comments on open PRs:
1. Validates `branch_name` (non-retryable error if empty), fetches a fresh 1-hour GitHub token, and ensures `/opt/circulex/workspace/<repo>` is cloned/checked out on `branch_name` with `.circulex/` excluded and toolchain prepared.
2. Runs the same bounded (`MAX_CODING_ATTEMPTS=3`) loop: `CodingRunner` (`feedback_task/v1.md`) → `verify_repository` → `VerificationRunner` (`verify_feedback_task/v1.md`), writing `.circulex/verification_verdict.json`, `.circulex/prs/<repo>/PR_COMMENT.md`, and `.circulex/commit_messages.json`.
3. Commits, pushes, posts `PR_COMMENT.md` (or deterministic fallback summary) via `GitHubPrClient.post_pr_comment`, and flushes `UsageTracker` metrics.

### 5.3 Optional `SupervisorAgent` (`agents/supervisor.py`)
`agents/supervisor.py` provides a Strands `SupervisorAgent` wrapping `interpret_circular`, `map_obligations`, `run_coding_agent`, and `verify_repository` as Strands `@tool` functions; it is used in `evals/test_supervisor_evals.py` rather than production Temporal activities.

---

## 6. External Integrations & Credential Hygiene (Outer Runtime Only)

### 6.1 Bank MCP Servers (`infra/mcp_client.py`)
- `infra/backend_client.py` calls `POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/mcp-servers` (`Authorization: Bearer {SANDBOX_API_JWT}`) to retrieve active team `McpServer` endpoints and decrypted outbound HTTP `headers`.
- `mcp_tools_session` opens a `contextlib.ExitStack` over Strands `MCPClient(url=..., headers=..., prefix=f"{server.name}__")` (`streamable_http`) and passes aggregated tools to `PolicyMapperAgent`.
- Credentials remain strictly in memory in the outer runtime and are never written to disk or passed into `box`.

### 6.2 Git & GitHub Operations (`infra/git_ops.py`, `infra/github_pr.py`)
- `backend_client.py` caches 1-hour installation tokens with an `asyncio.Lock` and refreshes automatically within `TOKEN_REFRESH_MARGIN_SECONDS` (300s) via `POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/github-token`.
- `git_ops.py` passes the token per command via `-c http.https://github.com/.extraheader=...` (`GIT_TERMINAL_PROMPT=0`), redacts tokens from `GitCommandError` messages, and appends `.circulex/` to `.git/info/exclude`.

### 6.3 AI Usage Telemetry (`infra/usage_tracker.py`)
- Collects Strands `EventLoopMetrics.accumulated_usage` and Goose SQLite session token counts (`GOOSE_PATH_ROOT/.../sessions.db`), sending idempotent events (`{circular_id}:{pipeline_phase}:{run_id}:{stage}:{seq}`) to `POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/usage`.

---

## 7. Sandboxing (`strands-agents/box`), Models & Repo Toolchains

1. **Two Cedar Policies (`policies/dogwood.cedar` & `policies/verifier_dogwood.cedar`):**
   - **Coding (`profile.toml` + `dogwood.cedar`, `[project] access = "write"`):** Allows filesystem access in `/opt/circulex/workspace/*`, `~/.cache/*`, `/tmp/*`; `forbid`s writes to `/opt/circulex/workspace/*/.git*` and all access to `/opt/circulex/sandbox.env*`, `/opt/circulex/state/*`, `/opt/circulex/circulars/*`, `~/.ssh/*`, `~/.aws/*`. Allows port 443 egress while `forbid`ding `169.254.169.254`, `localhost`/`127.0.0.1`/`::1`, `*github.com`, and `*amazonaws.com`.
   - **Verification (`verifier_profile.toml` + `verifier_dogwood.cedar`, `[project] access = "read"`):** Restricts filesystem writes/deletes/moves solely to `/opt/circulex/workspace/.circulex/*`, `~/.cache/*`, and `/tmp/*` while enforcing the same `.git`, secret-file, and network blocks.
   - **Env Isolation (`BoxGooseRunner._build_sandbox_env`):** Strips `AWS_*`, `GITHUB_*`, `SANDBOX_API_JWT`, and `TEMPORAL_*`, forwarding only `GOOSE_MODEL`, `GOOSE_MODE=auto`, `GOOSE_DISABLE_KEYRING=1`, `GOOSE_PATH_ROOT=/tmp/circulex-goose`, and either `GOOSE_PROVIDER=google` (`GOOGLE_API_KEY`) or `GOOSE_PROVIDER=openai` (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_HOST`, `OPENAI_BASE_PATH`).
2. **Model Factory (`agents/model_factory.py`):**
   - Selects `GeminiModel` when `AI_GATEWAY_URL` host is `generativelanguage.googleapis.com`, otherwise `OpenAIModel`, pinned deterministically by `ModelTier` (`EXTRACTION`, `REASONING`, `CODING`).
3. **Target Repo Toolchains (`pipeline/toolchain.py`):**
   - Inspects `.mise.toml`, `.tool-versions`, `pyproject.toml`/`uv.lock`, `package.json`, `go.mod`, and `pom.xml`/`build.gradle`, running `mise trust` + `mise install` and dependency installs before Goose runs.

---

## 8. Prompt Management & Versioning

Prompts are stored as versioned Markdown files with YAML frontmatter inside `src/runtime/prompts/`:

```markdown
---
agent: policy_mapper
version: v1
model_tier: reasoning
temperature: 0.0
required_vars:
  - circular_summary
  - available_mcp_tools
---
You are Circulex's Policy & Obligation Mapper...
```

- **Version Pinning (`prompts/versions.toml`):** Defines defaults for `supervisor`, `interpreter`, `policy_mapper`, `coding_task`, `feedback_task`, `verify_task`, and `verify_feedback_task`.
- **Runtime Overrides:** Overridable per agent via `PROMPT_VERSION_<AGENT>`.
- **Validation & Fingerprinting (`prompts/registry.py`):** Validates `required_vars` before rendering and computes a 16-char SHA-256 hash prefix tracked in offline evaluation reports.

---

## 9. Data Classification: Bank-Facing Compliance Data vs. Circulex Internal Data

Bank compliance teams and reviewers must **only** see business, regulatory, and engineering evidence—never Circulex's internal prompt versions, SHA hashes, or LLM model identifiers.

| Category | Audience | Contents | Storage / Destination |
| :--- | :--- | :--- | :--- |
| **Bank-Facing Compliance Data** | Bank compliance analysts, reviewers, auditors | `BankComplianceReport` (`circular_id`, `team_id`, `change_scope`, `summary`, `clause_references`, `obligation_mappings`, `parameter_proposals`, `impact_analysis`) plus PR description & review comments | 1. GitHub PR description & comments<br>2. S3 `s3://{bucket}/reports/{team_id}/{circular_id}/compliance_report.json` |
| **Circulex Internal Metadata / Telemetry** | Circulex engineering & AI ops only | Token counts (`UsageTracker`), prompt versions, prompt SHA-256 digests, `model_id`, step latencies | **Not stored in S3** and **never included in PRs**. AI token telemetry is sent via `POST /v1/internal/sandboxes/{circular_id}/usage` to `circulex-backend` (`ai_usage_events`). |

---

## 10. AI Evaluations (`strands-agents-evals`)

AI quality is evaluated **offline in CI and local development** using **`strands-agents-evals`**:

1. **Datasets (`evals/datasets/`):** `db_only/`, `rbi_ctr_kyc/`, `large_chunked_circular/`, and `pr_feedback_cases/`, including frozen `mcp_snapshot.json` files replayed over a loopback Streamable HTTP `MCPServer` (`evals/mcp_replay.py`).
2. **Evaluators (`evals/evaluators.py`):** Deterministic schema/citation/recall evaluators paired with `OutputEvaluator` and `TrajectoryEvaluator` LLM judges.
3. **Evaluation Suites & Reporting (`evals/runner.py`):** `test_interpreter_evals.py`, `test_policy_mapper_evals.py`, `test_supervisor_evals.py`, and `test_coding_e2e_evals.py` emit score, latency, token, and prompt-SHA reports under `.local_sandbox/eval_reports/`.

---

## 11. Local Testing Without Temporal

1. **Pipeline-Level Runner (`scripts/local_run.py`):** Runs the compliance pipeline locally without Temporal, EC2, S3, or GitHub (`--coding-mode strands|mock|goose|box`).
2. **Docker Parity Suite (`scripts/docker_test.py`):** Runs `--suite smoke|box|shell` inside `docker/docker-compose.yml` (`privileged: true`), verifying `ruff`, `ty`, `pytest`, both `box` Cedar profiles (`profile.toml` and `verifier_profile.toml`), and `local_run.py`.
3. **Local Temporal Worker:** Run `temporal server start-dev` + `uv run circulex-agent-runtime` locally alongside `circulex-backend`.
