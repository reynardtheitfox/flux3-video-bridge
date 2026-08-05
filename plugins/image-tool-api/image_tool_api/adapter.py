from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .service import (
    DEFAULT_MAX_OUTPUT_BYTES,
    ImageToolHTTPServer,
    create_image_tool_server,
    valid_api_key,
)

PLATFORM_NAME = "image_tool_api"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8646
DEFAULT_GENERATION_TIMEOUT_SECONDS = 600.0
DEFAULT_SHUTDOWN_DRAIN_SECONDS = 30.0
MATERIALIZED_IMAGE_MAX_BYTES = DEFAULT_MAX_OUTPUT_BYTES
logger = logging.getLogger(__name__)


def _extra(config: Any) -> dict[str, Any]:
    value = getattr(config, "extra", None)
    return value if isinstance(value, dict) else {}


def _scoped_env(name: str) -> str:
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return os.getenv(name, "")
    return get_secret(name, "") or ""


def _api_key(config: Any = None) -> str:
    return (_scoped_env("HERMES_IMAGE_TOOL_API_KEY") or _extra(config).get("api_key") or "").strip()


def _host(config: Any = None) -> str:
    return (
        _extra(config).get("host") or _scoped_env("HERMES_IMAGE_TOOL_HOST") or DEFAULT_HOST
    ).strip()


def _port(config: Any = None) -> int:
    raw = _extra(config).get("port") or _scoped_env("HERMES_IMAGE_TOOL_PORT") or DEFAULT_PORT
    return int(raw)


def _tls_cert(config: Any = None) -> str:
    return (
        _extra(config).get("tls_cert") or _scoped_env("HERMES_IMAGE_TOOL_TLS_CERT") or ""
    ).strip()


def _tls_key(config: Any = None) -> str:
    return (_extra(config).get("tls_key") or _scoped_env("HERMES_IMAGE_TOOL_TLS_KEY") or "").strip()


def _allowed_cidrs(config: Any = None) -> tuple[str, ...]:
    value = _extra(config).get("allowed_cidrs")
    if value is None:
        raw = _scoped_env("HERMES_IMAGE_TOOL_ALLOWED_CIDRS")
        value = [part.strip() for part in raw.split(",") if part.strip()] if raw else []
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",") if part.strip()]
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError("allowed_cidrs must be a list of CIDR strings")
    return tuple(item.strip() for item in value if item.strip())


def _generation_timeout(config: Any = None) -> float:
    raw = (
        _extra(config).get("generation_timeout_seconds")
        or _scoped_env("HERMES_IMAGE_TOOL_GENERATION_TIMEOUT_SECONDS")
        or DEFAULT_GENERATION_TIMEOUT_SECONDS
    )
    return float(raw)


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_requirements() -> bool:
    try:
        return validate_config(None)
    except (TypeError, ValueError):
        return False


def validate_config(config: Any) -> bool:
    try:
        host = _host(config)
        if not (
            valid_api_key(_api_key(config))
            and host
            and 1 <= _port(config) <= 65_535
            and _generation_timeout(config) > 0
        ):
            return False
        if _is_loopback_host(host):
            return True
        certificate = Path(_tls_cert(config))
        private_key = Path(_tls_key(config))
        cidrs = _allowed_cidrs(config)
        if not (certificate.is_file() and private_key.is_file() and cidrs):
            return False
        networks = tuple(ipaddress.ip_network(value) for value in cidrs)
        return not any(network.prefixlen == 0 for network in networks)
    except (TypeError, ValueError):
        return False


def is_connected(config: Any) -> bool:
    return validate_config(config)


def _bind_profile_context(invoke: Callable[[dict[str, str]], Any]):
    profile_context = contextvars.copy_context()

    def bound(args: dict[str, str]):
        return profile_context.copy().run(invoke, args)

    return bound


def _materialize_provider_url(
    url: str,
    *,
    cache_image_from_url: Callable[..., Any],
) -> str:
    return asyncio.run(
        cache_image_from_url(
            url,
            ext=".img",
            retries=0,
            max_bytes=MATERIALIZED_IMAGE_MAX_BYTES,
        )
    )


