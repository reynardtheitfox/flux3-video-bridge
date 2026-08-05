from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path

from image_tool_api.adapter import (
    MATERIALIZED_IMAGE_MAX_BYTES,
    _bind_profile_context,
    _dispatch_image_tool,
    _materialize_provider_url,
    _shutdown_image_tool_server,
    register,
    validate_config,
)


class FakePluginContext:
    def __init__(self) -> None:
        self.registration = None

    def register_platform(self, **kwargs) -> None:
        self.registration = kwargs


class Config:
    def __init__(self, extra: dict[str, object]) -> None:
        self.extra = extra


def test_register_exposes_only_image_tool_api_platform() -> None:
    context = FakePluginContext()

    register(context)

    registration = context.registration
    assert registration is not None
    assert registration["name"] == "image_tool_api"
    assert registration["label"] == "Image Tool API"
    assert registration["required_env"] == ["HERMES_IMAGE_TOOL_API_KEY"]
    assert callable(registration["adapter_factory"])
    assert callable(registration["check_fn"])
    assert callable(registration["validate_config"])
    assert callable(registration["is_connected"])
    assert registration["binds_port"] is True


def test_remote_bind_requires_tls_certificate_and_key(
    tmp_path: Path,
    monkeypatch,
) -> None:
    for name in (
        "HERMES_IMAGE_TOOL_API_KEY",
        "HERMES_IMAGE_TOOL_HOST",
        "HERMES_IMAGE_TOOL_PORT",
        "HERMES_IMAGE_TOOL_TLS_CERT",
        "HERMES_IMAGE_TOOL_TLS_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    base = {
        "api_key": "test_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef",
        "host": "192.168.8.218",
        "port": 8646,
    }
    assert validate_config(Config(base)) is False

    certificate = tmp_path / "server.crt"
    private_key = tmp_path / "server.key"
    certificate.write_text("test certificate")
    private_key.write_text("test key")
    tls_config = {**base, "tls_cert": str(certificate), "tls_key": str(private_key)}
    assert validate_config(Config(tls_config)) is False
    assert validate_config(Config({**tls_config, "allowed_cidrs": ["192.168.8.82/32"]})) is True


def test_loopback_bind_does_not_require_tls(monkeypatch) -> None:
    monkeypatch.delenv("HERMES_IMAGE_TOOL_API_KEY", raising=False)
    assert (
        validate_config(
            Config(
                {
                    "api_key": "test_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef",
                    "host": "127.0.0.1",
                    "port": 8646,
                }
            )
        )
        is True
    )


def test_loopback_bind_rejects_low_diversity_key(monkeypatch) -> None:
    monkeypatch.delenv("HERMES_IMAGE_TOOL_API_KEY", raising=False)
    assert (
        validate_config(Config({"api_key": "x" * 64, "host": "127.0.0.1", "port": 8646})) is False
    )


def test_bound_invoker_preserves_captured_profile_context() -> None:
    profile = ContextVar("profile", default="unscoped")
    profile.set("sai")
    bound = _bind_profile_context(lambda _args: profile.get())
    profile.set("other")

    with ThreadPoolExecutor(max_workers=1) as executor:
        assert executor.submit(bound, {}).result(timeout=1) == "sai"


def test_dispatch_materializes_provider_url_through_host_cache() -> None:
    calls: list[tuple[str, dict[str, str], dict[str, str]]] = []
    materialized: list[str] = []

    def dispatch(name: str, args: dict[str, str], **kwargs) -> str:
        calls.append((name, args, kwargs))
        return '{"success":true,"image":"https://cdn.example/result.png"}'

    def materialize(url: str) -> str:
        materialized.append(url)
        return "/profile/cache/images/materialized.img"

    result = _dispatch_image_tool(
        {"prompt": "fox", "aspect_ratio": "square"},
        dispatch=dispatch,
        materialize=materialize,
    )

    assert result == {
        "success": True,
        "image": "/profile/cache/images/materialized.img",
    }
    assert calls == [
        (
            "image_generate",
            {"prompt": "fox", "aspect_ratio": "square"},
            {"task_id": "image-tool-api"},
        )
    ]
    assert materialized == ["https://cdn.example/result.png"]


def test_provider_url_materialization_uses_hard_plugin_cap() -> None:
    calls: list[tuple[str, str, int, int]] = []

    async def cache(url: str, ext: str, retries: int, *, max_bytes: int) -> str:
        calls.append((url, ext, retries, max_bytes))
        return "/profile/cache/images/materialized.img"

    result = _materialize_provider_url(
        "https://cdn.example/result.png",
        cache_image_from_url=cache,
    )

    assert result == "/profile/cache/images/materialized.img"
    assert calls == [("https://cdn.example/result.png", ".img", 0, MATERIALIZED_IMAGE_MAX_BYTES)]
    assert MATERIALIZED_IMAGE_MAX_BYTES == 20 * 1024 * 1024


def test_shutdown_helper_stops_ingress_drains_provider_and_always_closes() -> None:
    calls: list[object] = []

    class Service:
        active = 1

        def begin_shutdown(self) -> None:
            calls.append("begin")

        def wait_for_idle(self, timeout: float) -> bool:
            calls.append(("drain", timeout))
            return False

    class Server:
        image_tool_service = Service()

        def shutdown(self) -> None:
            calls.append("shutdown")

        def server_close(self) -> None:
            calls.append("close")

    class Thread:
        def join(self, timeout: float) -> None:
            calls.append(("join", timeout))

        def is_alive(self) -> bool:
            return False

    drained = asyncio.run(
        _shutdown_image_tool_server(Server(), Thread(), drain_timeout_seconds=0.25)
    )

    assert drained is False
    assert calls == [
        "begin",
        "shutdown",
        ("join", 5),
        ("drain", 0.25),
        "close",
    ]
