import json
from pathlib import Path

import pytest

from runtime.config import settings
from runtime.pipeline.commit_message import (
    clear_commit_messages_file,
    load_commit_messages,
    normalize_conventional_subject,
    resolve_compliance_commit_message,
    resolve_feedback_commit_message,
)
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.reports import CommitMessage, VerificationResult
from runtime.schemas.temporal import ApplyPrFeedbackInput


def test_normalize_conventional_subject_validates_and_normalizes() -> None:
    assert (
        normalize_conventional_subject("FEAT(AML-Limits): Lower threshold to 50,000.")
        == "feat(aml-limits): Lower threshold to 50,000"
    )
    assert (
        normalize_conventional_subject("fix!: handle null circular payload")
        == "fix!: handle null circular payload"
    )
    long_desc = "update daily transaction reporting limit across retail banking rules and validation checks"
    normalized = normalize_conventional_subject(f"feat(limits): {long_desc}")
    assert normalized is not None
    assert len(normalized) <= 72
    assert normalized.startswith("feat(limits): ")
    assert normalized.endswith("...")

    assert normalize_conventional_subject("Updated files for circular") is None
    assert normalize_conventional_subject("feat(scope):") is None
    assert normalize_conventional_subject("") is None


def test_load_and_clear_commit_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "CIRCULEX_ROOT_DIR", tmp_path)
    target = settings.global_commit_messages_file
    target.parent.mkdir(parents=True, exist_ok=True)

    target.write_text(
        json.dumps(
            {
                "bank-org/core-rules": {
                    "subject": "feat(limits): lower TXN_LIMIT to 50,000",
                    "body": "Align TXN_LIMIT with RBI Clause 3.1.\nUpdate threshold tests.",
                },
                "reporting-svc": "fix(ctr): emit INR currency code\n\nInclude INR in CTR payload.",
                "broken-repo": {"subject": "not conventional", "body": "ignored"},
            }
        ),
        encoding="utf-8",
    )

    loaded = load_commit_messages()
    assert set(loaded.keys()) == {"bank-org/core-rules", "reporting-svc"}
    assert (
        loaded["bank-org/core-rules"].subject
        == "feat(limits): lower TXN_LIMIT to 50,000"
    )
    assert "RBI Clause 3.1" in loaded["bank-org/core-rules"].body
    assert loaded["reporting-svc"].subject == "fix(ctr): emit INR currency code"
    assert loaded["reporting-svc"].body == "Include INR in CTR payload."

    clear_commit_messages_file()
    assert not target.exists()
    assert load_commit_messages() == {}

    target.write_text("{not valid json", encoding="utf-8")
    assert load_commit_messages() == {}


def test_resolve_compliance_commit_message_uses_agent_or_rich_fallback() -> None:
    parsed = ParsedCircular(
        title="Cash Reporting Limit Update",
        summary="Lower cash reporting threshold to 50,000 INR.",
        clauses=[
            RegulatoryClause(
                clause_id="3.1",
                title="Threshold",
                summary="50,000 INR",
                obligation_type="threshold",
            )
        ],
    )
    verification = VerificationResult(
        repo_full_name="bank-org/core-rules",
        passed=True,
        status="passed",
        changed_files=["rules/limits.py", "tests/test_limits.py"],
    )
    spec = ImplementationSpec(
        mappings=[
            ObligationMapping(
                clause_id="3.1",
                bank_policy_ref="TXN_LIMIT",
                current_rule_summary="100_000",
                required_change="50_000",
            )
        ],
    )

    # 1. Agent message matched by directory name keeps subject + empty body gets fallback body
    resolved_from_agent = resolve_compliance_commit_message(
        messages={
            "core-rules": CommitMessage(
                subject="feat(limits): lower TXN_LIMIT to 50,000",
                body="",
            )
        },
        repo_full_name="bank-org/core-rules",
        allow_default=True,
        parsed=parsed,
        verification=verification,
        spec=spec,
    )
    assert resolved_from_agent.subject == "feat(limits): lower TXN_LIMIT to 50,000"
    assert (
        "- Update TXN_LIMIT (100_000 -> 50_000) for Clause 3.1."
        in resolved_from_agent.body
    )
    assert "- Modify rules/limits.py, tests/test_limits.py." in resolved_from_agent.body
    assert "circ-123" not in resolved_from_agent.format()

    # 2. Missing agent message falls back to spec-derived Conventional Commit + bulleted body
    fallback = resolve_compliance_commit_message(
        messages={},
        repo_full_name="bank-org/core-rules",
        allow_default=True,
        parsed=parsed,
        verification=verification,
        spec=spec,
    )
    assert fallback.subject == "feat(compliance): update TXN_LIMIT"
    assert "- Update TXN_LIMIT (100_000 -> 50_000) for Clause 3.1." in fallback.body
    assert "- Modify rules/limits.py, tests/test_limits.py." in fallback.body
    assert "circ-123" not in fallback.format()

    # 3. No mappings with title -> implement {title}; without title -> generic friendly subject
    title_fallback = resolve_compliance_commit_message(
        messages={},
        repo_full_name="bank-org/core-rules",
        allow_default=True,
        parsed=parsed,
        verification=verification,
        spec=None,
    )
    assert (
        title_fallback.subject
        == "feat(compliance): implement Cash Reporting Limit Update"
    )

    untitled_fallback = resolve_compliance_commit_message(
        messages={},
        repo_full_name="bank-org/core-rules",
        allow_default=True,
        parsed=ParsedCircular(title="", summary="Line one\nline two"),
        verification=verification,
        spec=None,
    )
    assert (
        untitled_fallback.subject
        == "feat(compliance): apply regulatory compliance update"
    )
    assert "- Line one line two" in untitled_fallback.body
    assert "circ-123" not in untitled_fallback.format()


def test_resolve_feedback_commit_message_fallback() -> None:
    payload = ApplyPrFeedbackInput(
        circular_id="circ-123",
        team_id="team-1",
        repository_full_name="bank-org/core-rules",
        pr_number=42,
        feedback="Add boundary test for exactly 50,000 INR.",
        branch_name="circulex/cash-reporting-limit-update-circ123",
    )
    verification = VerificationResult(
        repo_full_name="bank-org/core-rules",
        passed=True,
        status="passed",
        changed_files=["tests/test_limits.py"],
    )
    resolved = resolve_feedback_commit_message(
        messages={},
        payload=payload,
        verification=verification,
    )
    assert resolved.subject == "fix(compliance): address PR #42 review feedback"
    assert (
        "- Address PR #42 review feedback: Add boundary test for exactly 50,000 INR."
        in resolved.body
    )
    assert "- Modify tests/test_limits.py." in resolved.body
    assert "circ-123" not in resolved.format()
