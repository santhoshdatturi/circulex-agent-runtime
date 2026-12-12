# Circulex Agent Runtime Architecture

This document outlines the recommended agent framework, inter-agent communication, coding-agent integration, and backend ↔ sandbox boundaries for `circulex-agent-runtime`.

For the detailed internal runtime design (EC2 host directory layout, `src/runtime/` module structure, stage checkpointing, prompt versioning, data classification, and `strands-agents-evals`), see [`RUNTIME_DESIGN.md`](./RUNTIME_DESIGN.md).

---

## 1. Recommended Agent Framework

Because **Temporal** already handles durable execution, retries, and state persistence across long-running regulatory tasks and PR review cycles, `circulex-agent-runtime` should use a **lightweight, code-first Python agent SDK** rather than a competing workflow/state-machine framework (such as LangGraph or CrewAI).

### Primary Recommendation: `strands-agents`
- **Ecosystem alignment:** Built alongside `strands-agents/box`, providing a cohesive stack for OS-level sandboxing, policy enforcement, and credential injection.
- **Native protocol support:** Built-in **MCP client**, **A2A (`strands.multiagent.a2a`)**, and multi-agent **Supervisor ("Agents as Tools" / Swarm)** patterns.
- **Model-agnostic:** Supports Bedrock, Anthropic, OpenAI, Gemini, and other providers.

### Alternative: `pydantic-ai`
- Strong choice if you prioritize strict Pydantic structured outputs for regulatory clause extraction, obligation mapping, and `ty`-friendly static typing, with native MCP and A2A (`fasta2a`) support.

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

> **What is NOT in `sandbox.env`:** `AI_GATEWAY_API_KEY` (fetched at runtime from AWS SSM `/circulex/sandbox/ai-gateway-api-key` via `CirculexSandboxRole`, or read from env in local dev), `TEMPORAL_API_KEY`, and bank MCP server credentials are not written to `sandbox.env`. Never bake secrets into the AMI or prompt text.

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
     ```

> **Heartbeats & Stop/Resume Caveats:**
> - **Call `activity.heartbeat(...)` regularly** (well inside the `2m` `heartbeat_timeout`) during LLM calls, `goose` runs, and test suites; otherwise Temporal will time out and retry the activity.
> - **EC2 Stop/Start During PR Review:** If `EC2_SANDBOX_STOP_ON_PR_WAIT=true`, the backend stops the EC2 instance after `run_compliance_pipeline` finishes and restarts it (`start_instances`) when PR review feedback arrives (bounded by `pr_review_timeout_days`, default `14` days). The root EBS volume—including `/opt/circulex/workspace/...`—**persists across stop/start**, while 1-hour GitHub installation tokens expire and must be re-fetched via `POST {BACKEND_API_URL}/v1/internal/sandboxes/{CIRCULAR_ID}/github-token`.
> - **Termination:** On PR merge/close, circular deletion, or review timeout, the backend terminates the EC2 instance and destroys the EBS volume.

---

## 3. How Components Interact Inside the EC2 Sandbox

Temporal coordinates **coarse-grained durable stages** (`run_compliance_pipeline`, `apply_pr_feedback`) by dispatching activities to the per-task queue `sandbox-{circular_id}`. Inside each activity, the runtime orchestrates specialized agents and deterministic verification:

```text
Temporal Activity (polled on queue: sandbox-{circular_id})
  │
  ▼
[Supervisor Agent (Python)]
  ├── (A2A) ──► [Circular Interpreter Agent]
  │               └── Parses regulatory circular (PDF/text) into structured clauses
  │
  ├── (A2A) ──► [Policy & Obligation Mapper Agent]
  │               └── (MCP Client) ──► [Bank Remote MCP Server]
  │                     Reads existing bank parameters, rules, & maker-checker inputs
  │                     Produces structured Implementation Spec (JSON / Markdown)
  │
  ├── (Subprocess wrapped in strands-agents/box)
  │     └──► [Goose / Kilo Coding Agent]
  │             Edits cloned bank repo, writes tests, runs local checks
  │
  └── (Deterministic Python Post-Step)
        └── Re-runs tests & historical backtests, uploads reports to S3,
            pushes feature branch via git, and opens/updates the GitHub PR
