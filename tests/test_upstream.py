from __future__ import annotations

import sys
import types

import httpx
import pytest

from app.upstream import (
    NousFlux3Client,
    UpstreamError,
    bootstrap_profile_from_shared_store,
    read_shared_access_token,
)
from app.workflow import Flux3Request


def test_shared_auth_allowlist_is_enforced(monkeypatch, tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "unexpected.txt").write_text("nope")
    monkeypatch.setenv("HERMES_SHARED_AUTH_DIR", str(shared))

    with pytest.raises(RuntimeError, match="unexpected files"):
        bootstrap_profile_from_shared_store()


def test_reads_current_shared_access_token_without_copying_refresh_token(monkeypatch, tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "nous_auth.lock").write_text("")
    (shared / "nous_auth.json").write_text(
        '{"access_token":"current-access","refresh_token":"must-stay-shared"}'
    )
    monkeypatch.setenv("HERMES_SHARED_AUTH_DIR", str(shared))

    assert read_shared_access_token() == "current-access"


@pytest.mark.asyncio
async def test_uses_hermes_bfl_gateway_contract(monkeypatch, tmp_path) -> None:
    captured: dict[str, object] = {}

    async def uploader(data: bytes, mime: str) -> str:
        assert data == b"frame"
        assert mime == "image/png"
        return "nous-upload:opaque"

    managed = types.ModuleType("tools.managed_tool_gateway")
    managed.managed_vendor_endpoints = lambda vendor: {
        "base_url": "https://tool-gateway.nousresearch.com/api/bfl",
        "upload_path": "/api/uploads/bfl",
    }
    managed.managed_gateway_auth_headers = lambda url, token_reader=None: {
        "Authorization": "Bearer refreshed"
    }
    managed.build_managed_media_uploader = lambda base, path, token_reader=None: uploader
    tools = types.ModuleType("tools")
    tools.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.managed_tool_gateway", managed)
    monkeypatch.setattr("app.upstream.bootstrap_profile_from_shared_store", lambda: None)

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, method: str, url: str, *, headers: dict, json: dict):
            captured.update(method=method, url=url, headers=headers, json=json)
            return StreamResponse(200, [b'{"id":"job-abc","status":"Pending"}'])

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    client = NousFlux3Client()
    request = Flux3Request(
        prompt="Animate the opening frame",
        duration=5,
        aspect_ratio="16:9",
        resolution="720p",
        generate_audio=True,
        grounding=False,
        image_name="frame.png",
    )

    job_id = await client.submit(request, b"frame", "image/png")

    assert job_id == "job-abc"
    assert captured["url"] == "https://tool-gateway.nousresearch.com/api/bfl/generations"
    assert captured["json"] == {
        "mode": "image_to_video",
        "prompt": "Animate the opening frame",
        "duration": 5,
        "aspect_ratio": "16:9",
        "resolution": "720p",
        "generate_audio": True,
        "grounding": False,
        "input_image": "nous-upload:opaque",
    }
    assert captured["headers"]["Authorization"] == "Bearer refreshed"


@pytest.mark.asyncio
async def test_gateway_json_is_bounded_and_errors_are_sanitized(monkeypatch) -> None:
    client = object.__new__(NousFlux3Client)
    client.base_url = "https://tool-gateway.nousresearch.com/api/bfl"
    monkeypatch.setattr(client, "_headers", lambda: {"Authorization": "Bearer safe"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: StreamClient(StreamResponse(200, [b"x" * 1_048_577])),
    )
    with pytest.raises(UpstreamError, match="size limit"):
        await client._gateway_json("GET", "/generations/job", timeout_seconds=10, operation="while polling")

    signed = b"https://cdn.example/video.mp4?token=do-not-leak"
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: StreamClient(StreamResponse(500, [signed])),
    )
    with pytest.raises(UpstreamError) as caught:
        await client._gateway_json("GET", "/generations/job", timeout_seconds=10, operation="while polling")
    assert "do-not-leak" not in str(caught.value)


class StreamResponse:
    def __init__(self, status_code: int, chunks: list[bytes], redirect_url: str | None = None) -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self._chunks = chunks
        self.redirect_url = redirect_url
        self.response_hooks = []

    async def __aenter__(self):
        for hook in self.response_hooks:
            await hook(self)
        return self

    async def __aexit__(self, *args):
        return None

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class StreamClient:
    def __init__(self, response: StreamResponse, event_hooks=None) -> None:
        self.response = response
        self.response.response_hooks = (event_hooks or {}).get("response", [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def stream(self, method: str, url: str, **kwargs) -> StreamResponse:
        del kwargs
        assert method in {"GET", "POST"}
        assert url.startswith("https://")
        return self.response


def install_safe_client(monkeypatch, response: StreamResponse, *, safe: bool = True) -> None:
    safety = types.ModuleType("tools.url_safety")

    async def async_is_safe_url(url: str) -> bool:
        del url
        return safe

    safety.async_is_safe_url = async_is_safe_url
    safety.redirect_target_from_response = lambda item: item.redirect_url
    safety.create_ssrf_safe_async_client = lambda **kwargs: StreamClient(response, kwargs.get("event_hooks"))
    tools = types.ModuleType("tools")
    tools.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.url_safety", safety)


@pytest.mark.asyncio
async def test_download_error_does_not_leak_signed_url(monkeypatch, tmp_path) -> None:
    install_safe_client(monkeypatch, StreamResponse(403, []))
    client = object.__new__(NousFlux3Client)
    signed_url = "https://cdn.example/video.mp4?secret=signed-value"

    with pytest.raises(UpstreamError, match="HTTP 403") as caught:
        await client.download_to(signed_url, tmp_path / "signed.tmp", 1024)

    assert signed_url not in str(caught.value)
    assert "signed-value" not in str(caught.value)


@pytest.mark.asyncio
async def test_download_stops_when_stream_exceeds_limit(monkeypatch, tmp_path) -> None:
    install_safe_client(monkeypatch, StreamResponse(200, [b"a" * 8, b"b" * 8]))
    client = object.__new__(NousFlux3Client)
    destination = tmp_path / "oversized.tmp"

    with pytest.raises(UpstreamError, match="size limit"):
        await client.download_to("https://cdn.example/video.mp4", destination, 10)
    assert not destination.exists()


@pytest.mark.asyncio
async def test_download_blocks_unsafe_redirect(monkeypatch, tmp_path) -> None:
    install_safe_client(
        monkeypatch,
        StreamResponse(302, [], redirect_url="http://169.254.169.254/latest/meta-data"),
        safe=False,
    )
    client = object.__new__(NousFlux3Client)
    destination = tmp_path / "redirect.tmp"

    with pytest.raises(UpstreamError, match="redirect was blocked"):
        await client.download_to("https://cdn.example/video.mp4", destination, 1024)
    assert not destination.exists()
