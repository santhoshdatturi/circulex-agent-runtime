import json

from strands import Agent
from strands.models.model import Model

from runtime.agents.model_factory import build_model
from runtime.infra.usage_tracker import UsageTracker, record_strands_usage
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ObligationMapping
from runtime.schemas.reports import (
    ChangePresentationSummary,
    ObservedParameterChange,
    VerificationResult,
)


def build_fallback_change_presentation(
    mappings: list[ObligationMapping],
    verifications: list[VerificationResult],
) -> ChangePresentationSummary:
    """Deterministic fallback change summary built from MCP mappings and modified files."""
    modified_repos = {v.repo_full_name: v for v in verifications if v.changed_files}
    changes: list[ObservedParameterChange] = []
    for mapping in mappings:
        for repo in sorted(modified_repos):
            files = ", ".join(modified_repos[repo].changed_files)
            changes.append(
                ObservedParameterChange(
                    repository=repo,
                    file_path=files or "(see repository diff)",
                    parameter_or_rule=mapping.bank_policy_ref,
                    previous_value=mapping.current_rule_summary,
                    new_value=mapping.required_change,
                    clause_id=mapping.clause_id,
                    explanation="Derived from bank policy mapping and repository diff.",
                )
            )
    repo_list = ", ".join(sorted(modified_repos)) or "(none)"
    overview = (
        f"Updated compliance parameters across {repo_list} for {len(mappings)} mapped "
        f"obligation(s)."
        if modified_repos
        else "No repository files were modified."
    )
    return ChangePresentationSummary(overview=overview, parameter_changes=changes)


class ChangePresenterAgent:
    """
    Lightweight read-only post-verification agent that inspects `ObligationMapping`
    baselines and actual `git diff` patches to present before/after parameter changes
    to the engineering and compliance team.
    """

    def __init__(
        self,
        *,
        registry: PromptRegistry | None = None,
        model: Model | None = None,
    ) -> None:
        self._registry = registry or PromptRegistry()
        self._model = model

    async def run(
        self,
        *,
        circular_id: str,
        mappings: list[ObligationMapping],
        verifications: list[VerificationResult],
        usage_tracker: UsageTracker | None = None,
    ) -> ChangePresentationSummary:
        if not any(v.changed_files or v.diff_patch for v in verifications):
            return ChangePresentationSummary(
                overview="No repository changes were observed.",
                parameter_changes=[],
            )

        template = self._registry.load("change_presenter")
        system_prompt = template.render(circular_id=circular_id)
        model = (
            self._model
            if self._model is not None
            else build_model(template.model_tier, temperature=template.temperature)
        )

        mappings_payload = json.dumps(
            [m.model_dump() for m in mappings],
            indent=2,
        )
        diffs_sections: list[str] = []
        for ver in verifications:
            if not (ver.changed_files or ver.diff_patch):
                continue
            diffs_sections.append(
                f"### Repository: {ver.repo_full_name}\n"
                f"Changed files: {', '.join(ver.changed_files) or '(none)'}\n"
                f"Diff stat:\n{ver.diff_stat or '(none)'}\n\n"
                f"Patch:\n```diff\n{ver.diff_patch or '(patch unavailable)'}\n```"
            )

        prompt_input = (
            f"Circular ID: {circular_id}\n\n"
            f"## Mapped Bank Obligations (MCP Baseline)\n{mappings_payload}\n\n"
            "## Observed Repository Diffs\n" + "\n\n".join(diffs_sections)
        )

        agent = Agent(
            model=model,
            system_prompt=system_prompt,
            structured_output_model=ChangePresentationSummary,
            callback_handler=None,
        )
        result = await agent.invoke_async(prompt_input)
        record_strands_usage(
            stage="change_presenter",
            model=model,
            fallback_tier=template.model_tier,
            result=result,
            usage_tracker=usage_tracker,
        )
        output = result.structured_output
        if not isinstance(output, ChangePresentationSummary):
            raise RuntimeError(
                "ChangePresenterAgent did not return ChangePresentationSummary."
            )
        return output
