# Circulex Agent Runtime Architecture

This document outlines the recommended agent framework, inter-agent communication, coding-agent integration, and backend ↔ sandbox boundaries for `circulex-agent-runtime`.

For the detailed internal runtime design (EC2 host directory layout, `src/runtime/` module structure, stage checkpointing, prompt versioning, data classification, and `strands-agents-evals`), see [`RUNTIME_DESIGN.md`](./RUNTIME_DESIGN.md).

---

## 1. Recommended Agent Framework

Because **Temporal** already handles durable execution, retries, and state persistence across long-running regulatory tasks and PR review cycles, `circulex-agent-runtime` should use a **lightweight, code-first Python agent SDK** rather than a competing workflow/state-machine framework (such as LangGraph or CrewAI).

### Primary Framework: `strands-agents`
- **Ecosystem alignment:** Built alongside `strands-agents/box`, providing a cohesive stack for OS-level sandboxing, policy enforcement, and credential isolation.
- **Native MCP & telemetry support:** Built-in **MCP client** (`streamable_http`) and `EventLoopMetrics` token tracking (`UsageTracker`).
- **Deterministic production orchestration:** In production, `compliance_pipeline.py` and `feedback_pipeline.py` orchestrate agents deterministically with disk checkpoints, while `SupervisorAgent` (`src/runtime/agents/supervisor.py`) uses Strands `@tool` ("Agents as Tools") for offline evaluation comparisons.
- **Model-agnostic:** `model_factory.py` supports OpenAI-compatible gateways (such as NVIDIA NIM) and Google Gemini (`GeminiModel`).

---

## 2. How `circulex-backend` Runs This Runtime on EC2

`circulex-backend` owns all AWS EC2 provisioning and Temporal lifecycle orchestration (`app/workflows/circular_workflow.py`, `app/infrastructure/providers/ec2.py`, and `infra/packer/sandbox.pkr.hcl`). Each regulatory circular gets its own isolated, ephemeral EC2 instance.

### 2.1 Golden AMI & Pre-Installed Environment

Sandboxes boot from an **Ubuntu 24.04 LTS** Golden AMI (`infra/packer/sandbox.pkr.hcl`) with a **30 GB encrypted `gp3` root EBS volume** (`DeleteOnTermination=true`) running as user **`ubuntu`**:

- **Pre-installed tools** (available on `PATH` via `/home/ubuntu/.local/bin:/usr/local/bin:/usr/bin:/bin`):
  - **Python `3.12`** (installed via `uv python install 3.12`) and **`uv`** (`/home/ubuntu/.local/bin/uv`)
  - **`mise`** (polyglot version manager for target repo toolchains: Node, Go, Java, Python, etc.)
  - **`strands-agents/box`** (`box` CLI for OS-level sandboxing & credential injection)
  - **`goose`** (headless coding agent CLI, pre-installed with `CONFIGURE=false`)
  - **`aws`** (AWS CLI v2), **`git`**, **`curl`**, **`jq`**, **`build-essential`**, **`unzip`**, **`ca-certificates`**
- **Pre-created directories** (owned by `ubuntu:ubuntu`):
  - `/opt/circulex/circulex-agent-runtime` — Checkout & `.venv` of this repository (optionally pre-warmed in the AMI; updated on boot if `EC2_AGENT_RUNTIME_REPO_URL` is set)
  - `/opt/circulex/workspace` — Scratch/workspace directory where target bank repositories should be cloned
- **Bootstrap log:** `/var/log/circulex-bootstrap.log` captures all `cloud-init` UserData stdout/stderr for debugging.

### 2.2 Cloud-Init Bootstrap & `systemd` Execution

When a circular is created, `circulex-backend`'s Temporal control-plane activity `provision_sandbox_ec2` launches an EC2 instance with a `cloud-init` UserData script (`build_sandbox_user_data` in `app/infrastructure/providers/ec2.py`) that:

