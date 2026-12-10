# Circulex Agent Runtime — Technical Design & Implementation Specification

This document defines the internal architecture, EC2 host layout, source code structure, durability/recovery model, sandboxing boundaries, prompt versioning, data classification, and AI evaluation strategy for `circulex-agent-runtime`.

For the `circulex-backend` ↔ `circulex-agent-runtime` provisioning and Temporal contract, see [`ARCHITECTURE.md`](./ARCHITECTURE.md).

---

## 1. Core Architectural Principle: Trusted Outer Runtime vs. Sandboxed Coding Agent

`circulex-agent-runtime` runs as a **trusted Python process** (managed by `systemd`) on an isolated, per-circular EC2 instance. Only the AI coding agent (`goose` / `kilo`) is untrusted and confined inside **`strands-agents/box`**.

| Capability / Component | Execution Context | Rationale |
| :--- | :--- | :--- |
| **Temporal Worker & Heartbeats** | Outer Python Runtime | Must continuously poll `TEMPORAL_TASK_QUEUE` and emit `activity.heartbeat()` every ~30s regardless of coding-agent behavior. |
| **S3 Client (`circulars/*`, `reports/*`)** | Outer Python Runtime | Uses EC2 IAM Role (`CirculexSandboxRole`); prevents the coding agent from reading other files or writing arbitrary S3 objects. |
| **Backend Token & MCP Config Clients** | Outer Python Runtime | Holds `SANDBOX_API_JWT`, 1-hour `ghs_...` GitHub tokens, and decrypted bank MCP headers in memory only. |
| **Bank Remote MCP Client** | Outer Python Runtime | Connects to all active team MCP servers; `PolicyMapper` queries bank rules/parameters and passes a sanitized summary to the coding agent. |
| **Strands Agents (`Supervisor`, `Interpreter`, `PolicyMapper`)** | Outer Python Runtime | Read-only reasoning, structured Pydantic extraction, and orchestration. |
| **Git Clone, Branch, Commit, Push, PR Creation** | Outer Python Runtime | Ensures tokens never touch `.git/config` or `box`, `.circulex/` is excluded, and PRs are only opened after deterministic verification. |
| **Repo Toolchain Setup (`mise`, `uv`, etc.)** | Outer Python Runtime | Prepares language runtimes and dependencies in `/opt/circulex/workspace/<repo>` before coding starts. |
| **Goose / Kilo Coding Agent** | **Inside `strands-agents/box`** | Confined by `policies/dogwood.cedar` to `/opt/circulex/workspace/<repo>`, local test commands, and `box`'s LLM proxy. Zero GitHub, S3, SSM, or MCP credentials. |
| **Deterministic Verification (`verifier.py`)** | Outer Python Runtime | Re-runs tests and historical backtests after Goose exits so PR evidence is never self-reported by an LLM. |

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
│   │   └── goose                        # Headless coding agent CLI
│   └── .ssh/
│       └── circulex_runtime_deploy_key  # Read-only GitHub deploy key from SSM (for runtime repo sync)
└── opt/circulex/
    ├── sandbox.env                      # Injected at boot by UserData (no LLM/MCP/GitHub secrets)
    ├── circulex-agent-runtime/          # Runtime repo checkout + `.venv/`
    │   ├── policies/dogwood.cedar
    │   └── src/runtime/...
    ├── circulars/                       # Downloaded source circulars (outside Git workspace)
    │   └── <circular_id>/
    │       └── source.<ext>
    ├── state/                           # Stage checkpoints for crash recovery & stop/start resume
    │   └── <circular_id>/
    │       ├── 01_parsed_circular.json
    │       ├── 02_obligation_map.json
    │       └── 03_implementation_spec.json
    ├── reports/                         # Generated bank-facing reports staged before S3 upload
    │   └── <circular_id>/
    │       ├── compliance_report.json
    │       ├── compliance_report.md
    │       └── backtest_report.json
    └── workspace/                       # Cloned bank repositories (persists across EC2 stop/start)
        └── <repo_name>/
            ├── .git/
            │   └── info/exclude         # Contains `.circulex/` so task files are never committed
            └── .circulex/
                └── task.md              # Generated implementation spec handed to Goose/Kilo
