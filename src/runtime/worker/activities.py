import logging

from temporalio import activity
from temporalio.exceptions import ApplicationError

from runtime.config import settings
from runtime.infra import s3_client
from runtime.infra.backend_client import get_backend_client
from runtime.schemas.temporal import (
    ApplyPrFeedbackInput,
    PullRequestResult,
    RunCompliancePipelineInput,
)
from runtime.worker.heartbeat import heartbeat_scope

logger = logging.getLogger(__name__)


def _validate_circular_id(payload_circular_id: str) -> None:
    if payload_circular_id != settings.CIRCULAR_ID:
        raise ApplicationError(
            f"Activity circular_id {payload_circular_id!r} does not match "
            f"sandbox CIRCULAR_ID {settings.CIRCULAR_ID!r}.",
            non_retryable=True,
        )


@activity.defn(name="run_compliance_pipeline")
async def run_compliance_pipeline(
    payload: RunCompliancePipelineInput,
) -> list[PullRequestResult]:
    """
    Temporal activity executed on `sandbox-{circular_id}` to download the circular,
    run the compliance agents, verify changes, and open GitHub PRs.
    """
    _validate_circular_id(payload.circular_id)

    async with heartbeat_scope(
        interval_seconds=settings.HEARTBEAT_INTERVAL_SECONDS,
        initial_stage="initializing",
    ) as tracker:
        tracker.set_stage("fetching_circular", payload.s3_object_key)
        circular_path = await s3_client.download_circular(
            payload.s3_object_key, settings.circulars_dir
        )
        logger.info("Downloaded circular %s to %s", payload.circular_id, circular_path)

        tracker.set_stage("loading_mcp_servers")
        mcp_servers = await get_backend_client().get_mcp_servers()
        logger.info(
            "Loaded %d active MCP server(s) for circular %s",
            len(mcp_servers),
            payload.circular_id,
        )

        raise NotImplementedError(
            "Compliance pipeline stages (Git, Strands agents, and box runner) "
            "will be wired in Phases 2-4."
        )


@activity.defn(name="apply_pr_feedback")
async def apply_pr_feedback(payload: ApplyPrFeedbackInput) -> None:
    """
    Temporal activity executed on `sandbox-{circular_id}` when a reviewer requests
    changes on an open PR (including after EC2 stop/start resume).
    """
    _validate_circular_id(payload.circular_id)

    async with heartbeat_scope(
        interval_seconds=settings.HEARTBEAT_INTERVAL_SECONDS,
        initial_stage="applying_pr_feedback",
    ) as tracker:
        tracker.set_stage(
            "refreshing_tokens", f"{payload.repository_full_name}#{payload.pr_number}"
        )
        await get_backend_client().get_token_for_repository(
            payload.repository_full_name
        )

        raise NotImplementedError(
            "PR feedback pipeline stages (Git, Strands agents, and box runner) "
            "will be wired in Phases 2-4."
        )
