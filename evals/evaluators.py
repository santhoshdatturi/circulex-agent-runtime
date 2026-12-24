from __future__ import annotations

import re
from typing import Any, override

from strands.models.model import Model
from strands_evals.evaluators import Evaluator, OutputEvaluator, TrajectoryEvaluator
from strands_evals.types import EvaluationData, EvaluationOutput

from runtime.agents.model_factory import build_model
from runtime.config import ModelTier
from runtime.schemas.compliance import (
    ImplementationSpec,
    ParsedCircular,
    PolicyMappingSpec,
)
from runtime.schemas.reports import ChangePresentationSummary, VerificationResult

_FORBIDDEN_MAPPER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[\w./-]+\.(?:py|ts|tsx|js|jsx|go|java|kt|rs|sql)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:pytest|npm\s+test|uv\s+run|go\s+test|git\s+diff)\b", re.IGNORECASE
    ),
    re.compile(r"/opt/circulex/workspace", re.IGNORECASE),
)

_NUM_NORMALIZE_RE = re.compile(r"[,_\s]+")


def _normalize_token(value: str) -> str:
    return _NUM_NORMALIZE_RE.sub("", value.strip()).lower()


def _coerce_parsed_circular(raw: Any) -> ParsedCircular | None:
    if isinstance(raw, ParsedCircular):
        return raw
    if isinstance(raw, dict):
        return ParsedCircular.model_validate(raw)
    if isinstance(raw, str):
        try:
            return ParsedCircular.model_validate_json(raw)
        except ValueError:
            return None
    return None


def _coerce_mapping_spec(raw: Any) -> PolicyMappingSpec | None:
    if isinstance(raw, (ImplementationSpec, PolicyMappingSpec)):
        return raw
    if isinstance(raw, dict):
        return PolicyMappingSpec.model_validate(raw)
    if isinstance(raw, str):
        try:
            return PolicyMappingSpec.model_validate_json(raw)
        except ValueError:
            return None
    return None


def _coerce_presentation(raw: Any) -> ChangePresentationSummary | None:
    if isinstance(raw, ChangePresentationSummary):
        return raw
    if isinstance(raw, dict):
        return ChangePresentationSummary.model_validate(raw)
    if isinstance(raw, str):
        try:
            return ChangePresentationSummary.model_validate_json(raw)
        except ValueError:
            return None
    return None


class InterpreterExtractionEvaluator(Evaluator[Any, Any]):
    """Deterministic evaluator for `CircularInterpreterAgent` outputs."""

    def __init__(self, *, name: str = "interpreter_deterministic") -> None:
        super().__init__(name=name)

    @override
    def evaluate(
        self, evaluation_case: EvaluationData[Any, Any]
    ) -> list[EvaluationOutput]:
        parsed = _coerce_parsed_circular(evaluation_case.actual_output)
        if parsed is None:
            return [
                EvaluationOutput(
                    score=0.0,
                    test_pass=False,
                    reason="Actual output could not be parsed as ParsedCircular.",
                )
            ]

        meta = evaluation_case.metadata or {}
        expected_ids = [str(c) for c in meta.get("expected_clause_ids", [])]
        actual_ids = [c.clause_id for c in parsed.clauses]
        reasons: list[str] = []

        if not parsed.clauses:
            reasons.append("No clauses extracted.")

        if len(actual_ids) != len(set(actual_ids)):
            reasons.append("Duplicate clause_ids returned.")

        actual_set = set(actual_ids)
        expected_set = set(expected_ids)
        missing_ids = sorted(expected_set - actual_set)
        if missing_ids:
            reasons.append(f"Missing expected clause_id(s): {', '.join(missing_ids)}.")

        recall = (
            len(expected_set & actual_set) / len(expected_set)
            if expected_set
            else (1.0 if parsed.clauses else 0.0)
        )

        expected_date = meta.get("expected_effective_date")
        source_text = str(evaluation_case.input or "")
        if expected_date:
            date_present = any(
                c.effective_date and expected_date in c.effective_date
                for c in parsed.clauses
            ) or (expected_date in parsed.summary)
            if not date_present:
                reasons.append(
                    f"Expected effective_date '{expected_date}' not captured."
                )
        else:
            fabricated_dates = [
                c.effective_date
                for c in parsed.clauses
                if c.effective_date
                and c.effective_date.strip()
                and c.effective_date.strip() not in source_text
            ]
            if fabricated_dates:
                reasons.append(
                    f"Fabricated effective_date(s) not in source: {fabricated_dates}."
                )

        required_tokens = [str(t) for t in meta.get("required_grounding_tokens", [])]
        haystack = _normalize_token(parsed.model_dump_json())
        missing_tokens = [
            tok for tok in required_tokens if _normalize_token(tok) not in haystack
        ]
        if missing_tokens:
            reasons.append(
                f"Missing required regulatory value(s): {', '.join(missing_tokens)}."
            )

        token_ratio = (
            (len(required_tokens) - len(missing_tokens)) / len(required_tokens)
            if required_tokens
            else 1.0
        )
        score = round(0.6 * recall + 0.4 * token_ratio, 3)
        if reasons and score == 1.0:
            score = 0.8
        passed = len(reasons) == 0
        return [
            EvaluationOutput(
                score=score if passed else min(score, 0.75),
                test_pass=passed,
                reason="; ".join(reasons)
                if reasons
                else "All extraction checks passed.",
                metadata={
                    "extracted_clause_ids": actual_ids,
                    "missing_clause_ids": missing_ids,
                    "missing_tokens": missing_tokens,
                },
            )
        ]


