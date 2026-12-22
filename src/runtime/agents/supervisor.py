from collections.abc import Awaitable, Callable

from strands import Agent, tool
from strands.models.model import Model

from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.model_factory import build_model
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.infra.usage_tracker import UsageTracker, record_strands_usage
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.temporal import (
    SandboxMcpServer,
    TargetRepositorySpec,
    format_repositories,
)

CodingToolFn = Callable[[str, str], Awaitable[str]]
VerifyToolFn = Callable[[str], Awaitable[str]]


class SupervisorAgent:
    """
    Strands Supervisor Agent ("Agents as Tools") coordinating circular
    interpretation, MCP obligation mapping, sandboxed coding, and verification.
    """

    def __init__(
        self,
        *,
        interpreter: CircularInterpreterAgent | None = None,
        policy_mapper: PolicyMapperAgent | None = None,
        registry: PromptRegistry | None = None,
        model: Model | None = None,
    ) -> None:
        self._interpreter = interpreter or CircularInterpreterAgent(
            registry=registry, model=model
        )
        self._policy_mapper = policy_mapper or PolicyMapperAgent(
            registry=registry, model=model
        )
        self._registry = registry or PromptRegistry()
        self._model = model

    async def run(
        self,
        *,
        circular_id: str,
        circular_text: str,
        repositories: list[TargetRepositorySpec],
        mcp_servers: list[SandboxMcpServer],
        run_coding_fn: CodingToolFn,
        verify_fn: VerifyToolFn,
        usage_tracker: UsageTracker | None = None,
    ) -> str:
        parsed_holder: dict[str, ParsedCircular] = {}
        spec_holder: dict[str, ImplementationSpec] = {}

        @tool
        async def interpret_circular() -> str:
            """Extract structured regulatory clauses from the circular document."""
            parsed = await self._interpreter.run(
                circular_id=circular_id,
                circular_text=circular_text,
                usage_tracker=usage_tracker,
            )
            parsed_holder["parsed"] = parsed
            return parsed.model_dump_json(indent=2)

        @tool
        async def map_obligations() -> str:
            """Map extracted clauses to bank policies using connected MCP servers."""
            parsed = parsed_holder.get("parsed")
            if parsed is None:
                return "Error: call interpret_circular before map_obligations."
            spec = await self._policy_mapper.run(
                parsed=parsed,
                mcp_servers=mcp_servers,
                usage_tracker=usage_tracker,
            )
            spec_holder["spec"] = spec
            return spec.model_dump_json(indent=2)

        @tool
        async def run_coding_agent(
            repository_full_name: str, previous_failures: str = ""
        ) -> str:
            """Run Goose inside strands-agents/box for the given repository."""
            return await run_coding_fn(repository_full_name, previous_failures)

        @tool
        async def verify_repository(repository_full_name: str) -> str:
            """Deterministically run tests and backtests for the repository."""
            return await verify_fn(repository_full_name)

        template = self._registry.load("supervisor")
        system_prompt = template.render(
            circular_id=circular_id,
            repositories=format_repositories(repositories),
        )
        model = (
            self._model
            if self._model is not None
            else build_model(template.model_tier, temperature=template.temperature)
        )
        agent = Agent(
            model=model,
            tools=[
                interpret_circular,
                map_obligations,
                run_coding_agent,
                verify_repository,
            ],
            system_prompt=system_prompt,
            callback_handler=None,
        )
        result = await agent.invoke_async(
            f"Implement regulatory circular `{circular_id}` across all target repositories."
        )
        record_strands_usage(
            stage="supervisor",
            model=model,
            fallback_tier=template.model_tier,
            result=result,
            usage_tracker=usage_tracker,
        )
        return str(result)