```

### Key Design Principles
- **A2A vs. MCP:**
  - **A2A** handles **agent-to-agent** delegation and artifact exchange (`Supervisor` ↔ `Circular Interpreter` ↔ `Policy Mapper`).
  - **MCP** handles **agent-to-system** data access (reading bank parameters, policies, and maker-checker analyst inputs).
- **Deterministic Verification:** Never rely on the LLM/coding agent to self-report test results or format the final PR. Deterministic Python code re-runs the test/backtest suite, captures metrics, uploads artifacts to S3, pushes commits, and creates the PR with full compliance evidence.
- **Strict Backend Boundary (Token & MCP Config Calls Only):** `circulex-agent-runtime` communicates workflow results and opened PR metadata (`PullRequestResult`) back through Temporal activity outputs/heartbeats and bank-facing S3 compliance reports (`reports/{team_id}/{circular_id}/...`). Its **only** direct HTTP calls to `circulex-backend` (authenticated with `SANDBOX_API_JWT`) are:
  - `POST {BACKEND_API_URL}/v1/internal/sandboxes/{circular_id}/github-token` — fetches on-demand, 1-hour, repository-scoped GitHub App installation tokens.
  - `POST {BACKEND_API_URL}/v1/internal/sandboxes/{circular_id}/mcp-servers` — fetches active team MCP server endpoints and resolved outbound auth headers for the outer runtime's MCP client.

---

## 4. Connecting Python Agents to Goose / Kilo

### Option A: Headless Subprocess Wrapped in `strands-agents/box` (Recommended)
1. The outer runtime writes a global implementation spec (`/opt/circulex/workspace/.circulex/task.md`) containing regulatory clause references, obligation mappings, target files across all cloned repositories, and required check commands.
2. `CodingRunner` invokes Goose headlessly inside `strands-agents/box` rooted at the global workspace (`/opt/circulex/workspace`) so Goose can inspect cross-repo relationships and edit across repositories:
   ```bash
   box run --no-banner /opt/circulex/circulex-agent-runtime/policies/profile.toml -- \
     run --no-session --with-builtin developer -i .circulex/task.md
   ```
3. `box` constrains Goose to `/opt/circulex/workspace/**`, blocks unauthorized network egress (GitHub, S3, AWS IMDS), and forwards only AI Gateway credentials (`OPENAI_HOST`, `OPENAI_BASE_PATH`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `GOOSE_MODEL`) while outer `AWS_*`, `GITHUB_*`, `SANDBOX_API_JWT`, and `TEMPORAL_*` variables are stripped.

### Option B: A2A / ACP Wrapper Around Goose / Kilo
Wrap the `box run ... goose run` execution in a thin Python A2A server (`CodingAgent`) so the Supervisor interacts with Goose/Kilo over the same A2A task/artifact protocol as the non-coding agents—useful if streaming progress updates or multi-turn PR review refinement is needed.

---

## 5. Sandbox (`strands-agents/box`) Responsibilities: Backend vs. Agent Runtime

To keep infrastructure provisioning cleanly separated from agent execution, `strands-agents/box` responsibilities are split as follows:

| Layer / Artifact | Lives in `circulex-backend` | Lives in `circulex-agent-runtime` |
| :--- | :--- | :--- |
| **OS Binary Installation** | **Yes** — `infra/packer/sandbox.pkr.hcl` installs the `box` binary (alongside `uv`, `git`, `goose`, `mise`) into the Golden AMI. | **No** |
| **EC2 Bootstrap & `systemd`** | **Yes** — `app/infrastructure/providers/ec2.py` writes `/opt/circulex/sandbox.env` (`CIRCULAR_ID`, `CIRCULAR_S3_KEY`, `BACKEND_API_URL`, `SANDBOX_API_JWT`, `TEMPORAL_*`) and registers `circulex-agent-runtime.service` so the runtime starts on boot and stop/start resume. | **No** |
| **EC2 Lifecycle (`run`/`stop`/`start`/`terminate`)** | **Yes** — Temporal Control-Plane Worker (`app/workflows/`) manages the EC2 instance lifecycle. | **No** |
| **Dogwood Policies (`.cedar`)** | **No** | **Yes** — Defines default-deny filesystem, process, and network rules (`policies/dogwood.cedar`) so Goose/Kilo has **zero** GitHub/S3/SSM access and can only edit `/opt/circulex/workspace/**`. |
| **`box` Credential Isolation** | **No** (Backend mints 1-hr repo-scoped GitHub tokens & decrypts MCP headers on demand; EC2 IAM Role only reads `circulars/*`, writes `reports/*`, and reads SSM `/circulex/sandbox/*`). | **Yes** — `CodingRunner` strips `AWS_*`, `GITHUB_*`, `SANDBOX_API_JWT`, and `TEMPORAL_*` before invoking `box`, passing only AI Gateway env vars to Goose while keeping GitHub/MCP/S3 credentials strictly in the outer Python runtime. |
| **Invoking `box run ...`** | **No** | **Yes** — `CodingRunner` invokes `box run --no-banner .../policies/profile.toml -- run ...` against the global `/opt/circulex/workspace`. |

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
   - Clones each `full_name` into `/opt/circulex/workspace/<repo>` using the short-lived `x-access-token:<ghs_...>` URL (without persisting the token in `.git/config` or remote URLs) and checks out `circulex/{circular_id}`.
4. **Sandboxed Coding (`goose` inside `strands-agents/box`):**
   - `goose` runs inside `box` at `/opt/circulex/workspace` with **zero GitHub/S3/SSM credentials** and **no outbound GitHub/AWS network access**, reading `/opt/circulex/workspace/.circulex/task.md` and editing files across the cloned repositories.
5. **Verify, Push, Open PR & Return Results (Outer Runtime):**
   - Outer Python runtime runs deterministic tests/backtests per repository, uploads bank-facing compliance reports to `s3://{AWS_S3_BUCKET_NAME}/reports/{team_id}/{circular_id}/...`, fetches a fresh token if needed, pushes commits and opens PRs **only** for repositories with actual changes, and returns `list[PullRequestResult]` (`repository_id`, `branch_name`, `pr_number`, `pr_url`) from `run_compliance_pipeline`.
   - `circulex-backend`'s control-plane activity `record_circular_pull_requests` persists those PR details into `circular_repositories` so incoming GitHub PR review/merge webhooks route back to the Temporal workflow.