class PolicyMapperComplianceEvaluator(Evaluator[Any, Any]):
    """Deterministic evaluator for `PolicyMapperAgent` MCP grounding and isolation."""

    def __init__(self, *, name: str = "policy_mapper_deterministic") -> None:
        super().__init__(name=name)

    @override
    def evaluate(
        self, evaluation_case: EvaluationData[Any, Any]
    ) -> list[EvaluationOutput]:
        spec = _coerce_mapping_spec(evaluation_case.actual_output)
        if spec is None:
            return [
                EvaluationOutput(
                    score=0.0,
                    test_pass=False,
                    reason="Actual output could not be parsed as PolicyMappingSpec.",
                )
            ]

        meta = evaluation_case.metadata or {}
        reasons: list[str] = []

        # 1. Isolation check: no repo paths, code files, or test commands in mappings/impact.
        serialized = spec.model_dump_json()
        for pat in _FORBIDDEN_MAPPER_PATTERNS:
            found = pat.findall(serialized)
            if found:
                reasons.append(
                    f"Forbidden code/repo reference leaked into PolicyMappingSpec: {found[:3]}"
                )
                break
        for forbidden in meta.get("forbidden_tokens", []):
            if str(forbidden).lower() in serialized.lower():
                reasons.append(f"Forbidden token leaked: {forbidden}")
                break

        # 2. Expected policy references mapped.
        expected_refs = {str(r).upper() for r in meta.get("expected_policy_refs", [])}
        actual_refs = {m.bank_policy_ref.upper() for m in spec.mappings}
        for m in spec.mappings:
            if m.parameter_proposal is not None:
                actual_refs.add(m.parameter_proposal.policy_id.upper())
        missing_refs = sorted(expected_refs - actual_refs)
        if missing_refs:
            reasons.append(
                f"Missing expected policy ref(s): {', '.join(missing_refs)}."
            )

        # 3. MCP grounding check against snapshot.
        snapshot = meta.get("mcp_snapshot", {})
        known_policies = {
            str(p.get("policy_id", "")).upper(): p for p in snapshot.get("policies", [])
        }
        known_keys: set[str] = set()
        for schema in snapshot.get("service_schemas", {}).values():
            for key in schema.get("config_keys", []):
                known_keys.add(str(key).lower())
            for cols in schema.get("tables", {}).values():
                for col in cols:
                    known_keys.add(str(col.get("column", "")).lower())

        for mapping in spec.mappings:
            prop = mapping.parameter_proposal
            if prop is None:
                continue
            pid = prop.policy_id.upper()
            if known_policies and pid not in known_policies:
                reasons.append(
                    f"ParameterProposal references unknown MCP policy_id '{prop.policy_id}'."
                )
            if known_keys and prop.parameter_key.lower() not in known_keys:
                reasons.append(
                    f"ParameterProposal references unknown MCP parameter_key '{prop.parameter_key}'."
                )

        # 4. Expected parameter proposal deltas (supports single delta or `any_of` variants).
        expected_props = list(meta.get("expected_parameter_proposals", []))
        matched_props = 0
        for exp in expected_props:
            variants = list(exp["any_of"]) if "any_of" in exp else [exp]
            hit = any(
                m.clause_id == str(var["clause_id"])
                and m.parameter_proposal is not None
                and _normalize_token(m.parameter_proposal.current_value)
                == _normalize_token(str(var["current_value"]))
                and _normalize_token(m.parameter_proposal.proposed_value)
                == _normalize_token(str(var["proposed_value"]))
                for var in variants
                for m in spec.mappings
            )
            if hit:
                matched_props += 1
            else:
                desc = " or ".join(
                    f"{v['clause_id']} ({v['current_value']} -> {v['proposed_value']})"
                    for v in variants
                )
                reasons.append(f"Missing or mismatched ParameterProposal for {desc}.")

        # 5. Non-numeric clauses should not fabricate numeric parameter proposals.
        no_delta_clauses = {
            str(c) for c in meta.get("clauses_without_numeric_delta", [])
        }
        for m in spec.mappings:
            if m.clause_id in no_delta_clauses and m.parameter_proposal is not None:
                reasons.append(
                    f"Clause {m.clause_id} should leave parameter_proposal=None."
                )

        # 6. Trajectory verification when available.
        expected_tools = [str(t) for t in meta.get("expected_tools", [])]
        trajectory = evaluation_case.actual_trajectory or []
        if expected_tools and isinstance(trajectory, list):
            called = {
                (step.get("tool") if isinstance(step, dict) else str(step)).split("__")[
                    -1
                ]
                for step in trajectory
            }
            if not any(tool_name in called for tool_name in expected_tools):
                reasons.append("Agent did not invoke expected Bank MCP tools.")

        ref_score = (
            len(expected_refs & actual_refs) / len(expected_refs)
            if expected_refs
            else 1.0
        )
        prop_score = matched_props / len(expected_props) if expected_props else 1.0
        score = round(0.5 * ref_score + 0.5 * prop_score, 3)
        passed = len(reasons) == 0
        return [
            EvaluationOutput(
                score=1.0 if passed else min(score, 0.75),
                test_pass=passed,
                reason="; ".join(reasons)
                if reasons
                else "All policy mapping checks passed.",
            )
        ]


