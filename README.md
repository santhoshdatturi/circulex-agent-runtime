# Circulex Agent Runtime

Isolated multi-agent execution runtime that runs inside temporary AWS EC2 sandboxes provisioned by `circulex-backend`. It polls a per-circular Temporal task queue (`sandbox-{circular_id}`), orchestrates regulatory analysis and rule implementation using Python agents (A2A + MCP) and a sandboxed coding agent inside [`strands-agents/box`](https://github.com/strands-agents/box), runs verification and backtests, and opens/updates GitHub Pull Requests for compliance review.

For architecture details, sandbox environment contracts, and Temporal worker specifications, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Responsibilities

- **Regulatory Analysis (A2A + MCP):** Coordinates specialized Python agents over A2A and reads bank parameters / maker-checker inputs from remote MCP servers.
- **Sandboxed Code Execution:** Runs coding-agent edits and repo checks inside `strands-agents/box`.
- **Verification & PRs:** Executes repo test suites and backtests, uploads validation reports to S3, pushes feature branches, and creates/updates GitHub PRs.

> **Note:** EC2 provisioning, Packer AMI templates, and Temporal control-plane lifecycle management live in `circulex-backend`, not in this repository.

## Prerequisites

- Python `>= 3.12`
- [`uv`](https://docs.astral.sh/uv/)
- On EC2 sandboxes (provisioned via `circulex-backend`): `git`, `awscli` v2, `mise`, `goose`, and `strands-agents/box`.

## Local Setup

```bash
# Install dependencies
uv sync

# Run the runtime entrypoint
uv run runtime
```

## Development & Verification

```bash
# Run tests
uv run pytest

# Type check
uv run ty check

# Lint & format
uv run ruff check .
uv run ruff format --check .
```
