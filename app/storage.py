from __future__ import annotations

import asyncio
import re
from pathlib import Path

from .config import get_settings

try:  # boto3 is optional for local development.
    import boto3
except ImportError:  # pragma: no cover - exercised only in minimal environments.
    boto3 = None


_SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,499}$")


def validate_storage_key(key: str) -> str:
    if not _SAFE_KEY.fullmatch(key) or ".." in key or key.startswith("/"):
        raise ValueError("Invalid object storage key")
    return key


def _client():
    settings = get_settings()
    if boto3 is None:
        raise RuntimeError("boto3 is required for object storage")
    kwargs = {
        "service_name": "s3",
        "region_name": settings.storage_region,
        "aws_access_key_id": settings.storage_access_key,
        "aws_secret_access_key": settings.storage_secret_key,
    }
    if settings.storage_endpoint_url:
        kwargs["endpoint_url"] = settings.storage_endpoint_url
    return boto3.client(**kwargs)


def _local_path(key: str) -> Path:
    settings = get_settings()
    root = Path(settings.upload_dir).resolve()
    destination = (root / validate_storage_key(key)).resolve()
    if root not in destination.parents:
        raise ValueError("Invalid local storage path")
    return destination


def uses_remote_storage() -> bool:
    settings = get_settings()
    return bool(settings.storage_required or settings.storage_endpoint_url or (settings.app_env.lower() != "development" and settings.storage_access_key))


async def store_private_object(key: str, content: bytes, content_type: str) -> None:
    key = validate_storage_key(key)
    settings = get_settings()
    if uses_remote_storage():
        if not settings.storage_bucket or not settings.storage_access_key or not settings.storage_secret_key:
            raise RuntimeError("Private object storage is not configured")
        await asyncio.to_thread(
            _client().put_object,
            Bucket=settings.storage_bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
            ServerSideEncryption="AES256",
        )
        return
    destination = _local_path(key)
    await asyncio.to_thread(destination.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(destination.write_bytes, content)


async def private_object_url(key: str, expires_seconds: int = 900) -> str:
    key = validate_storage_key(key)
    settings = get_settings()
    if uses_remote_storage():
        if not settings.storage_bucket:
            raise RuntimeError("Private object storage is not configured")
        return await asyncio.to_thread(
            _client().generate_presigned_url,
            "get_object",
            Params={"Bucket": settings.storage_bucket, "Key": key},
            ExpiresIn=expires_seconds,
        )
    return str(_local_path(key))


async def read_private_object(key: str) -> bytes:
    key = validate_storage_key(key)
    settings = get_settings()
    if uses_remote_storage():
        response = await asyncio.to_thread(_client().get_object, Bucket=settings.storage_bucket, Key=key)
        return await asyncio.to_thread(response["Body"].read)
    return await asyncio.to_thread(_local_path(key).read_bytes)


PUBLIC_CACHE_CONTROL = "public, max-age=31536000, immutable"
PUBLIC_LOCAL_PREFIX = "public"


def _local_public_path(key: str) -> Path:
    settings = get_settings()
    root = (Path(settings.upload_dir) / PUBLIC_LOCAL_PREFIX).resolve()
    destination = (root / validate_storage_key(key)).resolve()
    if root not in destination.parents:
        raise ValueError("Invalid local storage path")
    return destination


async def store_public_object(key: str, content: bytes, content_type: str) -> None:
    """Store a world-readable object (logos, banners) in the public bucket.

    Uses the same S3 client as private storage (STORAGE_ENDPOINT_URL, so Cloudflare R2 works) and
    the STORAGE_PUBLIC_BUCKET bucket. Locally it falls back to uploads/public/, served by
    GET /public/media/{key}. Keys are content-addressed, so objects are cached forever.
    """
    key = validate_storage_key(key)
    settings = get_settings()
    if uses_remote_storage():
        if not settings.storage_public_bucket or not settings.storage_access_key or not settings.storage_secret_key:
            raise RuntimeError("Public object storage is not configured")
        await asyncio.to_thread(
            _client().put_object,
            Bucket=settings.storage_public_bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
            CacheControl=PUBLIC_CACHE_CONTROL,
        )
        return
    destination = _local_public_path(key)
    await asyncio.to_thread(destination.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(destination.write_bytes, content)


async def read_public_object(key: str) -> bytes | None:
    """Read a public-bucket object (used by the API's /public/media fallback). None if missing."""
    key = validate_storage_key(key)
    settings = get_settings()
    if uses_remote_storage():
        def _get() -> bytes | None:
            try:
                response = _client().get_object(Bucket=settings.storage_public_bucket, Key=key)
            except Exception:  # noqa: BLE001 - a missing object is a 404 for the caller
                return None
            return response["Body"].read()

        return await asyncio.to_thread(_get)
    path = _local_public_path(key)
    if not path.is_file():
        return None
    return await asyncio.to_thread(path.read_bytes)


def public_url(key: str | None) -> str | None:
    """Public URL for an object in the public R2 bucket (logos, banners). Contract owned by workstream C.

    With STORAGE_PUBLIC_BASE_URL set (e.g. https://media.twual.com) the object is served by the
    R2 custom domain; in local development it is served by the API at /api/v1/public/media/{key}.
    """
    if not key:
        return None
    settings = get_settings()
    if settings.storage_public_base_url:
        return f"{settings.storage_public_base_url.rstrip('/')}/{key}"
    return f"{settings.public_api_url.rstrip('/')}{settings.api_prefix}/public/media/{key}"
