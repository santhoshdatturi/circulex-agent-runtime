from strands import Agent
from strands.models.model import Model

from runtime.agents.model_factory import build_model
from runtime.infra.usage_tracker import UsageTracker, record_strands_usage
from runtime.pipeline.document_loader import chunk_markdown
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ParsedCircular, RegulatoryClause


class CircularInterpreterAgent:
    """
    Parses a regulatory circular (with heading-aware chunking for large documents)
    into structured `ParsedCircular` clauses.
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
        circular_text: str,
        circular_title: str = "",
        regulator: str | None = None,
        reference_number: str | None = None,
        usage_tracker: UsageTracker | None = None,
    ) -> ParsedCircular:
        template = self._registry.load("interpreter")
        system_prompt = template.render()
        model = (
            self._model
            if self._model is not None
            else build_model(template.model_tier, temperature=template.temperature)
        )
        chunks = chunk_markdown(circular_text)
        merged_clauses: dict[str, RegulatoryClause] = {}
        first_parsed: ParsedCircular | None = None

        hint_parts = [
            f"{label}: {cleaned}"
            for label, raw in (
                ("Title", circular_title),
                ("Regulator", regulator),
                ("Reference", reference_number),
            )
            if raw and (cleaned := raw.strip())
        ]
        hint_block = (
            f"Known metadata ({'; '.join(hint_parts)}).\n" if hint_parts else ""
        )

        for idx, chunk in enumerate(chunks, start=1):
            agent = Agent(
                model=model,
                system_prompt=system_prompt,
                structured_output_model=ParsedCircular,
                callback_handler=None,
            )
            result = await agent.invoke_async(
                f"Parse the regulatory circular (part {idx}/{len(chunks)}):\n"
                f"{hint_block}\n{chunk}"
            )
            record_strands_usage(
                stage="interpreter",
                model=model,
                fallback_tier=template.model_tier,
                result=result,
                usage_tracker=usage_tracker,
            )
            if not isinstance(result.structured_output, ParsedCircular):
                raise RuntimeError(
                    "CircularInterpreterAgent did not return ParsedCircular."
                )
            parsed = result.structured_output
            if first_parsed is None:
                first_parsed = parsed
            for clause in parsed.clauses:
                merged_clauses.setdefault(clause.clause_id, clause)

        if first_parsed is None:
            raise RuntimeError(
                "CircularInterpreterAgent received no document chunks to parse."
            )
        return first_parsed.model_copy(
            update={"clauses": list(merged_clauses.values())}
        ).with_metadata(
            title=circular_title,
            regulator=regulator,
            reference_number=reference_number,
        )
