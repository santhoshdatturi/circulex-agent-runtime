from strands import Agent
from strands.models.model import Model

from runtime.agents.model_factory import build_model
from runtime.infra.mcp_client import mcp_tools_session
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.temporal import (
    SandboxMcpServer,
    TargetRepositorySpec,
    format_repositories,
)


class PolicyMapperAgent:
    """
    Maps `ParsedCircular` clauses to bank policies/parameters via outer MCP tools
    and produces an `ImplementationSpec`.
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
        repositories: list[TargetRepositorySpec],
        mcp_servers: list[SandboxMcpServer],
    ) -> ImplementationSpec:
        template = self._registry.load("policy_mapper")
        system_prompt = template.render(
            circular_id=parsed.circular_id,
            repositories=format_repositories(repositories),
        )
        model = (
            self._model
            if self._model is not None
            else build_model(template.model_tier, temperature=template.temperature)
        )
        prompt_input = (
            "Map these extracted regulatory clauses to bank policies and target "
            f"repositories:\n\n{parsed.model_dump_json(indent=2)}"
        )

        with mcp_tools_session(mcp_servers) as mcp_tools:
            agent = Agent(
                model=model,
                tools=mcp_tools,
                system_prompt=system_prompt,
                structured_output_model=ImplementationSpec,
                callback_handler=None,
            )
            result = await agent.invoke_async(prompt_input)

        if not isinstance(result.structured_output, ImplementationSpec):
            raise RuntimeError("PolicyMapperAgent did not return ImplementationSpec.")
        return result.structured_output
