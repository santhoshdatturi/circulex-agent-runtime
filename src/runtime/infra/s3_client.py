import asyncio
from pathlib import Path, PurePosixPath
from typing import Any

import boto3

from runtime.config import settings


def get_s3_client() -> Any:
    """Create a boto3 S3 client configured for `settings.AWS_REGION`."""
    return boto3.client("s3", region_name=settings.AWS_REGION)


async def download_circular(
    s3_key: str,
    destination_dir: Path | None = None,
    *,
    boto_client: Any | None = None,
) -> Path:
    """Download a regulatory circular from S3 into `destination_dir`."""
    target_dir = destination_dir or settings.circulars_dir
    await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)
    filename = PurePosixPath(s3_key).name or "circular.bin"
    target_path = target_dir / filename
    client = boto_client or get_s3_client()
    await asyncio.to_thread(
        client.download_file, settings.AWS_S3_BUCKET_NAME, s3_key, str(target_path)
    )
    return target_path


async def upload_report_file(
    local_path: Path,
    *,
    team_id: str,
    circular_id: str,
    filename: str | None = None,
    boto_client: Any | None = None,
) -> str:
    """Upload a bank-facing compliance report under `reports/{team_id}/{circular_id}/`."""
    object_name = filename or local_path.name
    s3_key = f"reports/{team_id}/{circular_id}/{object_name}"
    client = boto_client or get_s3_client()
    await asyncio.to_thread(
        client.upload_file, str(local_path), settings.AWS_S3_BUCKET_NAME, s3_key
    )
    return s3_key
