import logging

from temporalio.client import Client
from temporalio.worker import Worker

from runtime.config import settings
from runtime.infra.backend_client import close_backend_client, init_backend_client
from runtime.worker.activities import apply_pr_feedback, run_compliance_pipeline

logger = logging.getLogger(__name__)


async def build_temporal_client() -> Client:
    """Connect to the configured Temporal service."""
    return await Client.connect(
        settings.TEMPORAL_ADDRESS,
        namespace=settings.TEMPORAL_NAMESPACE,
        api_key=settings.TEMPORAL_API_KEY or None,
        tls=settings.TEMPORAL_TLS_ENABLED,
    )


async def run_worker() -> None:
    """Start the long-lived Temporal worker polling `TEMPORAL_TASK_QUEUE`."""
    settings.validate_required()
    client = await build_temporal_client()
    await init_backend_client()
    try:
        worker = Worker(
            client,
            task_queue=settings.TEMPORAL_TASK_QUEUE,
            activities=[run_compliance_pipeline, apply_pr_feedback],
        )
        logger.info(
            "Circulex runtime worker polling queue=%s namespace=%s",
            settings.TEMPORAL_TASK_QUEUE,
            settings.TEMPORAL_NAMESPACE,
        )
        await worker.run()
    finally:
        await close_backend_client()
