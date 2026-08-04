from __future__ import annotations

import sys
import types
from pathlib import Path

import anyio
import pytest

from app.upstream import (
    NousFalVideoClient,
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


def test_shared_auth_allows_legacy_nested_store_directory(monkeypatch, tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "nous-oauth").mkdir()
    (shared / "nous_auth.lock").write_text("")
    (shared / "nous_auth.json").write_text(
        '{"access_token":"current-access","refresh_token":"must-stay-shared",'
        '"expires_at":"2099-01-01T00:00:00+00:00"}'
    )
    monkeypatch.setenv("HERMES_SHARED_AUTH_DIR", str(shared))

    assert read_shared_access_token() == "current-access"


def test_reads_current_shared_access_token_without_copying_refresh_token(monkeypatch, tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "nous_auth.lock").write_text("")
    (shared / "nous_auth.json").write_text(
        '{"access_token":"current-access","refresh_token":"must-stay-shared",'
        '"expires_at":"2099-01-01T00:00:00+00:00"}'
    )
    monkeypatch.setenv("HERMES_SHARED_AUTH_DIR", str(shared))

    assert read_shared_access_token() == "current-access"


def test_rejects_expired_shared_access_token(monkeypatch, tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "nous_auth.lock").write_text("")
    (shared / "nous_auth.json").write_text(
        '{"access_token":"expired-access","refresh_token":"must-stay-shared",'
        '"expires_at":"2000-01-01T00:00:00+00:00"}'
    )
    monkeypatch.setenv("HERMES_SHARED_AUTH_DIR", str(shared))

    with pytest.raises(RuntimeError, match="expired"):
        read_shared_access_token()


@pytest.mark.asyncio
async def test_uses_hermes_managed_fal_text_to_video_contract(monkeypatch, tmp_path) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr("app.upstream.bootstrap_profile_from_shared_store", lambda: None)
    client = NousFalVideoClient()
    monkeypatch.setattr(
        client,
        "_run_managed_generation",
        lambda **kwargs: captured.update(kwargs) or "https://cdn.example/video.mp4",
    )
    monkeypatch.setattr(client, "download_to", _fake_download)
    request = Flux3Request(
        prompt="A red fox turns toward the camera",
        duration=5,
        aspect_ratio="16:9",
        resolution="720p",
        generate_audio=True,
        grounding=False,
        image_name=None,
    )

    destination = tmp_path / "result.mp4"
    await client.generate_to(
        request,
        None,
        None,
        destination,
        1024,
        idempotency_key="bridge-job-123",
    )

    assert captured == {
        "endpoint": "fal-ai/pixverse/v6/text-to-video",
        "payload": {
            "prompt": "A red fox turns toward the camera",
            "aspect_ratio": "16:9",
            "resolution": "720p",
            "duration": "5",
            "generate_audio_switch": True,
        },
        "idempotency_key": "bridge-job-123",
    }
    assert destination.read_bytes() == b"downloaded"


@pytest.mark.asyncio
async def test_image_to_video_uses_in_memory_data_uri(monkeypatch, tmp_path) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr("app.upstream.bootstrap_profile_from_shared_store", lambda: None)
    client = NousFalVideoClient()
    monkeypatch.setattr(
        client,
        "_run_managed_generation",
        lambda **kwargs: captured.update(kwargs) or "https://cdn.example/video.mp4",
    )
    monkeypatch.setattr(client, "download_to", _fake_download)
    request = Flux3Request(
        prompt="Keep the arctic fox's markings and clothing consistent",
        duration=5,
        aspect_ratio="9:16",
        resolution="720p",
        generate_audio=False,
        grounding=False,
        image_name="opening.png",
    )

    await client.generate_to(
        request,
        b"frame",
        "image/png",
        tmp_path / "result.mp4",
        1024,
        idempotency_key="bridge-job-image",
    )

    assert captured["endpoint"] == "fal-ai/pixverse/v6/image-to-video"
    assert captured["payload"] == {
        "prompt": "Keep the arctic fox's markings and clothing consistent",
        "image_url": "data:image/png;base64,ZnJhbWU=",
        "resolution": "720p",
        "duration": "5",
        "generate_audio_switch": False,
    }
    assert captured["idempotency_key"] == "bridge-job-image"


async def _fake_download(url: str, destination: Path, max_bytes: int) -> None:
    assert url == "https://cdn.example/video.mp4"
    assert max_bytes == 1024
    await anyio.Path(destination).write_bytes(b"downloaded")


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
        assert method == "GET"
        assert url.startswith("https://")
        return self.response


def install_safe_client(monkeypatch, response: StreamResponse, *, safe: bool = True) -> None:
    safety = types.ModuleType("tools.url_safety")

    async def async_is_safe_url(url: str) -> bool:
        del url
        return safe

    safety.async_is_safe_url = async_is_safe_url
    safety.redirect_target_from_response = lambda item: item.redirect_url
    safety.create_ssrf_safe_async_client = lambda **kwargs: StreamClient(
        response, kwargs.get("event_hooks")
    )
    tools = types.ModuleType("tools")
    tools.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.url_safety", safety)


@pytest.mark.asyncio
async def test_download_error_does_not_leak_signed_url(monkeypatch, tmp_path) -> None:
    install_safe_client(monkeypatch, StreamResponse(403, []))
    client = object.__new__(NousFalVideoClient)
    signed_url = "https://cdn.example/video.mp4?secret=signed-value"

    with pytest.raises(UpstreamError, match="HTTP 403") as caught:
        await client.download_to(signed_url, tmp_path / "signed.tmp", 1024)

    assert signed_url not in str(caught.value)
    assert "signed-value" not in str(caught.value)


@pytest.mark.asyncio
async def test_download_stops_when_stream_exceeds_limit(monkeypatch, tmp_path) -> None:
    install_safe_client(monkeypatch, StreamResponse(200, [b"a" * 8, b"b" * 8]))
    client = object.__new__(NousFalVideoClient)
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
    client = object.__new__(NousFalVideoClient)
    destination = tmp_path / "redirect.tmp"

    with pytest.raises(UpstreamError, match="redirect was blocked"):
        await client.download_to("https://cdn.example/video.mp4", destination, 1024)
    assert not destination.exists()
