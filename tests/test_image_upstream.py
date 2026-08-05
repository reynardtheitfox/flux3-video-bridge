from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.image_upstream import HermesImageClient
from app.image_workflow import ImageRequest
from app.upstream import UpstreamError

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.mark.asyncio
async def test_hermes_image_client_sends_narrow_authenticated_request(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url == "https://192.168.8.218:8646/v1/image-generate"
        assert request.headers["Authorization"] == "Bearer image-tool-key"
        assert json.loads(request.content) == {
            "prompt": "A white arctic fox beneath the stars",
            "aspect_ratio": "portrait",
        }
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG)

    client = HermesImageClient(
        "https://192.168.8.218:8646",
        "image-tool-key",
        transport=httpx.MockTransport(handler),
    )
    destination = tmp_path / "result.tmp"

    await client.generate_to(
        ImageRequest("A white arctic fox beneath the stars", "portrait"),
        destination,
        1024,
        idempotency_key="job-123",
    )

    assert len(seen) == 1
    assert destination.read_bytes() == PNG


@pytest.mark.asyncio
async def test_hermes_image_client_rejects_oversized_response(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG)

    client = HermesImageClient(
        "https://192.168.8.218:8646",
        "image-tool-key",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(UpstreamError, match="configured size limit"):
        await client.generate_to(
            ImageRequest("bounded", "square"),
            tmp_path / "oversized.tmp",
            len(PNG) - 1,
            idempotency_key="job-size",
        )

    assert not (tmp_path / "oversized.tmp").exists()


def test_hermes_image_client_rejects_plaintext_remote_endpoint() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        HermesImageClient("http://192.168.8.218:8646", "image-tool-key")


def test_hermes_image_client_allows_loopback_http_for_development() -> None:
    HermesImageClient("http://127.0.0.1:8646", "image-tool-key")
