from strands import Agent
from strands.models.model import Model

from runtime.agents.model_factory import build_model
from runtime.infra.mcp_client import mcp_tools_session
from runtime.infra.usage_tracker import UsageTracker, record_strands_usage
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import (
    ImplementationSpec,
    ParsedCircular,
    PolicyMappingSpec,
)
from runtime.schemas.temporal import SandboxMcpServer


class PolicyMapperAgent:
    """
    Maps `ParsedCircular` clauses to bank policies/parameters via outer MCP tools
    and produces obligation mappings and impact analysis (completely decoupled from
    repositories, code files, tests, comments, and verification commands).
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
        parsed: ParsedCircular,
        mcp_servers: list[SandboxMcpServer],
        usage_tracker: UsageTracker | None = None,
    ) -> ImplementationSpec:
        template = self._registry.load("policy_mapper")
        system_prompt = template.render(circular_id=parsed.circular_id)
        model = (
            self._model
            if self._model is not None
            else build_model(template.model_tier, temperature=template.temperature)
        )
        prompt_input = (
            "Map these extracted regulatory clauses to bank policies and write the "
            f"impact analysis:\n\n{parsed.model_dump_json(indent=2)}"
        )

        with mcp_tools_session(mcp_servers) as mcp_tools:
            agent = Agent(
                model=model,
                tools=mcp_tools,
                system_prompt=system_prompt,
                structured_output_model=PolicyMappingSpec,
                callback_handler=None,
            )
            result = await agent.invoke_async(prompt_input)
        record_strands_usage(
            stage="policy_mapper",
            model=model,
            fallback_tier=template.model_tier,
            result=result,
            usage_tracker=usage_tracker,
        )

        output = result.structured_output
        if isinstance(output, ImplementationSpec):
            return ImplementationSpec(
                circular_id=output.circular_id,
                mappings=output.mappings,
                impact_analysis=output.impact_analysis,
            )
        if not isinstance(output, PolicyMappingSpec):
            raise RuntimeError("PolicyMapperAgent did not return PolicyMappingSpec.")
        return ImplementationSpec(
            circular_id=output.circular_id,
            mappings=output.mappings,
            impact_analysis=output.impact_analysis,
        )
