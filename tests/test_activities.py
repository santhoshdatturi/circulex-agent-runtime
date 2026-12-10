import pytest
from temporalio.exceptions import ApplicationError

from runtime.config import settings
from runtime.schemas.temporal import ApplyPrFeedbackInput, RunCompliancePipelineInput
from runtime.worker.activities import apply_pr_feedback, run_compliance_pipeline


async def test_activities_reject_mismatched_circular_id_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "CIRCULAR_ID", "circ-expected")

    with pytest.raises(ApplicationError) as exc_info:
        await run_compliance_pipeline(
            RunCompliancePipelineInput(
                circular_id="circ-wrong",
                s3_object_key="circulars/team-1/circ.pdf",
                repositories=[],
            )
        )
    assert exc_info.value.non_retryable is True

    with pytest.raises(ApplicationError) as feedback_exc:
        await apply_pr_feedback(
            ApplyPrFeedbackInput(
                circular_id="circ-wrong",
                team_id="team-1",
                repository_full_name="bank-org/core-rules",
                pr_number=1,
                feedback="Fix rule",
            )
        )
    assert feedback_exc.value.non_retryable is True
