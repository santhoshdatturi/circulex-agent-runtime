import asyncio
import base64
import os
from collections.abc import Mapping
from pathlib import Path


def lookup_by_repo_name[T](entries: Mapping[str, T], repo_full_name: str) -> T | None:
    """Look up an entry by exact full name, leaf repo name, or case-insensitive normalized key."""
    if repo_full_name in entries:
        return entries[repo_full_name]

    repo_leaf = repo_full_name.rsplit("/", maxsplit=1)[-1]
    if repo_leaf in entries:
        return entries[repo_leaf]

    full_lower = repo_full_name.lower()
    leaf_lower = repo_leaf.lower()
    for key, value in entries.items():
        cleaned = key.strip().strip("./").rstrip("/")
        key_leaf = cleaned.rsplit("/", maxsplit=1)[-1].lower()
        if cleaned.lower() == full_lower or key_leaf == leaf_lower:
            return value
    return None


class GitCommandError(RuntimeError):
    """Raised when a git subprocess exits non-zero (with auth headers redacted)."""


def _encode_basic_token(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")


def _build_extraheader_arg(token: str) -> list[str]:
    encoded = _encode_basic_token(token)
    return [
        "-c",
        f"http.https://github.com/.extraheader=AUTHORIZATION: basic {encoded}",
    ]


def _redact_token(text: str, token: str | None) -> str:
    if not token:
        return text
    return text.replace(token, "***").replace(_encode_basic_token(token), "***")


async def run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    token: str | None = None,
) -> str:
    """Execute a git command asynchronously with non-interactive env and token redaction."""
    cmd = ["git"]
    if token:
        cmd.extend(_build_extraheader_arg(token))
    cmd.extend(args)

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout_b, stderr_b = await proc.communicate()
    stdout = stdout_b.decode("utf-8", errors="replace").rstrip("\r\n")
    stderr = stderr_b.decode("utf-8", errors="replace").strip()

    if proc.returncode != 0:
        safe_err = _redact_token(stderr or stdout, token)
        raise GitCommandError(
            f"git {' '.join(args)} failed (exit={proc.returncode}): {safe_err}"
        )
    return stdout


async def _ensure_circulex_excluded(repo_dir: Path) -> None:
    exclude_path = repo_dir / ".git" / "info" / "exclude"

    def _update() -> None:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing = (
            exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
        )
        if ".circulex/" in existing.splitlines():
            return
        prefix = (
            f"{existing}\n" if existing and not existing.endswith("\n") else existing
        )
        exclude_path.write_text(f"{prefix}.circulex/\n", encoding="utf-8")

    await asyncio.to_thread(_update)


def build_commit_args(message: str) -> list[str]:
    """Build `git commit` args, splitting `<subject>\\n\\n<body>` into separate `-m` flags."""
    normalized = message.replace("\r\n", "\n").strip()
    if "\n\n" in normalized:
        subject, body = (part.strip() for part in normalized.split("\n\n", maxsplit=1))
    else:
        subject, body = normalized, ""
    args = ["commit", "-m", subject]
    if body:
        args.extend(["-m", body])
    return args


class GitOpsClient:
    """Manages outer-runtime Git cloning, branching, excluding `.circulex/`, and pushing."""

    def __init__(
        self,
        *,
        workspace_dir: Path,
        author_name: str = "Circulex Bot",
        author_email: str = "bot@circulex.ai",
    ) -> None:
        self._workspace_dir = workspace_dir
        self._author_name = author_name
        self._author_email = author_email

    def repo_path_for(self, full_name: str) -> Path:
        repo_name = full_name.rsplit("/", maxsplit=1)[-1]
        return self._workspace_dir / repo_name

    async def clone_or_checkout(
        self,
        *,
        full_name: str,
        default_branch: str,
        branch_name: str,
        token: str,
    ) -> Path:
        """Clone `full_name` into workspace (or fetch if present) and checkout `branch_name`."""
        await asyncio.to_thread(self._workspace_dir.mkdir, parents=True, exist_ok=True)
        repo_dir = self.repo_path_for(full_name)
        remote_url = f"https://github.com/{full_name}.git"

        if not (repo_dir / ".git").exists():
            await run_git(
                ["clone", "--branch", default_branch, remote_url, str(repo_dir)],
                token=token,
            )
        else:
            await run_git(["fetch", "origin"], cwd=repo_dir, token=token)
            await self.reset_working_tree(repo_dir)

        await run_git(["checkout", "-B", branch_name], cwd=repo_dir)

        await run_git(["config", "user.name", self._author_name], cwd=repo_dir)
        await run_git(["config", "user.email", self._author_email], cwd=repo_dir)
        await _ensure_circulex_excluded(repo_dir)
        return repo_dir

    async def reset_working_tree(self, repo_dir: Path) -> None:
        """Discard uncommitted changes from a prior failed attempt while preserving `.circulex/`."""
        await run_git(["reset", "--hard", "HEAD"], cwd=repo_dir)
        await run_git(["clean", "-fd", "-e", ".circulex/"], cwd=repo_dir)

    async def changed_files(self, repo_dir: Path) -> list[str]:
        """Return modified/untracked files (excluding `.circulex/`)."""
        output = await run_git(["status", "--porcelain"], cwd=repo_dir)
        return [
            path
            for line in output.splitlines()
            if len(line) > 3 and not (path := line[3:].strip()).startswith(".circulex/")
        ]

    async def diff_stat(self, repo_dir: Path) -> str:
        """Return `git diff --stat` against HEAD."""
        return await run_git(["diff", "--stat", "HEAD"], cwd=repo_dir)

    async def diff_patch(self, repo_dir: Path, *, max_chars: int = 24_000) -> str:
        """Return `git diff` hunks plus previews of untracked repo files (excluding `.circulex/`)."""
        patch = await run_git(["diff", "--unified=3", "HEAD"], cwd=repo_dir)
        untracked_out = await run_git(
            ["ls-files", "--others", "--exclude-standard"], cwd=repo_dir
        )
        parts: list[str] = [patch] if patch.strip() else []
        for raw_rel in untracked_out.splitlines():
            rel_path = raw_rel.strip()
            if not rel_path or rel_path.startswith(".circulex/"):
                continue
            file_path = repo_dir / rel_path
            if file_path.is_file():
                content = await asyncio.to_thread(
                    file_path.read_text, encoding="utf-8", errors="replace"
                )
                parts.append(f"+++ new file: {rel_path}\n{content[:4_000]}")

        combined = "\n\n".join(parts).strip()
        if len(combined) > max_chars:
            return f"{combined[:max_chars]}\n...[diff truncated]..."
        return combined

    async def commit_and_push(
        self,
        repo_dir: Path,
        *,
        branch_name: str,
        message: str,
        token: str,
    ) -> bool:
        """Stage changes (respecting `.git/info/exclude`), commit if dirty, and push."""
        await _ensure_circulex_excluded(repo_dir)
        await run_git(["add", "-A"], cwd=repo_dir)
        staged = await run_git(["diff", "--cached", "--name-only"], cwd=repo_dir)
        if not staged.strip():
            return False

        await run_git(build_commit_args(message), cwd=repo_dir)
        await run_git(
            ["push", "-u", "origin", f"HEAD:refs/heads/{branch_name}"],
            cwd=repo_dir,
            token=token,
        )
        return True
