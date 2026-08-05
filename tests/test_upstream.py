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


@pytest.mark.parametrize(
    ("model", "has_image", "expected_endpoint", "expected_payload"),
    [
        (
            "ltx-2.3",
            False,
            "fal-ai/ltx-2.3-22b/text-to-video",
            {"prompt": "A red fox", "generate_audio": True},
        ),
        (
            "pixverse-v6",
            False,
            "fal-ai/pixverse/v6/text-to-video",
            {
                "prompt": "A red fox",
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "duration": "5",
                "generate_audio": True,
            },
        ),
        (
            "veo3.1",
            False,
            "fal-ai/veo3.1",
            {
                "prompt": "A red fox",
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "duration": "4s",
                "generate_audio": True,
            },
        ),
        (
            "seedance-2.0",
            False,
            "bytedance/seedance-2.0/text-to-video",
            {
                "prompt": "A red fox",
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "duration": "5",
                "generate_audio": True,
            },
        ),
        (
            "kling-v3-4k",
            True,
            "fal-ai/kling-video/v3/4k/image-to-video",
            {
                "prompt": "A red fox",
                "start_image_url": "data:image/png;base64,ZnJhbWU=",
                "aspect_ratio": "16:9",
                "duration": "5",
                "generate_audio": True,
            },
        ),
        (
            "happy-horse",
            True,
            "alibaba/happy-horse/image-to-video",
            {"prompt": "A red fox", "image_url": "data:image/png;base64,ZnJhbWU="},
        ),
    ],
)
def test_builds_model_specific_managed_fal_request(
    model: str,
    has_image: bool,
    expected_endpoint: str,
    expected_payload: dict[str, object],
) -> None:
    request = Flux3Request(
        prompt="A red fox",
        duration=5,
        aspect_ratio="16:9",
        resolution="720p",
        generate_audio=True,
        grounding=False,
        image_name="opening.png" if has_image else None,
        model=model,
    )

    endpoint, payload = NousFalVideoClient._build_request(
        request,
        b"frame" if has_image else None,
        "image/png" if has_image else None,
    )

    assert endpoint == expected_endpoint
    assert payload == expected_payload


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


def test_managed_submission_uses_fal_queue_and_canonical_uuid_header(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeHandle:
        def get(self) -> dict[str, object]:
            return {"video": {"url": "https://cdn.example/video.mp4"}}

    class FakeManagedClient:
        def __init__(self, fal_client, *, key: str, queue_run_origin: str) -> None:
            captured.update(fal_client=fal_client, key=key, queue_run_origin=queue_run_origin)

        def submit(self, endpoint: str, *, arguments, headers):
            captured.update(endpoint=endpoint, arguments=arguments, headers=headers)
            return FakeHandle()

    fal_common = types.ModuleType("tools.fal_common")
    fal_common._ManagedFalSyncClient = FakeManagedClient
    fal_common.import_fal_client = lambda: "fal-client"
    fal_common._extract_http_status = lambda exc: getattr(exc, "status_code", None)
    gateway = types.ModuleType("tools.managed_tool_gateway")

    def build_vendor_gateway_url(vendor: str) -> str:
        captured["vendor"] = vendor
        return "https://gateway.example"

    gateway.build_vendor_gateway_url = build_vendor_gateway_url
    tools = types.ModuleType("tools")
    tools.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.fal_common", fal_common)
    monkeypatch.setitem(sys.modules, "tools.managed_tool_gateway", gateway)
    monkeypatch.setattr("app.upstream.read_shared_access_token", lambda: "access-token")

    result = NousFalVideoClient._run_managed_generation(
        endpoint="fal-ai/pixverse/v6/text-to-video",
        payload={"prompt": "A red fox"},
        idempotency_key="665edc17b97542caadbca244a13a7135",
    )

    assert result == "https://cdn.example/video.mp4"
    assert captured["vendor"] == "fal-queue"
    assert captured["headers"] == {"x-idempotency-key": "665edc17-b975-42ca-adbc-a244a13a7135"}


def test_managed_submission_error_keeps_safe_stage_and_status(monkeypatch) -> None:
    upstream_body = "signed-provider-body-must-not-leak"

    class SubmitFailure(RuntimeError):
        status_code = 400

    class FakeManagedClient:
        def __init__(self, fal_client, *, key: str, queue_run_origin: str) -> None:
            del fal_client, key, queue_run_origin

        def submit(self, endpoint: str, *, arguments, headers):
            del endpoint, arguments, headers
            raise SubmitFailure(upstream_body)

    fal_common = types.ModuleType("tools.fal_common")
    fal_common._ManagedFalSyncClient = FakeManagedClient
    fal_common.import_fal_client = lambda: "fal-client"
    fal_common._extract_http_status = lambda exc: getattr(exc, "status_code", None)
    gateway = types.ModuleType("tools.managed_tool_gateway")
    gateway.build_vendor_gateway_url = lambda vendor: "https://gateway.example"
    tools = types.ModuleType("tools")
    tools.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.fal_common", fal_common)
    monkeypatch.setitem(sys.modules, "tools.managed_tool_gateway", gateway)
    monkeypatch.setattr("app.upstream.read_shared_access_token", lambda: "access-token")

    with pytest.raises(UpstreamError, match="submission failed.*HTTP 400") as caught:
        NousFalVideoClient._run_managed_generation(
            endpoint="fal-ai/pixverse/v6/text-to-video",
            payload={"prompt": "A red fox"},
            idempotency_key="665edc17b97542caadbca244a13a7135",
        )

    assert caught.value.code == "MANAGED_FAL_SUBMIT_HTTP_400"
    assert upstream_body not in str(caught.value)


def test_managed_result_error_keeps_safe_stage_and_status(monkeypatch) -> None:
    upstream_body = "provider-result-body-must-not-leak"

    class ResultFailure(RuntimeError):
        status_code = 502

    class FakeHandle:
        def get(self):
            raise ResultFailure(upstream_body)

    class FakeManagedClient:
        def __init__(self, fal_client, *, key: str, queue_run_origin: str) -> None:
            del fal_client, key, queue_run_origin

        def submit(self, endpoint: str, *, arguments, headers):
            del endpoint, arguments, headers
            return FakeHandle()

    fal_common = types.ModuleType("tools.fal_common")
    fal_common._ManagedFalSyncClient = FakeManagedClient
    fal_common.import_fal_client = lambda: "fal-client"
    fal_common._extract_http_status = lambda exc: getattr(exc, "status_code", None)
    gateway = types.ModuleType("tools.managed_tool_gateway")
    gateway.build_vendor_gateway_url = lambda vendor: "https://gateway.example"
    tools = types.ModuleType("tools")
    tools.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.fal_common", fal_common)
    monkeypatch.setitem(sys.modules, "tools.managed_tool_gateway", gateway)
    monkeypatch.setattr("app.upstream.read_shared_access_token", lambda: "access-token")

    with pytest.raises(UpstreamError, match="result failed.*HTTP 502") as caught:
        NousFalVideoClient._run_managed_generation(
            endpoint="fal-ai/pixverse/v6/text-to-video",
            payload={"prompt": "A red fox"},
            idempotency_key="665edc17b97542caadbca244a13a7135",
        )

    assert caught.value.code == "MANAGED_FAL_RESULT_HTTP_502"
    assert upstream_body not in str(caught.value)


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
            "generate_audio": True,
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
        "generate_audio": False,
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
    safety.create_ssrf_safe_async_client = lambda **kwargs: StreamClient(response, kwargs.get("event_hooks"))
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
