from __future__ import annotations

import ipaddress
import ssl
from pathlib import Path
from typing import Any

import anyio
import httpx

from .image_workflow import ImageRequest
from .upstream import UpstreamError

_ALLOWED_CONTENT_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class HermesImageClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: float = 600.0,
        ca_cert: Path | None = None,
        transport: Any | None = None,
    ) -> None:
        url = httpx.URL(base_url.strip())
        if url.scheme not in {"http", "https"} or not url.host:
            raise ValueError("Hermes image tool URL must be an absolute HTTP(S) URL")
        if url.userinfo or url.query or url.fragment:
            raise ValueError("Hermes image tool URL must not contain credentials, query, or fragment")
        if url.path not in {"", "/"}:
            raise ValueError("Hermes image tool URL must not contain a path")
        if url.scheme == "http" and not _is_loopback_host(url.host):
            raise ValueError("Hermes image tool URL must use HTTPS outside loopback")
        if not api_key:
            raise ValueError("Hermes image tool API key is required")
        if timeout_seconds <= 0:
            raise ValueError("Hermes image tool timeout must be positive")
        if ca_cert is not None:
            if url.scheme != "https":
                raise ValueError("Hermes image tool CA certificate requires HTTPS")
            ca_path = Path(ca_cert)
            if not ca_path.is_file():
                raise ValueError("Hermes image tool CA certificate was not found")
            verify: bool | ssl.SSLContext = ssl.create_default_context(cafile=str(ca_path))
        else:
            verify = True
        self._url = f"{str(url).rstrip('/')}/v1/image-generate"
        self._api_key = api_key
        self._timeout = httpx.Timeout(timeout_seconds)
        self._transport = transport
        self._verify = verify

    async def generate_to(
        self,
        request: ImageRequest,
        destination: Path,
        max_bytes: int,
        *,
        idempotency_key: str,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "X-Idempotency-Key": idempotency_key,
        }
        payload = {"prompt": request.prompt, "aspect_ratio": request.aspect_ratio}
        async_destination = anyio.Path(destination)
        await async_destination.unlink(missing_ok=True)

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
                verify=self._verify,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream("POST", self._url, headers=headers, json=payload) as response:
                    if response.status_code != 200:
                        raise UpstreamError(
                            f"Hermes image tool failed (HTTP {response.status_code})",
                            code=f"HERMES_IMAGE_TOOL_HTTP_{response.status_code}",
                        )
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if content_type not in _ALLOWED_CONTENT_TYPES:
                        raise UpstreamError(
                            "Hermes image tool returned an unsupported content type",
                            code="HERMES_IMAGE_TOOL_CONTENT_TYPE",
                        )
                    declared_length = response.headers.get("content-length")
                    if declared_length and int(declared_length) > max_bytes:
                        raise UpstreamError(
                            "Hermes image result exceeded the configured size limit",
                            code="HERMES_IMAGE_TOOL_RESULT_TOO_LARGE",
                        )

                    total = 0
                    async with await anyio.open_file(destination, "wb") as output:
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise UpstreamError(
                                    "Hermes image result exceeded the configured size limit",
                                    code="HERMES_IMAGE_TOOL_RESULT_TOO_LARGE",
                                )
                            await output.write(chunk)
                    if total == 0:
                        raise UpstreamError(
                            "Hermes image tool returned an empty result",
                            code="HERMES_IMAGE_TOOL_EMPTY_RESULT",
                        )
        except UpstreamError:
            await async_destination.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            await async_destination.unlink(missing_ok=True)
            raise UpstreamError(
                "Hermes image tool request failed",
                code=f"HERMES_IMAGE_TOOL_{type(exc).__name__.upper()}",
            ) from exc