```

### Persistence & Lifecycle Matrix

| Directory / Artifact | Created By | Persists Across Process Crash / `systemd` Restart? | Persists Across EC2 Stop/Start (PR Review Wait)? | Destroyed On Termination? |
| :--- | :--- | :---: | :---: | :---: |
| `/opt/circulex/sandbox.env` | `cloud-init` UserData | Yes | Yes | Yes (EBS deleted) |
| `/opt/circulex/circulars/<id>/` | `infra/s3_client.py` | Yes | Yes | Yes (also in S3) |
| `/opt/circulex/state/<id>/` | `pipeline/` | Yes | Yes | Yes |
| `/opt/circulex/workspace/<repo>/` | `infra/git_ops.py` + `goose` | Yes | Yes | Yes (code pushed to PR) |
| `/opt/circulex/reports/<id>/` | `pipeline/verifier.py` | Yes | Yes | Yes (uploaded to S3 `reports/*`) |
| GitHub Tokens & MCP Headers | `infra/backend_tokens.py` / `mcp_client.py` | **No** (memory only) | **No** (re-fetched on wake) | N/A |

---

## 3. Repository & Source Code Structure (`circulex-agent-runtime`)

```text
circulex-agent-runtime/
├── pyproject.toml                  # Script: `circulex-agent-runtime = "runtime.main:main"`
├── policies/
│   └── dogwood.cedar               # strands-agents/box default-deny Cedar policy for Goose/Kilo
├── docs/
│   ├── ARCHITECTURE.md             # Backend <-> Runtime contract
│   └── RUNTIME_DESIGN.md           # This document
├── src/runtime/
│   ├── __init__.py
│   ├── main.py                     # Entrypoint: loads Settings, starts Temporal Worker
│   ├── config.py                   # Pydantic Settings reading sandbox.env + optional SSM/env overrides
│   ├── schemas/
│   │   ├── temporal.py             # TargetRepositorySpec, RunCompliancePipelineInput, PullRequestResult, ApplyPrFeedbackInput
│   │   ├── compliance.py           # ParsedCircular, RegulatoryClause, ObligationMapping, ImplementationSpec
│   │   └── reports.py              # VerificationResult, BacktestSummary, BankComplianceReport
│   ├── worker/
│   │   ├── temporal_worker.py      # Connects Temporal Client, polls TEMPORAL_TASK_QUEUE
│   │   ├── activities.py           # `run_compliance_pipeline` & `apply_pr_feedback`
│   │   └── heartbeat.py            # Async background heartbeater (every 30s < 2m heartbeat_timeout)
│   ├── infra/
│   │   ├── s3_client.py            # Downloads CIRCULAR_S3_KEY; uploads bank reports to S3 `reports/{team_id}/{circular_id}/`
│   │   ├── backend_client.py       # Calls POST /v1/internal/sandboxes/{id}/github-token & /mcp-servers with SANDBOX_API_JWT
│   │   ├── git_ops.py              # Clones repos, writes .git/info/exclude, branches `circulex/{id}`, commits, pushes
│   │   ├── github_pr.py            # Opens/updates PRs with bank-facing compliance evidence
│   │   └── mcp_client.py           # Connects to all active team MCP servers (`streamable_http`) & namespaces tools
│   ├── prompts/
│   │   ├── versions.toml           # Default pinned prompt version per agent (overridable via env/SSM)
│   │   ├── registry.py             # Loads `<agent>/v{N}.md`, parses YAML frontmatter, validates & renders variables
│   │   ├── supervisor/v1.md
│   │   ├── interpreter/v1.md
│   │   ├── policy_mapper/v1.md
│   │   └── coding_task/v1.md       # Renders `/opt/circulex/workspace/<repo>/.circulex/task.md`
│   ├── agents/
│   │   ├── model_factory.py        # Resolves LLM provider (Bedrock via IAM, Anthropic, OpenAI)
│   │   ├── supervisor.py           # Strands Supervisor Agent ("Agents as Tools" default)
│   │   ├── interpreter.py          # Parses circular document -> ParsedCircular
│   │   ├── policy_mapper.py        # Queries Bank MCP tools -> ObligationMapping & ImplementationSpec
│   │   └── coding_runner.py        # Writes `.circulex/task.md` & runs `box run --policy ... -- goose run ...`
│   └── pipeline/
│       ├── checkpoints.py          # Atomic JSON checkpoint read/write under `/opt/circulex/state/{circular_id}/`
│       ├── toolchain.py            # Runs `mise install` / `uv sync` / `npm ci` for target repos
│       ├── verifier.py             # Deterministic test & historical backtest runner
│       ├── compliance_pipeline.py  # Orchestrates initial circular -> PR flow
│       └── feedback_pipeline.py    # Orchestrates PR review feedback -> new commit flow
├── evals/                          # Offline AI Evals (CI / local dev; never run on production EC2)
│   ├── datasets/                   # Golden regulatory circulars, MCP snapshots, expected clauses/mappings
│   ├── evaluators.py               # strands-agents-evals evaluators (extraction, mapping, rubric/LLM-judge)
│   └── test_evals.py               # Pytest / strands-agents-evals runner
└── tests/                          # Unit & integration tests (mocked S3, Temporal, GitHub, MCP, `box`)
    ├── test_prompts_registry.py
    ├── test_checkpoints.py
    ├── test_git_ops.py
    ├── test_verifier.py
    └── test_compliance_pipeline.py
```

> **Important `pyproject.toml` Alignment:** `circulex-backend`'s `systemd` unit executes `uv run circulex-agent-runtime`. Ensure `[project.scripts]` in `pyproject.toml` defines `circulex-agent-runtime = "runtime.main:main"`.

---

## 4. Temporal Worker, Heartbeats & Crash Recovery

### 4.1 Worker Lifecycle
1. `systemd` launches `uv run circulex-agent-runtime` with `EnvironmentFile=/opt/circulex/sandbox.env` and `Restart=always` (`RestartSec=5`).
2. `main.py` initializes `Settings` and starts `temporal_worker.py`, polling `TEMPORAL_TASK_QUEUE` (`sandbox-{circular_id}`) for:
   - `run_compliance_pipeline` (`schedule_to_start_timeout = 300s`, `start_to_close_timeout = 2h`, `heartbeat_timeout = 2m`, `maximum_attempts = 2`)
   - `apply_pr_feedback` (`schedule_to_start_timeout = 300s`, `start_to_close_timeout = 1h`, `heartbeat_timeout = 2m`)
3. When `EC2_SANDBOX_STOP_ON_PR_WAIT=true`, `circulex-backend` stops the EC2 after `run_compliance_pipeline` returns and restarts it when PR review feedback arrives. `systemd` automatically restarts the worker on boot so it immediately picks up `apply_pr_feedback`.

### 4.2 Background Heartbeating (`worker/heartbeat.py`)
Because LLM calls, `goose` runs, and backtests can take minutes without returning to the Temporal event loop, each activity wraps its execution in an async background heartbeater:
- Emits `activity.heartbeat({"stage": current_stage, "repo": current_repo})` every **30 seconds** (well inside the `2m` `heartbeat_timeout`).
- Listens for Temporal cancellation (`asyncio.CancelledError`) and terminates any running `box`/`goose` subprocess cleanly.

### 4.3 Stage Checkpointing (`pipeline/checkpoints.py`)
If the worker or EC2 crashes mid-activity and Temporal retries `run_compliance_pipeline`, non-coding agent outputs are not lost:
- After each major stage completes, the outer runtime atomically writes structured JSON to `/opt/circulex/state/{circular_id}/`:
  1. `01_parsed_circular.json` (`CircularInterpreter` output)
  2. `02_obligation_map.json` (`PolicyMapper` output + relevant MCP parameter snapshots)
  3. `03_implementation_spec.json` (`Supervisor` repo-by-repo plan)
- On activity entry, each stage checks whether its checkpoint file exists and matches the current `circular_id` (and input hash). If present, it loads the checkpoint instead of re-running LLM/MCP calls.
- During `apply_pr_feedback` (potentially days later after EC2 stop/start), the runtime reuses `/opt/circulex/state/{circular_id}/02_obligation_map.json` and `/opt/circulex/workspace/<repo>` directly from the persisted EBS volume.

---

## 5. Multi-Agent & Coding-Agent Orchestration

### 5.1 Strands "Agents as Tools" (Default)
Inside the outer Python process, the **Supervisor** is a Strands `Agent` equipped with Python tools wrapping specialized sub-agents:
1. `interpret_circular` (`CircularInterpreter`): Reads `/opt/circulex/circulars/{circular_id}/source.<ext>` and produces `ParsedCircular` (clauses, applicability, deadlines, rule types).
2. `map_obligations` (`PolicyMapper`): Connects via `infra/mcp_client.py` to all active team MCP servers, reads existing bank rules/parameters and maker-checker inputs, and produces `ObligationMapping` + `ImplementationSpec`.
3. `prepare_repo_workspace`: Clones target repos, runs `mise install` / package manager sync, and creates branch `circulex/{circular_id}`.
4. `run_coding_agent` (`CodingRunner`): Writes `/opt/circulex/workspace/<repo>/.circulex/task.md` from `prompts/coding_task/v{N}.md` and executes `box run --policy ... -- goose run --no-session -i .circulex/task.md`, waiting for completion.
5. `verify_repository` (`verifier.py`): Deterministically executes the repository's unit tests and historical transaction backtests, returning exit status, failing test output, and `git diff --stat`.

### 5.2 Iterative Coding & Verification Loop
`run_coding_agent` is **not** fire-and-forget:
- After Goose exits, `Supervisor` calls `verify_repository`.
- If tests or backtests fail, `Supervisor` updates `.circulex/task.md` with the deterministic failure output and re-invokes `run_coding_agent` (bounded by a configurable max retry count, e.g., `3` attempts per repo).
- Only after `verify_repository` passes does `compliance_pipeline.py` stage/commit/push changes and open the GitHub PR.

### 5.3 Optional A2A Expansion
If future workloads require streaming progress or isolated local services for specialized domain agents, those agents can be wrapped with `strands.multiagent.a2a.A2AServer` on `127.0.0.1:<port>` without changing Temporal contracts or `circulex-backend`.

---

## 6. External Integrations & Credential Hygiene (Outer Runtime Only)

### 6.1 Bank MCP Servers (`infra/mcp_client.py`)
- At the start of `run_compliance_pipeline` (and `apply_pr_feedback` if needed), `infra/backend_client.py` calls:
  ```http
  POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/mcp-servers
  Authorization: Bearer {SANDBOX_API_JWT}
  ```
- `circulex-backend` returns all `is_active=True` `McpServer` records for the circular's `team_id` with decrypted outbound HTTP `headers` (`Bearer`, `API Key`, or `OAuth2` token).
- `mcp_client.py` connects to **all** returned servers concurrently via `streamable_http` and namespaces tools as `{server_name}__{tool_name}` so `PolicyMapper` can query multiple bank systems (e.g., core banking parameters + maker-checker inputs) without name collisions.
- Credentials remain strictly in memory in the outer runtime and are never written to disk or passed into `box`.

### 6.2 Git & GitHub Operations (`infra/git_ops.py`, `infra/github_pr.py`)
- Before any `git clone`, `git fetch`, `git push`, or PR API call, `backend_client.py` checks the cached 1-hour installation token (`expires_at - now < 5m`) and refreshes it on demand via:
  ```http
  POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/github-token
  Authorization: Bearer {SANDBOX_API_JWT}
  ```
- `git_ops.py` passes the token per command (never persisting it in `.git/config` or remote URLs) and appends `.circulex/` to `.git/info/exclude` immediately after cloning so `.circulex/task.md` is never staged or committed.

---

## 7. Sandboxing (`strands-agents/box`) & Repo Toolchains (`mise`)

1. **Cedar Policy (`policies/dogwood.cedar`):**
   - **Filesystem:** Read/write allowed **only** inside `/opt/circulex/workspace/<repo>` (and temporary language cache dirs as needed). Deny access to `/opt/circulex/sandbox.env`, `/opt/circulex/state/`, `/opt/circulex/circulars/`, `/home/ubuntu/.ssh/`, and `~/.aws/`.
   - **Network:** Deny outbound traffic to GitHub, S3, AWS IMDS (`169.254.169.254`), `BACKEND_API_URL`, and bank MCP servers. Permit LLM calls only through `box`'s credential-injecting gateway.
   - **Secrets:** Goose/Kilo receives no raw LLM API keys in environment variables; `box` injects provider credentials at the proxy layer.
2. **Target Repo Toolchains (`pipeline/toolchain.py`):**
   - Before invoking Goose, `toolchain.py` inspects the cloned repository (`.mise.toml`, `.tool-versions`, `pyproject.toml`, `package.json`, `go.mod`, etc.) and runs `mise install` + dependency installation (`uv sync`, `npm ci`, etc.) so Goose and `verifier.py` have the exact compilers, runtimes, and test frameworks required by that bank repository.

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

- **Version Pinning (`prompts/versions.toml`):** Defines the active default version per agent (e.g., `policy_mapper = "v1"`).
- **Runtime Overrides:** Can be overridden per environment via `PROMPT_VERSION_<AGENT>` without rebuilding the Golden AMI.
- **Validation (`prompts/registry.py`):** Loads the specified version, validates all `required_vars` before rendering, and raises fast on missing variables so prompt regressions fail loudly in tests/CI.

---

## 9. Data Classification: Bank-Facing Compliance Data vs. Circulex Internal Data

Bank compliance teams and reviewers must **only** see business, regulatory, and engineering evidence—never Circulex's internal prompt versions, SHA hashes, or LLM model identifiers.

| Category | Audience | Contents | Storage / Destination |
| :--- | :--- | :--- | :--- |
| **Bank-Facing Compliance & Engineering Evidence** | Bank compliance analysts, reviewers, auditors | Regulatory clause references, obligation-to-policy mappings, bank MCP parameters referenced, modified files, unit test results, historical transaction backtest reports, and impact analysis | 1. GitHub PR description & review comments<br>2. S3 `s3://{bucket}/reports/{team_id}/{circular_id}/` (`compliance_report.json`, `compliance_report.md`, `backtest_report.json`) |
| **Circulex Internal Metadata / Telemetry** | Circulex engineering & AI ops only | Prompt versions, prompt SHA-256 digests, `model_id`, token usage, step latencies | **Not stored in S3** and **never included in PRs**. (Temporary/internal telemetry design deferred; will be routed to Circulex's internal observability/backend later.) |

---

## 10. AI Evaluations (`strands-agents-evals`)

AI quality is evaluated **offline in CI and local development** using **`strands-agents-evals`** (not `strands-agents/box`, which is strictly the OS execution sandbox):

1. **Golden Datasets (`evals/datasets/<case_id>/`):**
   - Representative regulatory circulars (`circular.pdf`), frozen bank MCP tool responses (`mcp_snapshot.json`), expected extracted clauses (`expected_clauses.json`), and expected obligation mappings (`expected_mappings.json`).
2. **Evaluators (`evals/evaluators.py`):**
   - **Deterministic Evaluators:** Pydantic schema validity, clause ID recall/precision, required citation presence, and zero fabricated clause IDs.
   - **LLM-as-a-Judge Evaluators (`strands-agents-evals`):** Semantic equivalence of obligation mappings and completeness of `.circulex/task.md` implementation specs.
3. **Prompt Regression Gate:**
   - Before bumping an active version in `prompts/versions.toml` (e.g., `v1` → `v2`), run `uv run pytest evals/` to compare accuracy, latency, and token cost against the baseline dataset.
4. **End-to-End Sandbox Verification (Optional CI / Staging):**
   - Runs `compliance_pipeline.py` against a synthetic bank repository + mock MCP server + local `box` policy to verify that Goose edits only allowed files, `verifier.py` passes, `.circulex/` stays untracked, and `dogwood.cedar` blocks unauthorized network/file access.
