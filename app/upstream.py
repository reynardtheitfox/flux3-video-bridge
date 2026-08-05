from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import httpx

from app.workflow import Flux3Request

logger = logging.getLogger("marinara-hermes-media-bridge.upstream")
PIXVERSE_TEXT_ENDPOINT = "fal-ai/pixverse/v6/text-to-video"
PIXVERSE_IMAGE_ENDPOINT = "fal-ai/pixverse/v6/image-to-video"


class UpstreamError(RuntimeError):
    def __init__(self, message: str, *, code: str = "UPSTREAM_ERROR") -> None:
        super().__init__(message)
        self.code = code


def read_shared_access_token() -> str:
    """Read the current access token under Hermes's shared-store lock."""
    shared_dir = Path(os.environ.get("HERMES_SHARED_AUTH_DIR", "/nous-shared"))
    if not shared_dir.is_dir():
        raise RuntimeError("Shared Nous OAuth directory is unavailable")
    allowed_files = {"nous_auth.json", "nous_auth.lock"}
    allowed_directories = {"nous-oauth"}
    unexpected = []
    for path in shared_dir.iterdir():
        if path.is_symlink():
            unexpected.append(path.name)
        elif path.name in allowed_files and path.is_file():
            continue
        elif path.name in allowed_directories and path.is_dir():
            continue
        else:
            unexpected.append(path.name)
    if unexpected:
        raise RuntimeError("Shared Nous OAuth directory contains unexpected files")
    shared_path = shared_dir / "nous_auth.json"
    if not shared_path.is_file():
        raise RuntimeError("Shared Nous OAuth store is unavailable")
    lock_path = shared_dir / "nous_auth.lock"
    if not lock_path.is_file() or lock_path.is_symlink():
        raise RuntimeError("Shared Nous OAuth lock is unavailable")
    with lock_path.open("r", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_SH)
        state = json.loads(shared_path.read_text(encoding="utf-8"))
        access_token = state.get("access_token") if isinstance(state, dict) else None
        if not isinstance(access_token, str) or not access_token.strip():
            raise RuntimeError("Shared Nous OAuth store is incomplete")
        expires_at = state.get("expires_at")
        if not isinstance(expires_at, str) or not expires_at.strip():
            raise RuntimeError("Shared Nous OAuth store has no token expiry")
        try:
            expires = datetime.fromisoformat(expires_at.strip().replace("Z", "+00:00"))
        except ValueError:
            raise RuntimeError("Shared Nous OAuth store has invalid token expiry") from None
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires.astimezone(UTC) <= datetime.now(UTC) + timedelta(seconds=120):
            raise RuntimeError("Shared Nous OAuth access token is expired or expiring")
        return access_token.strip()


def bootstrap_profile_from_shared_store() -> None:
    """Fail closed unless the read-only shared access token is available."""
    read_shared_access_token()


