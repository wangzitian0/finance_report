from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.extraction import DocumentType, get_known_storage_paths
from src.extraction.orm.layer1 import UploadedDocument
from src.runtime import StorageError
from src.runtime.extension.storage_sweep import _list_storage_keys, sweep_orphaned_storage_objects
from tests.query_budget import capture_sql


def _old_ts(hours: int | None = None) -> datetime:
    offset = timedelta(hours=hours) if hours is not None else timedelta(hours=settings.storage_sweep_grace_period_hours)
    return datetime.now(UTC) - offset - timedelta(minutes=5)


def _make_db_sessionmaker(db: AsyncSession):
    class _FakeCtx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_args):
            return False

    return lambda: _FakeCtx()


@pytest.mark.parametrize(
    ("case", "grace_hours", "expected_deleted", "expect_delete_call"),
    [
        ("orphan", None, 1, True),
        ("known", None, 0, False),
        ("recent", None, 0, False),
        ("delete_error", None, 0, True),
        ("grace_1h", 1, 1, True),
        ("grace_24h", 24, 0, False),
    ],
)
async def test_sweep_orphaned_objects_cases(
    db: AsyncSession, test_user, case, grace_hours, expected_deleted, expect_delete_call
):
    key = f"statements/user-1/{case}/file.pdf"
    if case == "known":
        db.add(
            UploadedDocument(
                user_id=test_user.id,
                file_path=key,
                file_hash="known_hash_sweep_test",
                original_filename="s.pdf",
                document_type=DocumentType.BANK_STATEMENT,
            )
        )
        await db.commit()
    ts = (
        datetime.now(UTC) - timedelta(minutes=5)
        if case == "recent"
        else datetime.now(UTC) - timedelta(hours=2, minutes=5)
        if grace_hours
        else _old_ts()
    )
    mock_storage = MagicMock()
    if case == "delete_error":
        mock_storage.delete_object.side_effect = StorageError("Delete failed")
    with (
        patch("src.runtime.extension.storage_sweep.StorageService", return_value=mock_storage),
        patch("src.runtime.extension.storage_sweep._list_storage_keys", return_value=[(key, ts)]),
        patch("src.runtime.extension.storage_sweep.settings") as mock_settings,
    ):
        mock_settings.environment = settings.environment
        mock_settings.s3_bucket = "test-bucket"
        mock_settings.storage_sweep_grace_period_hours = grace_hours or settings.storage_sweep_grace_period_hours
        assert (
            await sweep_orphaned_storage_objects(
                sessionmaker=_make_db_sessionmaker(db), known_paths_provider=get_known_storage_paths
            )
            == expected_deleted
        )
    assert mock_storage.delete_object.called is expect_delete_call


@pytest.mark.parametrize(
    ("bucket", "list_kw"),
    [
        (None, {}),
        ("test-bucket", {"return_value": []}),
        ("test-bucket", {"side_effect": StorageError("connection error")}),
    ],
)
async def test_sweep_short_circuits_and_handles_list_errors(bucket, list_kw):
    with (
        patch("src.runtime.extension.storage_sweep.settings") as mock_settings,
        patch("src.runtime.extension.storage_sweep.StorageService"),
        patch("src.runtime.extension.storage_sweep._list_storage_keys", **list_kw),
    ):
        mock_settings.s3_bucket = bucket
        assert await sweep_orphaned_storage_objects() == 0
