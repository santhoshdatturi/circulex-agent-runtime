"""
Automate local EC2-like Docker testing of `circulex-agent-runtime`, `strands-agents/box`,
Dogwood policies, and Goose.

Usage:
    uv run python scripts/docker_test.py
    uv run python scripts/docker_test.py --suite box
    uv run python scripts/docker_test.py --suite shell
    uv run python scripts/docker_test.py --rebuild
"""

import argparse
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_COMPOSE_FILE = _REPO_ROOT / "docker" / "docker-compose.yml"

_SMOKE_COMMANDS = (
    "set -euo pipefail\n"
    "uv sync --frozen\n"
    "uv run ruff check .\n"
    "uv run ty check\n"
    "uv run pytest\n"
    "mkdir -p /opt/circulex/workspace\n"
    "PROFILE=$(uv run python -c 'from runtime.agents.coding_runner import CodingRunner; print(CodingRunner()._resolve_profile_path())')\n"
    "VERIFIER_PROFILE=$(uv run python -c 'from runtime.agents.verification_runner import VerificationRunner; print(VerificationRunner()._resolve_profile_path())')\n"
    "cd /opt/circulex/workspace\n"
    'box run --no-banner "$PROFILE" -- --version\n'
    'box run --no-banner "$VERIFIER_PROFILE" -- --version\n'
    "cd /opt/circulex/circulex-agent-runtime\n"
    "uv run python scripts/local_run.py --reset --root-dir /opt/circulex --coding-mode mock\n"
)

_BOX_E2E_COMMAND = (
    "set -euo pipefail\n"
    "uv run python scripts/local_run.py --reset --root-dir /opt/circulex --coding-mode box\n"
)


def _compose_cmd(*args: str) -> list[str]:
    return ["docker", "compose", "-f", str(_COMPOSE_FILE), *args]


def _run(cmd: list[str]) -> int:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=_REPO_ROOT, check=False).returncode


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="uv run python scripts/docker_test.py",
        description="Run EC2-parity local sandbox checks inside Docker.",
    )
    parser.add_argument(
        "--suite",
        choices=("smoke", "box", "shell"),
        default="smoke",
        help=(
            "'smoke' runs lint, typecheck, pytest, `box run ... -- --version`, and mock pipeline "
            "(default); 'box' runs smoke plus full LLM + `box` + Goose pipeline; "
            "'shell' opens an interactive bash shell in the container."
        ),
    )
    parser.add_argument(
        "--no-build",
        action="store_true",
        help="Skip `docker compose build` before running.",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Force `docker compose build --no-cache` before running.",
    )
    args = parser.parse_args()

    if args.rebuild:
        rc = _run(_compose_cmd("build", "--no-cache"))
        if rc != 0:
            sys.exit(rc)
    elif not args.no_build:
        rc = _run(_compose_cmd("build"))
        if rc != 0:
            sys.exit(rc)

    if args.suite == "shell":
        sys.exit(_run(_compose_cmd("run", "--rm", "sandbox", "bash")))

    script = _SMOKE_COMMANDS
    if args.suite == "box":
        script = f"{_SMOKE_COMMANDS}{_BOX_E2E_COMMAND}"

    rc = _run(_compose_cmd("run", "--rm", "-T", "sandbox", "bash", "-lc", script))
    sys.exit(rc)


if __name__ == "__main__":
    main()
