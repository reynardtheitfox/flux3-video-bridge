from __future__ import annotations

import fcntl
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx

from app.workflow import Flux3Request

logger = logging.getLogger("flux3-video-bridge.upstream")
MAX_GATEWAY_JSON_BYTES = 1_048_576


class UpstreamError(RuntimeError):
    pass


def read_shared_access_token() -> str:
    """Read the current access token under Hermes's shared-store lock."""
    shared_dir = Path(os.environ.get("HERMES_SHARED_AUTH_DIR", "/nous-shared"))
    if not shared_dir.is_dir():
        raise RuntimeError("Shared Nous OAuth directory is unavailable")
    allowed = {"nous_auth.json", "nous_auth.lock"}
    unexpected = [
        path.name
        for path in shared_dir.iterdir()
        if path.name not in allowed or path.is_symlink() or not path.is_file()
    ]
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
        return access_token.strip()


def bootstrap_profile_from_shared_store() -> None:
    """Fail closed unless the read-only shared access token is available."""
    read_shared_access_token()


class NousFlux3Client:
    def __init__(self) -> None:
        if "/opt/hermes" not in sys.path:
            sys.path.insert(0, "/opt/hermes")
        bootstrap_profile_from_shared_store()
        from tools.managed_tool_gateway import managed_vendor_endpoints

        endpoints = managed_vendor_endpoints("bfl")
        if not endpoints:
            raise RuntimeError("Nous BFL gateway endpoint is unavailable")
        self.base_url = str(endpoints["base_url"]).rstrip("/")
        self.upload_path = str(endpoints["upload_path"])

    def _headers(self) -> dict[str, str]:
        from tools.managed_tool_gateway import managed_gateway_auth_headers

        headers = managed_gateway_auth_headers(self.base_url, token_reader=read_shared_access_token)
        if not headers:
            raise UpstreamError("No refreshable Nous credential is available")
        return {**headers, "Accept": "application/json"}

    async def _gateway_json(
        self,
        method: str,
        path: str,
        *,
        timeout_seconds: float,
        operation: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds)) as client:
                async with client.stream(
                    method,
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    json=body,
                ) as response:
                    if response.status_code >= 400:
                        raise UpstreamError(
                            f"FLUX 3 gateway returned HTTP {response.status_code} {operation}"
                        )
                    declared = response.headers.get("content-length")
                    if declared and int(declared) > MAX_GATEWAY_JSON_BYTES:
                        raise UpstreamError("FLUX 3 gateway response exceeded the size limit")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_GATEWAY_JSON_BYTES:
                            raise UpstreamError("FLUX 3 gateway response exceeded the size limit")
            payload = json.loads(data)
            if not isinstance(payload, dict):
                raise UpstreamError("FLUX 3 gateway returned a non-object response")
            return payload
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug("FLUX 3 gateway request failed: %s", type(exc).__name__)
            raise UpstreamError(f"FLUX 3 gateway request failed {operation}") from None

    async def submit(self, request: Flux3Request, image: bytes | None, image_mime: str | None) -> str:
        try:
            input_ref: str | None = None
            if image is not None:
                from tools.managed_tool_gateway import build_managed_media_uploader

                uploader = build_managed_media_uploader(
                    self.base_url,
                    self.upload_path,
                    token_reader=read_shared_access_token,
                )
                if uploader is None:
                    raise UpstreamError("Managed media uploader is unavailable")
                input_ref = await uploader(image, image_mime or "application/octet-stream")

            mode = "image_to_video" if input_ref else "text_to_video"
            body: dict[str, Any] = {
                "mode": mode,
                "prompt": request.prompt,
                "duration": request.duration,
                "aspect_ratio": request.aspect_ratio,
                "resolution": request.resolution,
                "generate_audio": request.generate_audio,
                "grounding": request.grounding,
            }
            if input_ref:
                body["input_image"] = input_ref
            payload = await self._gateway_json(
                "POST",
                "/generations",
                timeout_seconds=90.0,
                operation="during submission",
                body=body,
            )
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug("FLUX 3 submission failed: %s", type(exc).__name__)
            raise UpstreamError("FLUX 3 submission failed") from None
        job_id = payload.get("id") or payload.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise UpstreamError("FLUX 3 gateway returned no job id")
        return job_id

    async def poll(self, upstream_id: str) -> dict[str, Any]:
        try:
            payload = await self._gateway_json(
                "GET",
                f"/generations/{upstream_id}",
                timeout_seconds=330.0,
                operation="while polling",
            )
        except UpstreamError:
            raise
        except Exception as exc:
            logger.debug("FLUX 3 polling failed: %s", type(exc).__name__)
            raise UpstreamError("FLUX 3 polling failed") from None
        status = str(payload.get("status", "Unknown"))
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        video_url = result.get("sample") or result.get("video_url") or payload.get("sample")
        safe_error = f"FLUX 3 generation {status}" if payload.get("error") else None
        return {"status": status, "video_url": video_url, "error": safe_error}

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
