import contextlib
import json
import logging
import re
from pathlib import Path

from runtime.config import settings
from runtime.schemas.compliance import ParsedCircular
from runtime.schemas.reports import (
    ChangePresentationSummary,
    CommitMessage,
    VerificationResult,
)
from runtime.schemas.temporal import ApplyPrFeedbackInput

logger = logging.getLogger(__name__)

_MAX_SUBJECT_LEN = 72
_DEFAULT_KEY = "__default__"
_CONVENTIONAL_HEADER_RE = re.compile(
    r"^(?P<type>feat|fix|refactor|perf|test|docs|chore|build|ci|style|revert)"
    r"(?P<scope>\([a-zA-Z0-9._/-]+\))?"
    r"(?P<bang>!)?"
    r":\s*(?P<desc>.+)$",
    re.IGNORECASE,
)


def _truncate_at_word_boundary(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    clipped = text[: max_len - 3].rstrip()
    if " " in clipped:
        word_boundary = clipped.rsplit(" ", maxsplit=1)[0].rstrip(",;:- ")
        if word_boundary:
            return f"{word_boundary}..."
    return f"{clipped}..."


def normalize_conventional_subject(raw: str) -> str | None:
    """Validate and normalize a Conventional Commit header to <= 72 chars."""
    first_line = next(
        (
            line.strip()
            for line in raw.replace("\r\n", "\n").splitlines()
            if line.strip()
        ),
        "",
    )
    if not first_line:
        return None

    collapsed = " ".join(first_line.split())
    match = _CONVENTIONAL_HEADER_RE.match(collapsed)
    if match is None:
        return None

    commit_type = match.group("type").lower()
    scope = (match.group("scope") or "").lower()
    bang = match.group("bang") or ""
    desc = match.group("desc").strip().rstrip(".")
    if not desc:
        return None

    prefix = f"{commit_type}{scope}{bang}: "
    max_desc_len = _MAX_SUBJECT_LEN - len(prefix)
    if max_desc_len < 8:
        return None
    return f"{prefix}{_truncate_at_word_boundary(desc, max_desc_len)}"


def _normalize_body(raw: str) -> str:
    lines = [line.rstrip() for line in raw.replace("\r\n", "\n").splitlines()]
    return "\n".join(lines).strip()


def _parse_commit_entry(raw: object) -> CommitMessage | None:
    if isinstance(raw, dict):
        raw_subject = raw.get("subject") or raw.get("header") or raw.get("title")
        raw_body = raw.get("body", "")
        if not isinstance(raw_subject, str):
            return None
        subject = normalize_conventional_subject(raw_subject)
        if subject is None:
            return None
        body = _normalize_body(raw_body) if isinstance(raw_body, str) else ""
        return CommitMessage(subject=subject, body=body)

    if isinstance(raw, str):
        normalized = raw.replace("\r\n", "\n").strip()
        if not normalized:
            return None
        if "\n\n" in normalized:
            raw_subject, raw_body = normalized.split("\n\n", maxsplit=1)
        elif "\n" in normalized:
            raw_subject, raw_body = normalized.split("\n", maxsplit=1)
        else:
            raw_subject, raw_body = normalized, ""
        subject = normalize_conventional_subject(raw_subject)
        if subject is None:
            return None
        return CommitMessage(subject=subject, body=_normalize_body(raw_body))

    return None


def clear_commit_messages_file(path: Path | None = None) -> None:
    """Remove any stale `.circulex/commit_messages.json` before a coding run."""
    target = path or settings.global_commit_messages_file
    with contextlib.suppress(OSError):
        target.unlink(missing_ok=True)


def load_commit_messages(path: Path | None = None) -> dict[str, CommitMessage]:
    """Load and validate per-repository commit messages written by the coding agent."""
    target = path or settings.global_commit_messages_file
    if not target.is_file():
        return {}

    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring unreadable commit messages file %s: %s", target, exc)
        return {}

    if not isinstance(payload, dict):
        logger.warning("Ignoring non-object commit messages payload in %s.", target)
        return {}

    if "subject" in payload and isinstance(payload.get("subject"), str):
        parsed = _parse_commit_entry(payload)
        return {_DEFAULT_KEY: parsed} if parsed is not None else {}

    parsed_map: dict[str, CommitMessage] = {}
    for raw_key, raw_entry in payload.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            continue
        parsed = _parse_commit_entry(raw_entry)
        if parsed is not None:
            parsed_map[raw_key.strip()] = parsed
    return parsed_map


def _lookup_repo_commit_message(
    messages: dict[str, CommitMessage],
    repo_full_name: str,
    *,
    allow_default: bool,
) -> CommitMessage | None:
    if repo_full_name in messages:
        return messages[repo_full_name]

    repo_dir_name = repo_full_name.rsplit("/", maxsplit=1)[-1]
    if repo_dir_name in messages:
        return messages[repo_dir_name]

    repo_dir_lower = repo_dir_name.lower()
    for key, msg in messages.items():
        if key == _DEFAULT_KEY:
            continue
        cleaned_key = key.strip().strip("./").rstrip("/")
        key_leaf = cleaned_key.rsplit("/", maxsplit=1)[-1].lower()
        if cleaned_key.lower() == repo_full_name.lower() or key_leaf == repo_dir_lower:
            return msg

    if allow_default and _DEFAULT_KEY in messages:
        return messages[_DEFAULT_KEY]
    return None


def _format_files_line(changed_files: list[str]) -> str:
    if not changed_files:
        return ""
    if len(changed_files) <= 6:
        return f"Files: {', '.join(changed_files)}"
    shown = ", ".join(changed_files[:6])
    return f"Files: {shown} (+{len(changed_files) - 6} more)"


def build_compliance_fallback_commit_message(
    *,
    circular_id: str,
    parsed: ParsedCircular,
    verification: VerificationResult,
    presentation: ChangePresentationSummary | None = None,
) -> CommitMessage:
    """Build a Conventional Commit fallback from presentation/diff metadata."""
    repo_changes = []
    if presentation is not None:
        repo_changes = [
            c
            for c in presentation.parameter_changes
            if c.repository == verification.repo_full_name
        ] or list(presentation.parameter_changes)

    if repo_changes:
        names = ", ".join(
            dict.fromkeys(
                c.parameter_or_rule for c in repo_changes[:2] if c.parameter_or_rule
            )
        )
        raw_subject = (
            f"feat(compliance): update {names} for {circular_id}"
            if names
            else f"feat(compliance): implement {parsed.title or circular_id}"
        )
    else:
        raw_subject = f"feat(compliance): implement {parsed.title or circular_id}"

    subject = (
        normalize_conventional_subject(raw_subject)
        or normalize_conventional_subject(
            f"feat(compliance): implement circular {circular_id}"
        )
        or "feat(compliance): apply regulatory compliance update"
    )

    body_parts: list[str] = []
    overview = (
        presentation.overview.strip()
        if presentation is not None and presentation.overview.strip()
        else (parsed.summary.strip() or parsed.title.strip())
    )
    if overview:
        body_parts.append(overview)

    if repo_changes:
        bullets = []
        for change in repo_changes[:8]:
            clause_tag = f" (Clause {change.clause_id})" if change.clause_id else ""
            bullets.append(
                f"- {change.parameter_or_rule} in {change.file_path}: "
                f"{change.previous_value} -> {change.new_value}{clause_tag}"
            )
        body_parts.append("\n".join(bullets))

    meta_lines = [
        line
        for line in (
            _format_files_line(verification.changed_files),
            f"Circular: {circular_id}",
        )
        if line
    ]
    body_parts.append("\n".join(meta_lines))
    return CommitMessage(subject=subject, body="\n\n".join(body_parts))


def build_feedback_fallback_commit_message(
    *,
    payload: ApplyPrFeedbackInput,
    verification: VerificationResult,
) -> CommitMessage:
    """Build a Conventional Commit fallback for PR review feedback changes."""
    subject = (
        normalize_conventional_subject(
            f"fix(compliance): address PR #{payload.pr_number} review feedback"
        )
        or "fix(compliance): address pull request review feedback"
    )
    feedback_summary = " ".join(payload.feedback.split())
    if len(feedback_summary) > 400:
        feedback_summary = _truncate_at_word_boundary(feedback_summary, 400)

    body_lines = [
        f"Address review feedback on PR #{payload.pr_number}: {feedback_summary}"
    ]
    files_line = _format_files_line(verification.changed_files)
    if files_line:
        body_lines.append(files_line)
    body_lines.append(f"Circular: {payload.circular_id}")
    return CommitMessage(subject=subject, body="\n\n".join(body_lines))


def _merge_agent_and_fallback(
    agent_msg: CommitMessage | None, fallback: CommitMessage
) -> CommitMessage:
    if agent_msg is None:
        return fallback
    body = agent_msg.body.strip() or fallback.body
    return CommitMessage(subject=agent_msg.subject, body=body)


def resolve_compliance_commit_message(
    *,
    messages: dict[str, CommitMessage],
    repo_full_name: str,
    allow_default: bool,
    circular_id: str,
    parsed: ParsedCircular,
    verification: VerificationResult,
    presentation: ChangePresentationSummary | None = None,
) -> CommitMessage:
    """Resolve coding-agent commit message for a repo with structured fallback."""
    agent_msg = _lookup_repo_commit_message(
        messages, repo_full_name, allow_default=allow_default
    )
    fallback = build_compliance_fallback_commit_message(
        circular_id=circular_id,
        parsed=parsed,
        verification=verification,
        presentation=presentation,
    )
    return _merge_agent_and_fallback(agent_msg, fallback)


def resolve_feedback_commit_message(
    *,
    messages: dict[str, CommitMessage],
    payload: ApplyPrFeedbackInput,
    verification: VerificationResult,
) -> CommitMessage:
    """Resolve coding-agent commit message for PR feedback with structured fallback."""
    agent_msg = _lookup_repo_commit_message(
        messages, payload.repository_full_name, allow_default=True
    )
    fallback = build_feedback_fallback_commit_message(
        payload=payload,
        verification=verification,
    )
    return _merge_agent_and_fallback(agent_msg, fallback)