1. Writes `/opt/circulex/sandbox.env` with per-circular runtime configuration.
2. *(If `EC2_AGENT_RUNTIME_REPO_URL` is configured)* Fetches a read-only GitHub deploy key from AWS SSM Parameter Store (`/circulex/sandbox/github-deploy-key`) to `/home/ubuntu/.ssh/circulex_runtime_deploy_key` and runs `git clone` (or `git pull --ff-only`) into `/opt/circulex/circulex-agent-runtime`.
3. Runs `uv sync --frozen || uv sync` inside `/opt/circulex/circulex-agent-runtime`.
4. Installs, enables, and starts `/etc/systemd/system/circulex-agent-runtime.service`:
   - `User=ubuntu`
   - `WorkingDirectory=/opt/circulex/circulex-agent-runtime`
   - `EnvironmentFile=/opt/circulex/sandbox.env`
   - `Environment=PATH=/home/ubuntu/.local/bin:/usr/local/bin:/usr/bin:/bin`
   - `ExecStart=/home/ubuntu/.local/bin/uv run circulex-agent-runtime`
   - `Restart=always` (`RestartSec=5`), `WantedBy=multi-user.target`

> **Entrypoint Requirement:** The `circulex-agent-runtime` console script (`[project.scripts]` in `pyproject.toml`) **must run a long-lived Temporal worker** polling `TEMPORAL_TASK_QUEUE`. Because the `systemd` unit is enabled (`systemctl enable --now`) with `Restart=always`, the worker starts automatically both on initial boot and whenever the EC2 instance is resumed from a stopped state.

### 2.3 Environment Variables Available in `/opt/circulex/sandbox.env`

`circulex-backend` injects the following variables into `sandbox.env`:

| Variable | Description |
| :--- | :--- |
| `CIRCULAR_ID` | UUID of the regulatory circular assigned to this sandbox |
| `AWS_REGION` | AWS region of the S3 bucket / SSM parameters |
| `AWS_S3_BUCKET_NAME` | Shared S3 bucket name (`circulars/*` and `reports/*`) |
| `CIRCULAR_S3_KEY` | S3 object key of the uploaded regulatory circular document |
| `BACKEND_API_URL` | Base URL of `circulex-backend` (trailing slash stripped) for on-demand token calls |
| `SANDBOX_API_JWT` | Circular-bound HS256 Bearer JWT (TTL: `TEMPORAL_PR_REVIEW_TIMEOUT_DAYS + 1` days) |
| `TEMPORAL_ADDRESS` | Temporal gRPC endpoint (`host:port`) |
| `TEMPORAL_NAMESPACE` | Temporal namespace |
| `TEMPORAL_TASK_QUEUE` | Dedicated per-circular queue (`sandbox-{circular_id}`) |
| `AI_GATEWAY_URL` | OpenAI-compatible AI Gateway base URL |
| `MODEL_REASONING` | Deterministic model ID for `reasoning` tier |
| `MODEL_EXTRACTION` | Deterministic model ID for `extraction` tier |
| `MODEL_CODING` | Deterministic model ID for `coding` tier |

> **Security note on secrets:** Bank MCP credentials and GitHub installation tokens are never written to `sandbox.env` and are fetched on demand from `circulex-backend` using `SANDBOX_API_JWT`. In local dev, `AI_GATEWAY_API_KEY` and optional `TEMPORAL_API_KEY`/`TEMPORAL_TLS_ENABLED` are read from `.env` or environment; in production EC2 environments, secret injection should avoid `UserData` and pull secrets from AWS Secrets Manager via `CirculexSandboxRole`.

### 2.4 AWS IAM Permissions & Network Boundaries

- **Network:** Sandboxes launch with **0 inbound security group rules** (in a private subnet when configured) and communicate outbound only (Temporal gRPC, AWS S3/SSM/Bedrock, `BACKEND_API_URL`, GitHub HTTPS, and bank MCP servers).
- **S3 IAM Scope:** Read-only on `circulars/*` (to download `CIRCULAR_S3_KEY`) and read/write on `reports/*` (to upload validation/backtest reports under `reports/{team_id}/{circular_id}/...`). Sandboxes cannot delete source circulars or access EC2/provisioning APIs.
- **SSM IAM Scope:** Read access to `/circulex/sandbox/*` (used at bootstrap for `/circulex/sandbox/github-deploy-key`, and available for shared sandbox parameters).

### 2.5 Temporal Worker Contract & EC2 Stop/Start Lifecycle

`CircularImplementationWorkflow` (`circulex-backend/app/workflows/circular_workflow.py`) dispatches two activities onto `TEMPORAL_TASK_QUEUE` (`sandbox-{circular_id}`):