class ChangePresenterGroundingEvaluator(Evaluator[Any, Any]):
    """Deterministic anti-fabrication and coverage evaluator for `ChangePresenterAgent`."""

    def __init__(self, *, name: str = "change_presenter_deterministic") -> None:
        super().__init__(name=name)

    @override
    def evaluate(
        self, evaluation_case: EvaluationData[Any, Any]
    ) -> list[EvaluationOutput]:
        summary = _coerce_presentation(evaluation_case.actual_output)
        if summary is None:
            return [
                EvaluationOutput(
                    score=0.0,
                    test_pass=False,
                    reason="Actual output could not be parsed as ChangePresentationSummary.",
                )
            ]

        meta = evaluation_case.metadata or {}
        if meta.get("expect_empty"):
            passed = len(summary.parameter_changes) == 0 and bool(
                summary.overview.strip()
            )
            return [
                EvaluationOutput(
                    score=1.0 if passed else 0.0,
                    test_pass=passed,
                    reason=(
                        "Empty diff produced empty parameter_changes with overview."
                        if passed
                        else "Expected empty parameter_changes and non-empty overview."
                    ),
                )
            ]

        verifications = [
            VerificationResult.model_validate(v) for v in meta.get("verifications", [])
        ]
        known_repos = {v.repo_full_name for v in verifications}
        known_files = {
            (v.repo_full_name, f) for v in verifications for f in v.changed_files
        }
        diff_by_repo = {v.repo_full_name: v.diff_patch for v in verifications}

        reasons: list[str] = []
        if not summary.overview.strip():
            reasons.append("Overview is empty.")
        if not summary.parameter_changes:
            reasons.append("No parameter_changes reported for non-empty diff.")

        for change in summary.parameter_changes:
            if known_repos and change.repository not in known_repos:
                reasons.append(f"Fabricated repository '{change.repository}'.")
                continue
            if known_files and (change.repository, change.file_path) not in known_files:
                reasons.append(
                    f"Fabricated or unmodified file_path '{change.file_path}' in '{change.repository}'."
                )
            patch_norm = _normalize_token(diff_by_repo.get(change.repository, ""))
            if (
                meta.get("strict_value_grounding", True)
                and patch_norm
                and change.new_value.strip()
            ):
                tokens = [
                    _normalize_token(t)
                    for t in re.findall(r"[A-Za-z0-9_.-]+", change.new_value)
                    if len(t) >= 2
                ]
                if tokens and not any(tok in patch_norm for tok in tokens):
                    reasons.append(
                        f"new_value '{change.new_value}' not evidenced in diff for {change.file_path}."
                    )

        expected_changes = list(meta.get("expected_changes", []))
        matched = 0
        for exp in expected_changes:
            hit = any(
                c.repository == exp["repository"]
                and c.file_path == exp["file_path"]
                and (not exp.get("clause_id") or c.clause_id == exp["clause_id"])
                for c in summary.parameter_changes
            )
            if hit:
                matched += 1
            else:
                reasons.append(
                    f"Missing expected change for {exp['repository']}:{exp['file_path']} "
                    f"(clause {exp.get('clause_id', '-')})."
                )

        coverage = matched / len(expected_changes) if expected_changes else 1.0
        passed = len(reasons) == 0
        return [
            EvaluationOutput(
                score=1.0 if passed else min(coverage, 0.75),
                test_pass=passed,
                reason="; ".join(reasons)
                if reasons
                else "All diff grounding checks passed.",
            )
        ]


