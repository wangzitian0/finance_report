"""Storage service for statement uploads."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

import boto3
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import BotoCoreError, ClientError
from infra2_sdk.storage import S3

import src.config
from src.observability import get_logger

logger = get_logger(__name__)
settings = src.config.settings

__all__ = ["StorageError", "StorageService", "redact_presigned_url"]

_T = TypeVar("_T")
_REAL_BOTO3_CLIENT = boto3.client
_S3_CLIENT_CACHE: dict[tuple[str, str, str, str, str], tuple[Any, S3 | None]] = {}
_S3_CLIENT_CACHE_LOCK = threading.Lock()


def redact_presigned_url(url: str | None) -> str | None:
    """Strip presigned query secrets and URL fragments while handling empty or invalid inputs."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    query = "&".join(f"{pair.split('=', 1)[0]}=REDACTED" for pair in parts.query.split("&") if pair)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _build_s3_client(
    *,
    bucket: str,
    endpoint_url: str | None,
    access_key_id: str | None,
    secret_access_key: str | None,
    region: str,
) -> tuple[Any, S3 | None]:
    if isinstance(endpoint_url, str) and endpoint_url.strip():
        normalized_endpoint = endpoint_url.strip()
        use_cache = boto3.client is _REAL_BOTO3_CLIENT
        cache_key = (
            bucket,
            normalized_endpoint,
            access_key_id or "",
            secret_access_key or "",
            region,
        )
        if use_cache:
            with _S3_CLIENT_CACHE_LOCK:
                cached = _S3_CLIENT_CACHE.get(cache_key)
            if cached is not None:
                return cached
        use_env = (
            os.environ.get("S3_ENDPOINT", "").strip() == normalized_endpoint
            and os.environ.get("S3_BUCKET", "").strip() == bucket
            and os.environ.get("S3_ACCESS_KEY", "").strip() == (access_key_id or "")
            and os.environ.get("S3_SECRET_KEY", "").strip() == (secret_access_key or "")
            and (os.environ.get("S3_REGION", "").strip() or "us-east-1") == region
        )
        sdk_s3 = (
            S3.from_env()
            if use_env
            else S3(
                bucket=bucket,
                endpoint_url=normalized_endpoint,
                access_key_id=access_key_id or "",
                secret_access_key=secret_access_key or "",
                region=region,
                use_path_style=True,
            )
        )
        built = (sdk_s3.client(), sdk_s3)
        if not use_cache:
            return built
        with _S3_CLIENT_CACHE_LOCK:
            return _S3_CLIENT_CACHE.setdefault(cache_key, built)
    # Moto-backed tests unset `s3_endpoint` (None) so boto3 routes requests in-process without a live server.
    cfg = BotocoreConfig(
        region_name=region,
        signature_version="s3v4",
        connect_timeout=5.0,
        read_timeout=10.0,
        s3={"addressing_style": "path"},
    )
    return (
        boto3.client(
            "s3",
            endpoint_url=None,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
            config=cfg,
        ),
        None,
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
        self.client, self._sdk_s3 = _build_s3_client(
            bucket=self.bucket,
            endpoint_url=settings.s3_endpoint,
            access_key_id=settings.s3_access_key,
            secret_access_key=settings.s3_secret_key,
            region=self._region,
        )
        self._public_sdk_s3: S3 | None = None
        if self._sdk_s3 is not None and settings.s3_public_endpoint:
            self._public_sdk_s3 = S3(
                bucket=self.public_bucket,
                endpoint_url=settings.s3_endpoint,
                public_endpoint_url=settings.s3_public_endpoint,
                access_key_id=settings.s3_public_access_key or self._sdk_s3.access_key_id,
                secret_access_key=settings.s3_public_secret_key or self._sdk_s3.secret_access_key,
                region=self._region,
                use_path_style=True,
            )

    def _ensure_bucket(self) -> None:
        with self._bucket_lock:
            if self.bucket in self._checked_buckets:
                return
            try:
                if self._sdk_s3 is not None:
                    self._sdk_s3.ensure_bucket(self.bucket)
                else:
                    try:
                        self.client.head_bucket(Bucket=self.bucket)
                    except ClientError as exc:
                        code = str(exc.response.get("Error", {}).get("Code", ""))
                        if code not in {"404", "NoSuchBucket", "NotFound"}:
                            raise
                        kwargs: dict[str, Any] = {"Bucket": self.bucket}
                        if self._region and self._region != "us-east-1":
                            kwargs["CreateBucketConfiguration"] = {"LocationConstraint": self._region}
                        self.client.create_bucket(**kwargs)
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
        if self._sdk_s3 is not None:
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
        return self._run_s3(
            lambda: self.client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=ttl,
            ),
            log_msg="Failed to generate presigned URL",
            err_msg=f"Failed to generate presigned URL for {key}",
            bucket=self.bucket,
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