1. **`run_compliance_pipeline`**
   - **Timeouts:** `schedule_to_start_timeout = boot_timeout_seconds` (default `300s` — the worker must boot and begin polling within 5 minutes), `start_to_close_timeout = 2h`, `heartbeat_timeout = 2m`, `maximum_attempts = 2`.
   - **Input (`RunCompliancePipelineInput`):**
     ```python
     @dataclass
     class TargetRepositorySpec:
         repository_id: str
         github_repo_id: int
         full_name: str
         default_branch: str
         github_installation_id: int


     @dataclass
     class RunCompliancePipelineInput:
         circular_id: str
         s3_object_key: str
         repositories: list[TargetRepositorySpec]
         circular_title: str = ""
         regulator: str | None = None
         reference_number: str | None = None
     ```
   - **Output (`list[PullRequestResult]`):**
     ```python
     @dataclass
     class PullRequestResult:
         repository_id: str
         branch_name: str
         pr_number: int
         pr_url: str
     ```
   - Control-plane activity `record_circular_pull_requests` persists these results onto `circular_repositories` so incoming GitHub PR webhooks signal this workflow.

2. **`apply_pr_feedback`**
   - **Timeouts:** `schedule_to_start_timeout = boot_timeout_seconds` (default `300s`), `start_to_close_timeout = 1h`, `heartbeat_timeout = 2m`.
   - **Input (`ApplyPrFeedbackInput`):**
     ```python
     @dataclass
     class ApplyPrFeedbackInput:
         circular_id: str
         team_id: str
         repository_full_name: str
         pr_number: int
         feedback: str
         branch_name: str = ""
     ```

> **Heartbeats & Stop/Resume Caveats:**
> - **Call `activity.heartbeat(...)` regularly** (well inside the `2m` `heartbeat_timeout`) during LLM calls, `goose` runs, and test suites; otherwise Temporal will time out and retry the activity.
> - **EC2 Stop/Start During PR Review:** If `EC2_SANDBOX_STOP_ON_PR_WAIT=true`, the backend stops the EC2 instance after `run_compliance_pipeline` finishes and restarts it (`start_instances`) when PR review feedback arrives (bounded by `pr_review_timeout_days`, default `14` days). The root EBS volume—including `/opt/circulex/workspace/...`—**persists across stop/start**, while 1-hour GitHub installation tokens expire and must be re-fetched via `POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/github-token`.
> - **Termination:** On PR merge/close, circular deletion, or review timeout, the backend terminates the EC2 instance and destroys the EBS volume.

---

## 3. How Components Interact Inside the EC2 Sandbox

Temporal coordinates coarse-grained durable activities (`run_compliance_pipeline`, `apply_pr_feedback`) on the per-circular task queue `sandbox-{circular_id}`. Inside each activity, the runtime executes a deterministic Python pipeline with atomic disk checkpoints, Strands-based extraction/mapping agents, sandboxed Goose coding and verification runners, and deterministic repository checks:

```text
Temporal Activity (polled on queue: sandbox-{circular_id})
  │
  ▼
[Deterministic Pipeline (`compliance_pipeline.py` / `feedback_pipeline.py`)]
  ├── (1) S3 Download + Document Loader (`pymupdf4llm` / `python-docx`)
  │         └──► [CircularInterpreterAgent] -> checkpoint `01_parsed_circular.json`
  │
  ├── (2) (MCP Streamable HTTP) ──► [Bank Remote MCP Servers]
  │         └──► [PolicyMapperAgent] -> checkpoint `02_implementation_spec.json`
  │                                     (ObligationMappings + ParameterProposals)
  │
  ├── (3) GitOpsClient + Toolchain Prep (`mise`, `uv`, `pnpm`, `go`, `mvnw`/`gradlew`)
  │         └── Clones target repos to `/opt/circulex/workspace/<repo>`
  │
  ├── (4) Verification Loop (up to `MAX_CODING_ATTEMPTS = 3`):
  │     ├── [CodingRunner] (`strands-agents/box` Read-Write `profile.toml` + Goose)
  │     ├── [Deterministic Verifier] (`verify_repository` runs detected repo checks)
  │     └── [VerificationRunner] (`strands-agents/box` Read-Only `verifier_profile.toml` + Goose)
  │           └── Audits diffs against spec & writes fail-closed `.circulex/verification_verdict.json`,
  │               `.circulex/prs/<repo>/PR.md`, and `.circulex/commit_messages.json`
  │
  └── (5) Outer Runtime Delivery & Telemetry:
        └── Pushes branches, opens/updates GitHub PRs, uploads `compliance_report.json` to S3,
            and flushes idempotent token metrics to `POST /v1/internal/sandboxes/{id}/usage`
```

