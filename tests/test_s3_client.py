from pathlib import Path
from unittest.mock import MagicMock

import pytest

from runtime.config import settings
from runtime.infra import s3_client


async def test_s3_client_downloads_circular_and_uploads_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AWS_S3_BUCKET_NAME", "circulex-bucket")
    fake_boto = MagicMock()

    def _fake_download(bucket: str, key: str, filename: str) -> None:
        assert bucket == "circulex-bucket"
        assert key == "circulars/team-1/rbi-2026.pdf"
        Path(filename).write_bytes(b"%PDF-1.4")

    fake_boto.download_file.side_effect = _fake_download

    dest_dir = tmp_path / "circulars" / "circ-123"
    downloaded = await s3_client.download_circular(
        "circulars/team-1/rbi-2026.pdf",
        dest_dir,
        boto_client=fake_boto,
    )
    assert downloaded == dest_dir / "rbi-2026.pdf"
    assert downloaded.read_bytes() == b"%PDF-1.4"

    report_file = tmp_path / "compliance_report.json"
    report_file.write_text('{"status": "ok"}', encoding="utf-8")
    uploaded_key = await s3_client.upload_report_file(
        report_file,
        team_id="team-1",
        circular_id="circ-123",
        boto_client=fake_boto,
    )
    assert uploaded_key == "reports/team-1/circ-123/compliance_report.json"
    fake_boto.upload_file.assert_called_once_with(
        str(report_file),
        "circulex-bucket",
        "reports/team-1/circ-123/compliance_report.json",
    )