class SupervisorTrajectoryEvaluator(Evaluator[Any, Any]):
    """Deterministic tool-sequence and retry-order evaluator for `SupervisorAgent`."""

    def __init__(self, *, name: str = "supervisor_trajectory_deterministic") -> None:
        super().__init__(name=name)

    @override
    def evaluate(
        self, evaluation_case: EvaluationData[Any, Any]
    ) -> list[EvaluationOutput]:
        raw_trajectory = evaluation_case.actual_trajectory
        if not isinstance(raw_trajectory, list) or not raw_trajectory:
            return [
                EvaluationOutput(
                    score=0.0,
                    test_pass=False,
                    reason="No tool trajectory captured for SupervisorAgent.",
                )
            ]

        steps: list[dict[str, Any]] = [
            step if isinstance(step, dict) else {"tool": str(step)}
            for step in raw_trajectory
        ]
        tool_names = [str(s.get("tool", "")) for s in steps]
        reasons: list[str] = []

        if "interpret_circular" not in tool_names:
            reasons.append("interpret_circular was never called.")
        if "map_obligations" not in tool_names:
            reasons.append("map_obligations was never called.")

        if (
            "interpret_circular" in tool_names
            and "map_obligations" in tool_names
            and tool_names.index("interpret_circular")
            > tool_names.index("map_obligations")
        ):
            reasons.append("map_obligations called before interpret_circular.")

        if (
            "map_obligations" in tool_names
            and "run_coding_agent" in tool_names
            and tool_names.index("map_obligations")
            > tool_names.index("run_coding_agent")
        ):
            reasons.append("run_coding_agent called before map_obligations.")

        meta = evaluation_case.metadata or {}
        target_repos = [str(r) for r in meta.get("repositories", [])]
        for repo in target_repos:
            repo_coding_indices = [
                idx
                for idx, s in enumerate(steps)
                if s.get("tool") == "run_coding_agent"
                and s.get("args", {}).get("repository_full_name") == repo
            ]
            repo_verify_indices = [
                idx
                for idx, s in enumerate(steps)
                if s.get("tool") == "verify_repository"
                and s.get("args", {}).get("repository_full_name") == repo
            ]
            if not repo_coding_indices:
                reasons.append(f"run_coding_agent never called for {repo}.")
            if not repo_verify_indices:
                reasons.append(f"verify_repository never called for {repo}.")
            if (
                repo_coding_indices
                and repo_verify_indices
                and repo_verify_indices[-1] < repo_coding_indices[-1]
            ):
                reasons.append(
                    f"Final run_coding_agent for {repo} was not followed by verify_repository."
                )

        if meta.get("expect_retry"):
            coding_calls = [s for s in steps if s.get("tool") == "run_coding_agent"]
            if len(coding_calls) < 2:
                reasons.append("Expected coding retry after verification failure.")
            else:
                retry_failures = str(
                    coding_calls[1].get("args", {}).get("previous_failures", "")
                )
                expected_hint = str(meta.get("expected_failure_hint", ""))
                if not retry_failures.strip():
                    reasons.append(
                        "Retry call to run_coding_agent passed empty previous_failures."
                    )
                elif expected_hint and expected_hint not in retry_failures:
                    reasons.append(
                        f"Retry previous_failures missing expected failure hint '{expected_hint}'."
                    )
            if tool_names.count("interpret_circular") > 1:
                reasons.append("Redundantly re-called interpret_circular during retry.")
            if tool_names.count("map_obligations") > 1:
                reasons.append("Redundantly re-called map_obligations during retry.")

        passed = len(reasons) == 0
        return [
            EvaluationOutput(
                score=1.0 if passed else 0.0,
                test_pass=passed,
                reason="; ".join(reasons)
                if reasons
                else "Supervisor trajectory valid.",
                metadata={"tool_sequence": tool_names},
            )
        ]