### Key Design Principles
- **Deterministic Outer Control Flow:** Outer Python pipeline code controls document loading, checkpointing, toolchain prep, test execution, Git/PR operations, and S3 uploads—ensuring reproducible execution and clean Temporal retry resumption.
- **Dual-Goose Read-Write / Read-Only Separation:** `CodingRunner` edits target repositories inside a Read-Write `box` profile (`policies/profile.toml`), while `VerificationRunner` audits the resulting `git diff` and check outputs inside a separate Read-Only repository `box` profile (`policies/verifier_profile.toml`) that can write only under `/opt/circulex/workspace/.circulex/`.
- **Strict Backend Boundary (Tokens, MCP Config & Usage Telemetry):** `circulex-agent-runtime` returns opened PR metadata (`PullRequestResult`) via Temporal and uploads `BankComplianceReport` JSON to S3 (`reports/{team_id}/{circular_id}/compliance_report.json`). Its only direct HTTP calls to `circulex-backend` (authenticated with `SANDBOX_API_JWT`) are:
  - `POST {BACKEND_API_URL}/v1/internal/sandboxes/{circular_id}/github-token` — fetches on-demand, 1-hour, repository-scoped GitHub App installation tokens.
  - `POST {BACKEND_API_URL}/v1/internal/sandboxes/{circular_id}/mcp-servers` — fetches active team MCP server endpoints and resolved outbound auth headers for the outer runtime's MCP client.
  - `POST {BACKEND_API_URL}/v1/internal/sandboxes/{circular_id}/usage` — flushes idempotent LLM token usage events (`UsageTracker`).

---

## 4. Connecting Python Agents to Goose

### Active Implementation: Headless Subprocess Wrapped in `strands-agents/box`
1. **Coding Step (`CodingRunner`):** The outer runtime renders `/opt/circulex/workspace/.circulex/task.md` containing regulatory clauses, obligation mappings, detected check commands, and any prior attempt failures, then invokes Goose headlessly inside Read-Write `strands-agents/box`:
   ```bash
   box run --no-banner /opt/circulex/circulex-agent-runtime/policies/profile.toml -- \
     run --name <session_name> --with-builtin developer -i .circulex/task.md
   ```
2. **Audit & PR Authoring Step (`VerificationRunner`):** After deterministic checks pass (`verify_repository`), the outer runtime renders `.circulex/verify_task.md` and invokes a second Goose pass inside Read-Only `strands-agents/box` (`policies/verifier_profile.toml`) to verify spec alignment, detect test tampering, and produce `.circulex/verification_verdict.json`, `.circulex/prs/<repo>/PR.md`, and `.circulex/commit_messages.json`.
3. `BoxGooseRunner` constrains Goose to `/opt/circulex/workspace/**`, blocks unauthorized network egress (GitHub, S3, AWS IMDS, localhost), and forwards only AI Gateway credentials while stripping `AWS_*`, `GITHUB_*`, `SANDBOX_API_JWT`, and `TEMPORAL_*`.

---

## 5. Sandbox (`strands-agents/box`) Responsibilities: Backend vs. Agent Runtime

To keep infrastructure provisioning cleanly separated from agent execution, `strands-agents/box` responsibilities are split as follows:

