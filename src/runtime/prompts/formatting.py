from runtime.schemas.compliance import (
    ObligationMapping,
    ParameterProposal,
    RegulatoryClause,
)
from runtime.schemas.reports import VerificationResult


def format_bullets(items: list[str], empty_label: str = "(none)") -> str:
    if not items:
        return empty_label
    return "\n".join(f"- {item}" for item in items)


def format_clauses_markdown(clauses: list[RegulatoryClause]) -> str:
    if not clauses:
        return "(none)"
    return "\n".join(
        f"- **{c.clause_id}** ({c.obligation_type}"
        + (f", effective {c.effective_date}" if c.effective_date else "")
        + f"): {c.title} — {c.summary}"
        for c in clauses
    )


def format_parameter_values(proposal: ParameterProposal) -> tuple[str, str, str]:
    """Return `(location, current_with_unit, proposed_with_unit)` for display."""
    unit = f" {proposal.unit}" if proposal.unit else ""
    location = proposal.service_or_table or proposal.policy_id
    return location, f"{proposal.current_value}{unit}", f"{proposal.proposed_value}{unit}"


def format_obligation_mappings_markdown(
    mappings: list[ObligationMapping],
    *,
    parameter_label: str = "Parameter delta",
) -> str:
    lines: list[str] = []
    for m in mappings:
        line = (
            f"- **[{m.clause_id}] `{m.bank_policy_ref}`**"
            + (f" [source: `{m.mcp_source}`]" if m.mcp_source else "")
            + f": Current: {m.current_rule_summary} -> Required: {m.required_change}"
        )
        if m.parameter_proposal is not None:
            p = m.parameter_proposal
            location, current_val, proposed_val = format_parameter_values(p)
            line += (
                f"\n  - {parameter_label}: "
                f"`{p.parameter_key}` ({location}): "
                f"`{current_val}` -> `{proposed_val}`"
            )
        lines.append(line)
    return "\n".join(lines) or "(none)"


def format_deterministic_checks_markdown(
    verification: VerificationResult,
    *,
    include_status_header: bool = False,
    include_exit_details: bool = True,
) -> str:
    if verification.status == "skipped" and not verification.checks:
        reason = verification.skipped_reason or "No automated checks defined."
        if include_status_header:
            return f"- **Status:** SKIPPED ({reason})"
        return f"- **SKIPPED**: {reason}"

    if include_status_header:
        lines = [f"- **Status:** {verification.status.upper()}"]
        indent = "  "
    else:
        lines = []
        indent = ""

    for chk in verification.checks:
        outcome = "PASS" if chk.passed else "FAIL"
        details = (
            f"(exit={chk.exit_code}, {chk.duration_seconds}s)"
            if include_exit_details
            else f"({chk.duration_seconds}s)"
        )
        lines.append(f"{indent}- `{' '.join(chk.command)}`: {outcome} {details}")
    return "\n".join(lines)