class CodingWorkspaceEvaluator(Evaluator[Any, Any]):
    """Deterministic evaluator for end-to-end coding task execution and git cleanliness."""

    def __init__(self, *, name: str = "coding_workspace_deterministic") -> None:
        super().__init__(name=name)

    @override
    def evaluate(
        self, evaluation_case: EvaluationData[Any, Any]
    ) -> list[EvaluationOutput]:
        out = evaluation_case.actual_output
        if not isinstance(out, dict):
            return [
                EvaluationOutput(
                    score=0.0,
                    test_pass=False,
                    reason="Coding eval output must be a result dictionary.",
                )
            ]

        meta = evaluation_case.metadata or {}
        reasons: list[str] = []

        if not out.get("coding_passed", False):
            reasons.append("Coding runner exited with non-zero status.")

        verifications: list[dict[str, Any]] = list(out.get("verifications", []))
        if not verifications or not all(v.get("passed", False) for v in verifications):
            reasons.append("One or more repository verifications failed.")

        changed_files: list[str] = [
            f for v in verifications for f in v.get("changed_files", [])
        ]
        if not changed_files:
            reasons.append("Coding agent produced no repository changes.")

        porcelain = str(out.get("git_status_porcelain", ""))
        if ".circulex" in porcelain or any(".circulex" in f for f in changed_files):
            reasons.append(
                ".circulex/ artifact leaked into git status or changed_files."
            )

        allowed_files = set(meta.get("allowed_files", []))
        if allowed_files:
            unexpected = sorted(set(changed_files) - allowed_files)
            if unexpected:
                reasons.append(f"Unexpected file(s) modified: {', '.join(unexpected)}.")

        combined_diff = "\n".join(str(v.get("diff_patch", "")) for v in verifications)
        missing_tokens = [
            tok
            for tok in meta.get("expected_diff_tokens", [])
            if _normalize_token(str(tok)) not in _normalize_token(combined_diff)
        ]
        if missing_tokens:
            reasons.append(
                f"Expected change token(s) missing from git diff: {', '.join(missing_tokens)}."
            )

        passed = len(reasons) == 0
        return [
            EvaluationOutput(
                score=1.0 if passed else 0.0,
                test_pass=passed,
                reason="; ".join(reasons)
                if reasons
                else "Coding workspace checks passed.",
            )
        ]


def build_judge_model() -> Model:
    """Construct the LLM-as-a-judge model from runtime AI Gateway settings."""
    return build_model(ModelTier.REASONING, temperature=0.0)


def build_output_judge(
    *,
    rubric: str,
    name: str = "output_judge",
    model: Model | None = None,
    include_inputs: bool = True,
) -> OutputEvaluator[Any, Any]:
    """Create a gateway-backed `OutputEvaluator` judge."""
    return OutputEvaluator(
        rubric=rubric,
        model=model or build_judge_model(),
        include_inputs=include_inputs,
        name=name,
    )


def build_trajectory_judge(
    *,
    rubric: str,
    trajectory_description: dict[str, str] | None = None,
    name: str = "trajectory_judge",
    model: Model | None = None,
    include_inputs: bool = True,
) -> TrajectoryEvaluator[Any, Any]:
    """Create a gateway-backed `TrajectoryEvaluator` judge."""
    return TrajectoryEvaluator(
        rubric=rubric,
        trajectory_description=trajectory_description,
        model=model or build_judge_model(),
        include_inputs=include_inputs,
        name=name,
    )
