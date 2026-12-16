"""Storage service for statement uploads."""

from __future__ import annotations

import threading
from collections.abc import Callable
from functools import lru_cache
from typing import TypeVar

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from infra2_sdk.storage import S3

import src.config
from src.observability import get_logger

logger = get_logger(__name__)
settings = src.config.settings

__all__ = ["StorageError", "StorageService"]

_T = TypeVar("_T")


@lru_cache(maxsize=16)
def _cached_s3(
    bucket: str,
    endpoint_url: str | None,
    public_endpoint_url: str | None,
    access_key_id: str,
    secret_access_key: str,
    region: str,
) -> S3:
    return S3(
        bucket=bucket,
        endpoint_url=endpoint_url,
        public_endpoint_url=public_endpoint_url,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        region=region,
        use_path_style=True,
    )


def _get_s3(
    *,
    bucket: str,
    endpoint_url: str | None,
    public_endpoint_url: str | None = None,
    access_key_id: str | None,
    secret_access_key: str | None,
    region: str,
) -> S3:
    normalized_endpoint = endpoint_url.strip() if isinstance(endpoint_url, str) and endpoint_url.strip() else None
    normalized_public = (
        public_endpoint_url.strip() if isinstance(public_endpoint_url, str) and public_endpoint_url.strip() else None
    )
    if normalized_endpoint is not None and getattr(boto3.client, "__module__", "") == "boto3":
        return _cached_s3(
            bucket,
            normalized_endpoint,
            normalized_public,
            access_key_id or "",
            secret_access_key or "",
            region,
        )
    return S3(
        bucket=bucket,
        endpoint_url=normalized_endpoint,
        public_endpoint_url=normalized_public,
        access_key_id=access_key_id or "",
        secret_access_key=secret_access_key or "",
        region=region,
        use_path_style=True,
    )


class StorageError(Exception):
    """Raised when storage operations fail."""


class StorageService:
    """Simple S3/MinIO storage wrapper."""

    _checked_buckets: set[str] = set()
    _bucket_lock = threading.Lock()

    def __init__(self, bucket: str | None = None) -> None:
        self.bucket = bucket or settings.s3_bucket
        self._region = (settings.s3_region or "").strip() or "us-east-1"
        self.public_bucket = settings.s3_public_bucket or self.bucket
        self._sdk_s3 = _get_s3(
            bucket=self.bucket,
            endpoint_url=settings.s3_endpoint,
            access_key_id=settings.s3_access_key,
            secret_access_key=settings.s3_secret_key,
            region=self._region,
        )
        self.client = self._sdk_s3.client()
        self._public_sdk_s3: S3 | None = None
        if settings.s3_public_endpoint:
            self._public_sdk_s3 = _get_s3(
                bucket=self.public_bucket,
                endpoint_url=self._sdk_s3.endpoint_url,
                public_endpoint_url=settings.s3_public_endpoint,
                access_key_id=settings.s3_public_access_key or self._sdk_s3.access_key_id,
                secret_access_key=settings.s3_public_secret_key or self._sdk_s3.secret_access_key,
                region=self._region,
            )

    def _ensure_bucket(self) -> None:
        with self._bucket_lock:
            if self.bucket in self._checked_buckets:
                return
            try:
                self._sdk_s3.ensure_bucket(self.bucket)
            except (BotoCoreError, ClientError) as exc:
                op = str(getattr(exc, "operation_name", "") or "").lower()
                verb = "create" if op in ("create_bucket", "createbucket") else "access"
                raise StorageError(f"Failed to {verb} bucket {self.bucket}") from exc
            self._checked_buckets.add(self.bucket)

    def _run_s3(self, fn: Callable[[], _T], *, log_msg: str, err_msg: str, **log_ctx: object) -> _T:
        try:
            return fn()
        except (BotoCoreError, ClientError) as exc:
            logger.error(log_msg, error=str(exc), **log_ctx)
            raise StorageError(err_msg) from exc

    def upload_bytes(self, *, key: str, content: bytes, content_type: str | None = None) -> None:
        self._ensure_bucket()
        self._run_s3(
            lambda: self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=content,
                ContentType=content_type or "application/octet-stream",
            ),
            log_msg="Failed to upload to S3",
            err_msg=f"Failed to upload {key} to {self.bucket}",
            bucket=self.bucket,
            key=key,
        )

    def generate_presigned_url(self, *, key: str, expires_in: int | None = None, public: bool = False) -> str:
        ttl = expires_in or settings.s3_presign_expiry_seconds
        if public and not settings.s3_public_endpoint:
            logger.error(
                "Public presigned URL requested but no public S3 client configured", bucket=self.bucket, key=key
            )
            raise StorageError("Public storage client is not configured; cannot generate public presigned URL")
        sdk_target = (self._public_sdk_s3 or self._sdk_s3) if public else self._sdk_s3
        target_bucket = self.public_bucket if public else self.bucket
        return self._run_s3(
            lambda: sdk_target.presign_get(
                key,
                bucket=target_bucket,
                expires_in=ttl,
                public=public,
            ),
            log_msg="Failed to generate presigned URL",
            err_msg=f"Failed to generate presigned URL for {key}",
            bucket=target_bucket,
            key=key,
            public=public,
        )

    def get_object(self, key: str) -> bytes:
        self._ensure_bucket()

        def _read() -> bytes:
            body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
            try:
                return bytes(body.read())
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    close_fn()

        return self._run_s3(
            _read,
            log_msg="Failed to download from S3",
            err_msg=f"Failed to download {key} from {self.bucket}",
            bucket=self.bucket,
            key=key,
        )

    def delete_object(self, key: str) -> None:
        self._ensure_bucket()
        self._run_s3(
            lambda: self.client.delete_object(Bucket=self.bucket, Key=key),
            log_msg="Failed to delete from S3",
            err_msg=f"Failed to delete {key} from {self.bucket}",
            bucket=self.bucket,
            key=key,
        )