class NousFalVideoClient:
    """Deterministic adapter for Hermes' Nous-managed FAL video backend."""

    def __init__(self) -> None:
        if "/opt/hermes" not in sys.path:
            sys.path.insert(0, "/opt/hermes")
        bootstrap_profile_from_shared_store()

    @staticmethod
    def _data_uri(image: bytes, image_mime: str) -> str:
        if image_mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise UpstreamError("Unsupported opening-frame media type")
        return f"data:{image_mime};base64,{base64.b64encode(image).decode('ascii')}"

    @staticmethod
    def _build_request(
        request: Flux3Request,
        image: bytes | None,
        image_mime: str | None,
    ) -> tuple[str, dict[str, Any]]:
        if (image is None) != (image_mime is None):
            raise UpstreamError("Opening-frame bytes and media type must be supplied together")

        image_url = None
        endpoint = PIXVERSE_TEXT_ENDPOINT
        if image is not None and image_mime is not None:
            image_url = NousFalVideoClient._data_uri(image, image_mime)
            endpoint = PIXVERSE_IMAGE_ENDPOINT

        payload: dict[str, Any] = {
            "prompt": request.prompt,
            "resolution": request.resolution,
            "duration": str(request.duration),
            "generate_audio": request.generate_audio,
        }
        if image_url is not None:
            payload["image_url"] = image_url
        else:
            payload["aspect_ratio"] = request.aspect_ratio
        return endpoint, payload

    @staticmethod
    def _run_managed_generation(
        *,
        endpoint: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> str:
        try:
            canonical_idempotency_key = str(uuid.UUID(idempotency_key))
        except (AttributeError, ValueError):
            raise UpstreamError("Invalid managed FAL idempotency key") from None
        try:
            from tools.fal_common import (
                _extract_http_status,
                _ManagedFalSyncClient,
                import_fal_client,
            )
            from tools.managed_tool_gateway import build_vendor_gateway_url

            gateway_origin = build_vendor_gateway_url("fal-queue")
            client = _ManagedFalSyncClient(
                import_fal_client(),
                key=read_shared_access_token(),
                queue_run_origin=gateway_origin,
            )
            try:
                handle = client.submit(
                    endpoint,
                    arguments=payload,
                    headers={"x-idempotency-key": canonical_idempotency_key},
                )
            except Exception as exc:
                status = _extract_http_status(exc)
                if status is not None:
                    raise UpstreamError(
                        f"Nous-managed FAL submission failed (HTTP {status})",
                        code=f"MANAGED_FAL_SUBMIT_HTTP_{status}",
                    ) from None
                raise UpstreamError(
                    "Nous-managed FAL submission failed",
                    code="MANAGED_FAL_SUBMIT_ERROR",
                ) from None
            try:
                result = handle.get()
            except Exception as exc:
                status = _extract_http_status(exc)
                if status is not None:
                    raise UpstreamError(
                        f"Nous-managed FAL result failed (HTTP {status})",
                        code=f"MANAGED_FAL_RESULT_HTTP_{status}",
                    ) from None
                raise UpstreamError(
                    "Nous-managed FAL result failed",
                    code="MANAGED_FAL_RESULT_ERROR",
                ) from None
            video = result.get("video") if isinstance(result, dict) else None
            video_url = video.get("url") if isinstance(video, dict) else None
            if not isinstance(video_url, str) or not video_url.startswith("https://"):
                raise UpstreamError("Nous-managed FAL returned no safe video URL")
            return video_url
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug("Managed FAL generation failed: %s", type(exc).__name__)
            raise UpstreamError("Nous-managed FAL video generation failed") from None

    async def generate_to(
        self,
        request: Flux3Request,
        image: bytes | None,
        image_mime: str | None,
        destination: Path,
        max_bytes: int,
        *,
        idempotency_key: str,
    ) -> None:
        endpoint, payload = self._build_request(request, image, image_mime)
        try:
            video_url = await anyio.to_thread.run_sync(
                partial(
                    self._run_managed_generation,
                    endpoint=endpoint,
                    payload=payload,
                    idempotency_key=idempotency_key,
                )
            )
            await self.download_to(video_url, destination, max_bytes)
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug("Managed FAL bridge operation failed: %s", type(exc).__name__)
            raise UpstreamError("Nous-managed FAL bridge operation failed") from None

    async def download_to(self, url: str, destination: Path, max_bytes: int) -> None:
        if not isinstance(url, str) or not url.startswith("https://"):
            raise UpstreamError("Gateway returned an unsafe video URL")
        from tools.url_safety import (
            async_is_safe_url,
            create_ssrf_safe_async_client,
            redirect_target_from_response,
        )

        async def reject_unsafe_redirect(response: httpx.Response) -> None:
            redirect_url = redirect_target_from_response(response)
            if redirect_url and not await async_is_safe_url(redirect_url):
                raise UpstreamError("Video download redirect was blocked")

        try:
            async with create_ssrf_safe_async_client(
                timeout=httpx.Timeout(300.0),
                follow_redirects=True,
                event_hooks={"response": [reject_unsafe_redirect]},
            ) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise UpstreamError(f"Video download returned HTTP {response.status_code}")
                    declared = response.headers.get("content-length")
                    if declared and int(declared) > max_bytes:
                        raise UpstreamError("Generated video exceeded the configured size limit")
                    total = 0
                    async with await anyio.open_file(destination, "xb") as handle:
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise UpstreamError("Generated video exceeded the configured size limit")
                            await handle.write(chunk)
                        await handle.flush()
                        await anyio.to_thread.run_sync(os.fsync, handle.wrapped.fileno())
        except UpstreamError:
            await anyio.Path(destination).unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            await anyio.Path(destination).unlink(missing_ok=True)
            logger.debug("Video download failed: %s", type(exc).__name__)
            raise UpstreamError("Video download failed") from None