async def _shutdown_image_tool_server(
    server: Any,
    thread: Any,
    *,
    drain_timeout_seconds: float = DEFAULT_SHUTDOWN_DRAIN_SECONDS,
) -> bool:
    service = server.image_tool_service
    service.begin_shutdown()
    try:
        await asyncio.to_thread(server.shutdown)
        if thread is not None:
            await asyncio.to_thread(thread.join, 5)
            if thread.is_alive():
                raise RuntimeError("Image Tool API server thread did not stop")
        drained = await asyncio.to_thread(service.wait_for_idle, drain_timeout_seconds)
        if not drained:
            logger.warning(
                "Image Tool API shutdown drain expired with %d provider job(s) active",
                service.active,
            )
        return drained
    finally:
        await asyncio.to_thread(server.server_close)


def _dispatch_image_tool(
    args: dict[str, str],
    *,
    dispatch: Callable[..., str | dict[str, Any]],
    materialize: Callable[[str], str],
) -> str | dict[str, Any]:
    raw = dispatch("image_generate", args, task_id="image-tool-api")
    try:
        result = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(result, dict) or not result.get("success"):
        return result
    image = result.get("image")
    if not isinstance(image, str):
        return result
    parsed = urlparse(image)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        result = dict(result)
        result["image"] = materialize(image)
    return result


def _adapter_factory(config: Any, *, dispatch: Callable[..., str | dict[str, Any]]):
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, SendResult, cache_image_from_url
    from hermes_constants import get_hermes_home

    def materialize(url: str) -> str:
        return _materialize_provider_url(url, cache_image_from_url=cache_image_from_url)

    invoke = _bind_profile_context(
        lambda args: _dispatch_image_tool(args, dispatch=dispatch, materialize=materialize)
    )

    class ImageToolApiAdapter(BasePlatformAdapter):
        supports_async_delivery = False

        def __init__(self, platform_config: Any) -> None:
            super().__init__(config=platform_config, platform=Platform(PLATFORM_NAME))
            self._server: ImageToolHTTPServer | None = None
            self._server_thread: threading.Thread | None = None

        async def connect(self, *, is_reconnect: bool = False) -> bool:
            del is_reconnect
            if self._server is not None:
                return True
            if not validate_config(self.config):
                return False
            server: ImageToolHTTPServer | None = None
            try:
                tls_cert_value = _tls_cert(self.config)
                tls_key_value = _tls_key(self.config)
                allowed_cidrs = _allowed_cidrs(self.config)
                if not allowed_cidrs:
                    allowed_cidrs = ("127.0.0.0/8", "::1/128")
                created_server = create_image_tool_server(
                    host=_host(self.config),
                    port=_port(self.config),
                    api_key=_api_key(self.config),
                    invoke=invoke,
                    hermes_home=get_hermes_home(),
                    generation_timeout_seconds=_generation_timeout(self.config),
                    allowed_cidrs=allowed_cidrs,
                    tls_cert=Path(tls_cert_value) if tls_cert_value else None,
                    tls_key=Path(tls_key_value) if tls_key_value else None,
                )
                server = created_server
                thread = threading.Thread(
                    target=created_server.serve_forever,
                    kwargs={"poll_interval": 0.2},
                    name="hermes-image-tool-api",
                    daemon=False,
                )
                thread.start()
            except Exception:
                if server is not None:
                    server.server_close()
                return False
            self._server = server
            self._server_thread = thread
            self._mark_connected()
            return True

        async def disconnect(self) -> None:
            self._mark_disconnected()
            server = self._server
            thread = self._server_thread
            self._server = None
            self._server_thread = None
            if server is None:
                return
            await _shutdown_image_tool_server(server, thread)

        async def send(
            self,
            chat_id: str,
            content: str,
            reply_to: str | None = None,
            metadata: dict[str, Any] | None = None,
        ):
            del chat_id, content, reply_to, metadata
            return SendResult(success=False, error="Image Tool API is not a messaging platform")

        async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
            return {"name": str(chat_id), "type": "service"}

    return ImageToolApiAdapter(config)


def register(ctx: Any) -> None:
    ctx.register_platform(
        name=PLATFORM_NAME,
        label="Image Tool API",
        adapter_factory=lambda config: _adapter_factory(config, dispatch=ctx.dispatch_tool),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        binds_port=True,
        required_env=["HERMES_IMAGE_TOOL_API_KEY"],
        install_hint="Uses the Hermes runtime and Python standard library",
        max_message_length=1,
        emoji="🖼️",
        pii_safe=True,
        allow_update_command=False,
    )