| Layer / Artifact | Lives in `circulex-backend` | Lives in `circulex-agent-runtime` |
| :--- | :--- | :--- |
| **OS Binary Installation** | **Yes** — `infra/packer/sandbox.pkr.hcl` installs the `box` binary (alongside `uv`, `git`, `goose`, `mise`) into the Golden AMI. | **No** |
| **EC2 Bootstrap & `systemd`** | **Yes** — `app/infrastructure/providers/ec2.py` writes `/opt/circulex/sandbox.env` and registers `circulex-agent-runtime.service` so the runtime starts on boot and stop/start resume. | **No** |
| **EC2 Lifecycle (`run`/`stop`/`start`/`terminate`)** | **Yes** — Temporal Control-Plane Worker (`app/workflows/`) manages the EC2 instance lifecycle. | **No** |
| **Dogwood Policies (`.cedar`)** | **No** | **Yes** — Defines Read-Write coding (`policies/profile.toml` + `policies/dogwood.cedar`) and Read-Only verification (`policies/verifier_profile.toml` + `policies/verifier_dogwood.cedar`) policies so Goose has zero GitHub/S3/SSM access. |
| **`box` Credential Isolation** | **No** (Backend mints 1-hr repo-scoped GitHub tokens & decrypts MCP headers on demand; EC2 IAM Role only reads `circulars/*`, writes `reports/*`, and reads SSM `/circulex/sandbox/*`). | **Yes** — `BoxGooseRunner` strips `AWS_*`, `GITHUB_*`, `SANDBOX_API_JWT`, and `TEMPORAL_*` before invoking `box`, passing only AI Gateway env vars to Goose while keeping GitHub/MCP/S3 credentials strictly in the outer Python runtime. |
| **Invoking `box run ...`** | **No** | **Yes** — `CodingRunner` and `VerificationRunner` invoke `box run --no-banner ...` against `/opt/circulex/workspace`. |

---

## 6. Git & GitHub Operations Contract (Outer Runtime vs. Coding Agent)

To prevent the AI coding agent from pushing unverified code or leaking credentials, Git and GitHub operations are strictly owned by the **outer `circulex-agent-runtime` Python Temporal worker** (outside `strands-agents/box`):

1. **Receive Target Repositories (`RunCompliancePipelineInput`):**
   - Temporal passes `repositories: list[TargetRepositorySpec]` (`repository_id`, `github_repo_id`, `full_name`, `default_branch`, `github_installation_id`) to `run_compliance_pipeline`.
2. **Fetch On-Demand Scoped GitHub Tokens:**
   - Before `git clone`, `git push`, or PR creation (and whenever a 1-hour token nears expiry—including days later during `apply_pr_feedback`), the outer Python runtime calls (where `<API_V1_STR>` defaults to `/v1` in `circulex-backend`):
     ```http
     POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/github-token
     Authorization: Bearer {SANDBOX_API_JWT}
     ```
   - `circulex-backend` verifies `SANDBOX_API_JWT`, confirms the sandbox is active (`200 OK`; rejects mismatched/invalid JWT with `401`, inactive/terminated sandbox with `403`, missing sandbox with `404`), and returns 1-hour installation tokens (`ghs_...`) scoped strictly to that circular's `github_repo_id`s:
     ```json
     {
       "circular_id": "<uuid>",
       "tokens": [
         {
           "github_installation_id": 987654,
           "token": "ghs_...",
           "expires_at": "2026-12-09T16:00:00Z",
           "repositories": ["org/repo"]
         }
       ]
     }
     ```
3. **Clone & Branch (Outer Runtime):**
   - Clones each `full_name` into `/opt/circulex/workspace/<repo>` using the short-lived `x-access-token:<ghs_...>` URL via ephemeral `http.extraheader` (without persisting the token in `.git/config` or remote URLs) and checks out `circulex/{slug}-{short_id}` (built by `build_circular_branch_name`).
4. **Sandboxed Coding & Read-Only Verification (`goose` inside `strands-agents/box`):**
   - `CodingRunner` runs Goose inside Read-Write `box` at `/opt/circulex/workspace`, deterministic checks execute via `verify_repository`, and `VerificationRunner` audits diffs inside Read-Only `box` to produce `.circulex/verification_verdict.json`, `PR.md`, and `commit_messages.json`.
5. **Push, Open PR & Upload Report (Outer Runtime):**
   - Fetches a fresh token if needed, pushes commits and opens PRs **only** for repositories with actual changes (returning `[]` when a circular produces `db_only` `ParameterProposal`s), uploads `BankComplianceReport` to `s3://{AWS_S3_BUCKET_NAME}/reports/{team_id}/{circular_id}/compliance_report.json`, and returns `list[PullRequestResult]` from `run_compliance_pipeline`.
   - `circulex-backend`'s control-plane activity `record_circular_pull_requests` persists those PR details into `circular_repositories` (or sets `awaiting_review` for `db_only`) so incoming GitHub PR review/merge webhooks route back to the Temporal workflow.
