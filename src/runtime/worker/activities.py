from temporalio import activity
from temporalio.exceptions import ApplicationError

from runtime.config import settings
from runtime.pipeline.compliance_pipeline import run_compliance_pipeline_impl
from runtime.pipeline.feedback_pipeline import apply_pr_feedback_impl
from runtime.schemas.temporal import (
    ApplyPrFeedbackInput,
    PullRequestResult,
    RunCompliancePipelineInput,
)
from runtime.worker.heartbeat import heartbeat_scope


def _validate_circular_id(circular_id: str) -> None:
    if circular_id != settings.CIRCULAR_ID:
        raise ApplicationError(
            f"Sandbox bound to circular {settings.CIRCULAR_ID!r}, got {circular_id!r}.",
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
        return await run_compliance_pipeline_impl(payload, tracker=tracker)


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
        await apply_pr_feedback_impl(payload, tracker=tracker)
