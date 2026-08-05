from __future__ import annotations

import asyncio
import base64
import struct
import zlib
from io import BytesIO
from pathlib import Path

import anyio
import httpx
import pytest
from PIL import Image

from app.config import Settings
from app.main import create_app
from app.store import JobStore
from app.upstream import UpstreamError

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def _valid_png(*, width: int = 1, height: int = 1, ancillary_bytes: int = 0) -> bytes:
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    text = _png_chunk(b"tEXt", b"note\x00" + b"x" * ancillary_bytes) if ancillary_bytes else b""
    idat = _png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
    return signature + ihdr + text + idat + _png_chunk(b"IEND", b"")


PNG = _valid_png()


def test_settings_reject_non_positive_lifecycle_controls(tmp_path) -> None:
    with pytest.raises(ValueError, match="poll_interval_seconds"):
        Settings(tmp_path, "p" * 24, "k" * 24, poll_interval_seconds=0)
    with pytest.raises(ValueError, match="max_queued_jobs"):
        Settings(tmp_path, "p" * 24, "k" * 24, max_queued_jobs=0)


def test_settings_require_paired_image_tool_configuration(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="configured together"):
        Settings(
            tmp_path,
            "p" * 24,
            "k" * 24,
            image_tool_url="http://192.168.8.218:8646",
        )


class FakeUpstream:
    def __init__(self) -> None:
        self.submitted: list[tuple[object, bytes | None, str | None]] = []

    async def generate_to(
        self,
        request: object,
        image: bytes | None,
        image_mime: str | None,
        destination: Path,
        max_bytes: int,
        *,
        idempotency_key: str,
    ) -> None:
        assert idempotency_key
        assert max_bytes >= len(MP4)
        self.submitted.append((request, image, image_mime))
        await anyio.Path(destination).write_bytes(MP4)


class FailingUpstream:
    async def generate_to(self, *args, **kwargs) -> None:
        del args, kwargs
        raise UpstreamError(
            "Nous-managed FAL submission failed (HTTP 400)",
            code="MANAGED_FAL_SUBMIT_HTTP_400",
        )


class FakeImageUpstream:
    def __init__(self, result: bytes = PNG) -> None:
        self.submitted: list[object] = []
        self.result = result

    async def generate_to(
        self,
        request: object,
        destination: Path,
        max_bytes: int,
        *,
        idempotency_key: str,
    ) -> str:
        assert idempotency_key
        assert max_bytes >= len(self.result)
        self.submitted.append(request)
        await anyio.Path(destination).write_bytes(self.result)
        return "image"


class FailingImageUpstream:
    async def generate_to(self, *args, **kwargs) -> None:
        del args, kwargs
        raise UpstreamError("Hermes image generation failed", code="HERMES_IMAGE_FAILED")


class ChunkedBody(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class TrackingBody(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.consumed = False

    async def __aiter__(self):
        self.consumed = True
        yield self.body


@pytest.fixture
async def client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="fox-secret",
        api_key="test-local-key",
        poll_interval_seconds=0.01,
        retention_hours=48,
        max_queued_jobs=3,
    )
    upstream = FakeUpstream()
    app = create_app(settings=settings, upstream=upstream)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            yield session, upstream, settings


@pytest.fixture
async def image_client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-api-prefix",
        api_key="image-api-key",
        poll_interval_seconds=0.001,
        retention_hours=48,
        max_queued_jobs=3,
    )
    image_upstream = FakeImageUpstream()
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=image_upstream,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            yield session, image_upstream, settings


@pytest.mark.asyncio
async def test_openai_model_catalog_is_bearer_authenticated_and_side_effect_free(image_client) -> None:
    session, image_upstream, _settings = image_client

    unauthenticated = await session.get("/v1/models")
    assert unauthenticated.status_code == 401
    assert unauthenticated.json() == {"detail": "Invalid bearer token"}

    response = await session.get(
        "/v1/models",
        headers={"Authorization": "Bearer image-api-key"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "object": "list",
        "data": [
            {
                "id": "gpt-image-2-medium",
                "object": "model",
                "created": 0,
                "owned_by": "hermes-image-tool",
            }
        ],
    }
    assert image_upstream.submitted == []


@pytest.mark.asyncio
async def test_openai_model_catalog_fails_closed_without_image_generation(client) -> None:
    session, upstream, _settings = client

    response = await session.get(
        "/v1/models",
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Hermes image generation is not configured"}
    assert upstream.submitted == []


@pytest.mark.asyncio
async def test_comfyui_image_to_video_lifecycle(client) -> None:
    session, upstream, _settings = client

    uploaded = await session.post(
        "/fox-secret/upload/image",
        files={"image": ("opening.png", PNG, "image/png")},
        data={"overwrite": "true"},
    )
    assert uploaded.status_code == 200
    uploaded_name = uploaded.json()["name"]

    queued = await session.post(
        "/fox-secret/prompt",
        json={
            "prompt": {
                "1": {
                    "class_type": "HermesFlux3Video",
                    "inputs": {
                        "prompt": "The fox slowly looks toward the camera; no music",
                        "duration_seconds": 5,
                        "aspect_ratio": "16:9",
                        "resolution": "720p",
                        "generate_audio": True,
                        "grounding": False,
                        "image": uploaded_name,
                    },
                }
            }
        },
    )
    assert queued.status_code == 200
    job_id = queued.json()["prompt_id"]

    history = None
    for _ in range(100):
        response = await session.get(f"/fox-secret/history/{job_id}")
        history = response.json()[job_id]
        if history["status"]["completed"]:
            break
        await asyncio.sleep(0.01)

    assert history is not None
    assert history["status"]["status_str"] == "success"
    output = history["outputs"]["flux3"]["gifs"][0]
    video = await session.get(
        "/fox-secret/view",
        params={"filename": output["filename"], "subfolder": "", "type": "output"},
    )
    assert video.status_code == 200
    assert video.headers["content-type"].startswith("video/mp4")
    assert video.content == MP4
    assert upstream.submitted[0][1] == PNG
    assert upstream.submitted[0][2] == "image/png"


@pytest.mark.asyncio
async def test_comfyui_image_generation_lifecycle_uses_hermes_tool(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-prefix",
        api_key="image-api-key",
        poll_interval_seconds=0.01,
        retention_hours=48,
        max_queued_jobs=3,
    )
    image_upstream = FakeImageUpstream()
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=image_upstream,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            queued = await session.post(
                "/image-prefix/prompt",
                json={
                    "prompt": {
                        "image": {
                            "class_type": "HermesImageGenerate",
                            "inputs": {
                                "prompt": "A red fox reading beside a fireplace",
                                "width": 1024,
                                "height": 1024,
                            },
                        }
                    }
                },
            )
            assert queued.status_code == 200
            job_id = queued.json()["prompt_id"]

            history = None
            for _ in range(100):
                history = (await session.get(f"/image-prefix/history/{job_id}")).json()[job_id]
                if history["status"]["completed"]:
                    break
                await asyncio.sleep(0.01)

            assert history is not None
            assert history["status"]["status_str"] == "success"
            output = history["outputs"]["hermes_image"]["images"][0]
            image = await session.get(
                "/image-prefix/view",
                params={"filename": output["filename"], "subfolder": "", "type": "output"},
            )

    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/png")
    assert image.content == PNG
    assert len(image_upstream.submitted) == 1
    request = image_upstream.submitted[0]
    assert request.prompt == "A red fox reading beside a fireplace"
    assert request.aspect_ratio == "square"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "expected_aspect"),
    [
        ("1536x1024", "landscape"),
        ("1024x1536", "portrait"),
        ("1024x1024", "square"),
    ],
)
async def test_openai_image_generations_accepts_marinara_payload(
    image_client, size: str, expected_aspect: str
) -> None:
    session, image_upstream, _settings = image_client

    response = await session.post(
        "/v1/images/generations",
        headers={"Authorization": "Bearer image-api-key"},
        json={
            "model": "gpt-image-2-medium",
            "prompt": "A white arctic fox beneath the stars",
            "n": 1,
            "size": size,
            "output_format": "png",
        },
    )

    assert response.status_code == 200
    assert set(response.json()) == {"created", "data"}
    assert base64.b64decode(response.json()["data"][0]["b64_json"], validate=True) == PNG
    assert len(image_upstream.submitted) == 1
    request = image_upstream.submitted[0]
    assert request.prompt == "A white arctic fox beneath the stars"
    assert request.aspect_ratio == expected_aspect


@pytest.mark.asyncio
async def test_openai_image_generations_requires_auth_before_reading_body(image_client) -> None:
    session, image_upstream, _settings = image_client
    body = TrackingBody(b'{"prompt":"must not be read"}')

    response = await session.post(
        "/v1/images/generations",
        content=body,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 401
    assert body.consumed is False
    assert image_upstream.submitted == []


@pytest.mark.asyncio
async def test_openai_image_generations_authenticates_before_declared_body_limit(image_client) -> None:
    session, image_upstream, _settings = image_client
    body = TrackingBody(b'{"prompt":"must not be read"}')

    response = await session.post(
        "/v1/images/generations",
        content=body,
        headers={
            "Content-Type": "application/json",
            "Content-Length": "1000000",
        },
    )

    assert response.status_code == 401
    assert body.consumed is False
    assert image_upstream.submitted == []


@pytest.mark.asyncio
async def test_openai_image_generations_enforces_declared_body_limit_after_auth(image_client) -> None:
    session, image_upstream, _settings = image_client
    body = TrackingBody(b'{"prompt":"must not be read"}')

    response = await session.post(
        "/v1/images/generations",
        content=body,
        headers={
            "Authorization": "Bearer image-api-key",
            "Content-Type": "application/json",
            "Content-Length": "1000000",
        },
    )

    assert response.status_code == 413
    assert response.json()["detail"] == "Request body too large"
    assert body.consumed is False
    assert image_upstream.submitted == []


@pytest.mark.asyncio
async def test_openai_image_generations_rejects_full_queue_before_reading_body(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-full-prefix",
        api_key="image-full-key",
        max_queued_jobs=1,
        poll_interval_seconds=0.001,
    )
    image_upstream = FakeImageUpstream()
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=image_upstream,
    )

    async with app.router.lifespan_context(app):
        JobStore(tmp_path).create({"kind": "image", "prompt": "already queued", "aspect_ratio": "square"})
        body = TrackingBody(b'{"prompt":"must not be read"}')
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/v1/images/generations",
                content=body,
                headers={
                    "Authorization": "Bearer image-full-key",
                    "Content-Type": "application/json",
                },
            )

    assert response.status_code == 429
    assert response.json()["detail"] == "Generation queue is full"
    assert body.consumed is False
    assert image_upstream.submitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_detail"),
    [
        ({"prompt": "", "n": 1, "size": "1024x1024"}, "prompt must be a non-empty string"),
        ({"prompt": "safe", "n": 2, "size": "1024x1024"}, "n must be 1"),
        ({"prompt": "safe", "n": 1, "size": "1024"}, "size must use WIDTHxHEIGHT"),
        (
            {"prompt": "safe", "n": 1, "size": "1024x1024", "response_format": "url"},
            "response_format must be b64_json",
        ),
        (
            {"prompt": "safe", "n": 1, "size": "1024x1024", "output_format": "jpeg"},
            "output_format must be png",
        ),
        (
            {"prompt": "safe", "n": 1, "size": "1024x1024", "background": []},
            "background must be auto or opaque",
        ),
        (
            {"prompt": "safe", "n": 1, "size": "1024x1024", "remote_url": "https://x"},
            "unsupported image generation fields: remote_url",
        ),
    ],
)
async def test_openai_image_generations_rejects_unsupported_payloads(
    image_client, payload: dict[str, object], expected_detail: str
) -> None:
    session, image_upstream, _settings = image_client

    response = await session.post(
        "/v1/images/generations",
        headers={"Authorization": "Bearer image-api-key"},
        json=payload,
    )

    assert response.status_code == 400
    assert response.json()["detail"] == expected_detail
    assert image_upstream.submitted == []


@pytest.mark.asyncio
async def test_openai_image_generations_normalizes_jpeg_result_to_png(tmp_path: Path) -> None:
    buffer = BytesIO()
    Image.new("RGB", (2, 1), (210, 90, 40)).save(buffer, format="JPEG")
    image_upstream = FakeImageUpstream(buffer.getvalue())
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-jpeg-prefix",
        api_key="image-jpeg-key",
        poll_interval_seconds=0.001,
    )
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=image_upstream,
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/v1/images/generations",
                headers={"Authorization": "Bearer image-jpeg-key"},
                json={"prompt": "normalize", "n": 1, "size": "1024x1024"},
            )

    assert response.status_code == 200
    decoded = base64.b64decode(response.json()["data"][0]["b64_json"], validate=True)
    assert decoded.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(BytesIO(decoded)) as image:
        assert image.format == "PNG"
        assert image.size == (2, 1)


@pytest.mark.asyncio
async def test_openai_image_generations_accepts_maximum_unicode_prompt(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-unicode-prefix",
        api_key="image-unicode-key",
        poll_interval_seconds=0.001,
    )
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=FakeImageUpstream(),
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/v1/images/generations",
                headers={"Authorization": "Bearer image-unicode-key"},
                json={
                    "model": "gpt-image-2-medium",
                    "prompt": "🦊" * 20_000,
                    "n": 1,
                    "size": "1024x1024",
                    "output_format": "png",
                },
            )

    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_openai_image_generations_sanitizes_worker_failure(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-fail-prefix",
        api_key="image-fail-key",
        poll_interval_seconds=0.001,
    )
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=FailingImageUpstream(),
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/v1/images/generations",
                headers={"Authorization": "Bearer image-fail-key"},
                json={"prompt": "fail safely", "n": 1, "size": "1024x1024"},
            )

    assert response.status_code == 502
    assert response.json()["detail"] == "Image generation failed"


@pytest.mark.asyncio
async def test_comfyui_image_generation_fails_immediately_when_not_configured(client) -> None:
    session, _upstream, _settings = client

    response = await session.post(
        "/fox-secret/prompt",
        json={
            "prompt": {
                "image": {
                    "class_type": "HermesImageGenerate",
                    "inputs": {"prompt": "not queued", "aspect_ratio": "square"},
                }
            }
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Hermes image generation is not configured"


@pytest.mark.asyncio
async def test_marinara_test_video_placeholder_queues_text_to_video(client) -> None:
    session, upstream, _settings = client

    queued = await session.post(
        "/fox-secret/prompt",
        json={
            "prompt": {
                "1": {
                    "class_type": "HermesFlux3Video",
                    "inputs": {
                        "prompt": "A cinematic plate of spaghetti",
                        "duration_seconds": "5",
                        "aspect_ratio": "16:9",
                        "resolution": "720p",
                        "generate_audio": True,
                        "grounding": True,
                        "image": "%reference_image_name%",
                    },
                }
            }
        },
    )

    assert queued.status_code == 200
    for _ in range(100):
        if upstream.submitted:
            break
        await asyncio.sleep(0.01)

    assert upstream.submitted
    request, image, image_mime = upstream.submitted[0]
    assert request.mode == "text_to_video"
    assert image is None
    assert image_mime is None


@pytest.mark.asyncio
async def test_job_log_includes_safe_upstream_code(tmp_path, caplog) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="fox-secret",
        api_key="k" * 24,
        poll_interval_seconds=0.01,
        retention_hours=48,
        max_queued_jobs=3,
    )
    app = create_app(settings=settings, upstream=FailingUpstream())
    with caplog.at_level("ERROR", logger="marinara-hermes-media-bridge"):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://bridge"
            ) as session:
                queued = await session.post(
                    "/fox-secret/prompt",
                    json={
                        "prompt": {
                            "1": {
                                "class_type": "HermesVideoGenerate",
                                "inputs": {
                                    "prompt": "A red fox turns toward the camera",
                                    "duration_seconds": 5,
                                    "aspect_ratio": "16:9",
                                    "resolution": "720p",
                                    "generate_audio": True,
                                    "grounding": False,
                                },
                            }
                        }
                    },
                )
                job_id = queued.json()["prompt_id"]
                for _ in range(100):
                    history = (await session.get(f"/fox-secret/history/{job_id}")).json()[job_id]
                    if history["status"]["completed"]:
                        break
                    await asyncio.sleep(0.01)

    assert "MANAGED_FAL_SUBMIT_HTTP_400" in caplog.text
    assert "Nous-managed FAL submission failed (HTTP 400)" not in caplog.text


@pytest.mark.asyncio
async def test_secret_prefix_is_required(client) -> None:
    session, _upstream, _settings = client
    assert (await session.get("/history/not-a-job")).status_code == 404
    assert (await session.get("/fox-secret/history/not-a-job")).status_code == 404


@pytest.mark.asyncio
async def test_marinara_comfyui_discovery_is_narrow(client) -> None:
    session, _upstream, _settings = client

    root = await session.get("/fox-secret")
    assert root.status_code == 200
    assert root.json() == {"status": "ok", "service": "marinara-hermes-media-bridge"}

    stats = await session.get("/fox-secret/system_stats")
    assert stats.status_code == 200
    assert stats.json()["system"]["os"] == "linux"

    expected = {
        "CheckpointLoaderSimple": (
            "ckpt_name",
            ["ltx-2.3", "pixverse-v6", "veo3.1", "seedance-2.0", "kling-v3-4k", "happy-horse"],
        ),
        "UNETLoader": (
            "unet_name",
            ["ltx-2.3", "pixverse-v6", "veo3.1", "seedance-2.0", "kling-v3-4k", "happy-horse"],
        ),
        "LoraLoader": ("lora_name", []),
    }
    for node_name, (input_name, choices) in expected.items():
        response = await session.get(f"/fox-secret/object_info/{node_name}")
        assert response.status_code == 200
        assert response.json()[node_name]["input"]["required"][input_name][0] == choices

    assert (await session.get("/fox-secret/object_info/ArbitraryNode")).status_code == 404
    assert (await session.get("/system_stats")).status_code == 404
    assert (await session.get("/object_info/CheckpointLoaderSimple")).status_code == 404
    assert (await session.get("/object_info/UNETLoader")).status_code == 404
    assert (await session.get("/object_info/LoraLoader")).status_code == 404


@pytest.mark.asyncio
async def test_openrouter_routes_require_bearer(client) -> None:
    session, upstream, _settings = client
    request = {"model": "pixverse-v6", "prompt": "A fox walks", "duration": 5}

    assert (await session.post("/v1/videos", json=request)).status_code == 401
    accepted = await session.post(
        "/v1/videos",
        json=request,
        headers={"Authorization": "Bearer test-local-key"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["id"]

    selected = await session.post(
        "/v1/videos",
        json={**request, "model": "kling-v3-4k"},
        headers={"Authorization": "Bearer test-local-key"},
    )
    assert selected.status_code == 200
    for _ in range(100):
        if len(upstream.submitted) >= 2:
            break
        await asyncio.sleep(0.01)
    assert any(getattr(submission[0], "model", None) == "kling-v3-4k" for submission in upstream.submitted)

    unsupported = await session.post(
        "/v1/videos",
        json={**request, "model": "premium-model"},
        headers={"Authorization": "Bearer test-local-key"},
    )
    assert unsupported.status_code == 400
    assert unsupported.json()["detail"] == "unsupported video model: premium-model"


@pytest.mark.asyncio
async def test_openrouter_limits_concurrent_authenticated_request_parsing(client) -> None:
    session, _upstream, _settings = client
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def delayed_body():
        first_started.set()
        await release_first.wait()
        yield b'{"model":"pixverse-v6","prompt":"first","duration":5}'

    first_task = asyncio.create_task(
        session.post(
            "/v1/videos",
            content=delayed_body(),
            headers={
                "Authorization": "Bearer test-local-key",
                "Content-Type": "application/json",
            },
        )
    )
    await asyncio.wait_for(first_started.wait(), timeout=1)
    second = await session.post(
        "/v1/videos",
        json={"model": "pixverse-v6", "prompt": "second", "duration": 5},
        headers={"Authorization": "Bearer test-local-key"},
    )
    release_first.set()
    first = await first_task

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["detail"] == "Another video request is being validated"


@pytest.mark.asyncio
async def test_openrouter_rejects_full_queue_before_reading_body(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="queue-prefix",
        api_key="queue-key",
        max_queued_jobs=1,
    )
    store = JobStore(tmp_path)
    store.create({"prompt": "already queued"})
    body_consumed = False

    async def body_that_must_not_be_read():
        nonlocal body_consumed
        body_consumed = True
        yield b'{"model":"pixverse-v6","prompt":"must not parse","duration":5}'

    app = create_app(settings=settings, upstream=FakeUpstream())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge") as session:
        response = await session.post(
            "/v1/videos",
            content=body_that_must_not_be_read(),
            headers={
                "Authorization": "Bearer queue-key",
                "Content-Type": "application/json",
            },
        )

    assert response.status_code == 429
    assert response.json()["detail"] == "Video queue is full"
    assert body_consumed is False


@pytest.mark.asyncio
async def test_openrouter_calls_frames_queue_image_to_video(client) -> None:
    session, upstream, _settings = client
    image_url = f"data:image/png;base64,{base64.b64encode(PNG).decode('ascii')}"

    accepted = await session.post(
        "/v1/videos",
        json={
            "model": "pixverse-v6",
            "prompt": "The fox gives a small, natural idle motion",
            "duration": 5,
            "aspect_ratio": "16:9",
            "resolution": "720p",
            "generate_audio": False,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                    "frame_type": "first_frame",
                },
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                    "frame_type": "last_frame",
                },
            ],
        },
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert accepted.status_code == 200
    for _ in range(100):
        if upstream.submitted:
            break
        await asyncio.sleep(0.01)

    assert upstream.submitted
    request, image, image_mime = upstream.submitted[0]
    assert request.mode == "image_to_video"
    assert image == PNG
    assert image_mime == "image/png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_mime", "malformed"),
    [
        ("image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64),
        ("image/jpeg", b"\xff\xd8\xff" + b"\x00" * 64),
        ("image/webp", b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 64),
    ],
)
async def test_openrouter_rejects_signature_only_frame_images(
    client, declared_mime: str, malformed: bytes
) -> None:
    session, upstream, _settings = client
    image_url = f"data:{declared_mime};base64,{base64.b64encode(malformed).decode('ascii')}"

    response = await session.post(
        "/v1/videos",
        json={
            "model": "pixverse-v6",
            "prompt": "This must not reach the provider",
            "duration": 5,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                    "frame_type": "first_frame",
                }
            ],
        },
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Frame image is malformed or unsafe"
    assert upstream.submitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_png",
    [
        _valid_png(width=8_193, height=1),
        _valid_png(width=4_097, height=4_097),
    ],
)
async def test_openrouter_rejects_unsafe_frame_dimensions(client, unsafe_png: bytes) -> None:
    session, upstream, _settings = client
    image_url = f"data:image/png;base64,{base64.b64encode(unsafe_png).decode('ascii')}"

    response = await session.post(
        "/v1/videos",
        json={
            "model": "pixverse-v6",
            "prompt": "This must not reach the provider",
            "duration": 5,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                    "frame_type": "first_frame",
                }
            ],
        },
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Frame image is malformed or unsafe"
    assert upstream.submitted == []


@pytest.mark.asyncio
async def test_openrouter_rejects_distinct_last_frame(client) -> None:
    session, upstream, _settings = client
    first_url = f"data:image/png;base64,{base64.b64encode(PNG).decode('ascii')}"
    last_url = f"data:image/png;base64,{base64.b64encode(PNG + b'different').decode('ascii')}"

    response = await session.post(
        "/v1/videos",
        json={
            "model": "pixverse-v6",
            "prompt": "A seamless loop",
            "duration": 5,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": first_url},
                    "frame_type": "first_frame",
                },
                {
                    "type": "image_url",
                    "image_url": {"url": last_url},
                    "frame_type": "last_frame",
                },
            ],
        },
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Distinct last-frame images are not supported"
    assert upstream.submitted == []


@pytest.mark.asyncio
async def test_openrouter_rejects_frame_over_decoded_upload_limit(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="bounded-prefix",
        api_key="bounded-key",
        max_upload_bytes=len(PNG) - 1,
    )
    upstream = FakeUpstream()
    app = create_app(settings=settings, upstream=upstream)
    image_url = f"data:image/png;base64,{base64.b64encode(PNG).decode('ascii')}"

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/v1/videos",
                json={
                    "model": "pixverse-v6",
                    "prompt": "A bounded frame",
                    "duration": 5,
                    "frame_images": [
                        {
                            "type": "image_url",
                            "image_url": {"url": image_url},
                            "frame_type": "first_frame",
                        }
                    ],
                },
                headers={"Authorization": "Bearer bounded-key"},
            )

    assert response.status_code == 413
    assert response.json()["detail"] == "Frame image exceeds configured upload limit"
    assert upstream.submitted == []


@pytest.mark.asyncio
async def test_openrouter_accepts_encoded_frame_over_one_mebibyte(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="large-frame-prefix",
        api_key="large-frame-key",
        poll_interval_seconds=0.01,
        max_upload_bytes=2 * 1024 * 1024,
    )
    upstream = FakeUpstream()
    app = create_app(settings=settings, upstream=upstream)
    large_png = _valid_png(ancillary_bytes=1_100_000)
    image_url = f"data:image/png;base64,{base64.b64encode(large_png).decode('ascii')}"

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/v1/videos",
                json={
                    "model": "pixverse-v6",
                    "prompt": "A large but valid opening frame",
                    "duration": 5,
                    "frame_images": [
                        {
                            "type": "image_url",
                            "image_url": {"url": image_url},
                            "frame_type": "first_frame",
                        }
                    ],
                },
                headers={"Authorization": "Bearer large-frame-key"},
            )
            for _ in range(100):
                if upstream.submitted:
                    break
                await asyncio.sleep(0.01)

    assert response.status_code == 200
    assert upstream.submitted[0][1] == large_png
    assert upstream.submitted[0][2] == "image/png"


@pytest.mark.asyncio
async def test_openrouter_validation_failure_removes_staged_frame(client) -> None:
    session, upstream, settings = client
    image_url = f"data:image/png;base64,{base64.b64encode(PNG).decode('ascii')}"

    response = await session.post(
        "/v1/videos",
        json={
            "model": "pixverse-v6",
            "prompt": "",
            "duration": 5,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                    "frame_type": "first_frame",
                }
            ],
        },
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert response.status_code == 400
    assert upstream.submitted == []
    assert list((settings.data_dir / "uploads").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_url", "expected_detail"),
    [
        ("https://example.invalid/avatar.png", "Frame images must use inline data URLs"),
        (
            f"data:image/jpeg;base64,{base64.b64encode(PNG).decode('ascii')}",
            "Frame image media type does not match its contents",
        ),
    ],
)
async def test_openrouter_rejects_unsafe_frame_sources(client, image_url, expected_detail) -> None:
    session, upstream, settings = client

    response = await session.post(
        "/v1/videos",
        json={
            "model": "pixverse-v6",
            "prompt": "A safe opening frame",
            "duration": 5,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                    "frame_type": "first_frame",
                }
            ],
        },
        headers={"Authorization": "Bearer test-local-key"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == expected_detail
    assert upstream.submitted == []
    assert list((settings.data_dir / "uploads").iterdir()) == []


@pytest.mark.asyncio
async def test_json_endpoints_reject_malformed_and_oversized_bodies(client) -> None:
    session, _upstream, _settings = client
    malformed = await session.post(
        "/v1/videos",
        content=b"{not-json",
        headers={"Authorization": "Bearer test-local-key", "Content-Type": "application/json"},
    )
    assert malformed.status_code == 400
    assert malformed.json()["detail"] == "Malformed JSON"

    oversized = await session.post(
        "/fox-secret/prompt",
        content=b"{" + b'"padding":"' + b"x" * 1_048_576 + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert oversized.status_code == 413


@pytest.mark.asyncio
async def test_chunked_multipart_body_is_bounded(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="bounded-prefix",
        api_key="bounded-key",
        max_upload_bytes=128,
    )
    app = create_app(settings=settings, upstream=FakeUpstream())
    boundary = "fox-boundary"
    prefix = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="image"; filename="large.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    body = ChunkedBody([prefix, b"x" * 600_000, b"x" * 600_000, f"\r\n--{boundary}--\r\n".encode()])
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/bounded-prefix/upload/image",
                content=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_openrouter_json_limit_does_not_expand_multipart_limit(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="scoped-limit-prefix",
        api_key="scoped-limit-key",
        max_upload_bytes=2 * 1024 * 1024,
    )
    app = create_app(settings=settings, upstream=FakeUpstream())
    boundary = "scoped-boundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="image"; filename="large.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + b"x" * (4 * 1024 * 1024)
        + f"\r\n--{boundary}--\r\n".encode()
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.post(
                "/scoped-limit-prefix/upload/image",
                content=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )

    assert response.status_code == 413
    assert response.json()["detail"] == "Request body too large"


@pytest.mark.asyncio
async def test_submitting_status_maps_to_in_progress(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="status-prefix",
        api_key="status-key",
    )
    app = create_app(settings=settings, upstream=FakeUpstream())
    async with app.router.lifespan_context(app):
        store = JobStore(tmp_path)
        job_id = store.create({"prompt": "queued"})
        store.update(job_id, status="submitting", upstream_id="upstream-123")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.get(
                f"/v1/videos/{job_id}", headers={"Authorization": "Bearer status-key"}
            )
    assert response.status_code == 200
    assert response.json()["status"] == "in_progress"


@pytest.mark.asyncio
async def test_openrouter_video_content_rejects_completed_image_job(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="protocol-prefix",
        api_key="protocol-key",
        poll_interval_seconds=0.001,
    )
    store = JobStore(tmp_path)
    job_id = store.create({"kind": "image", "prompt": "image only", "aspect_ratio": "square"})
    filename = f"{job_id}.png"
    (store.result_dir / filename).write_bytes(PNG)
    store.update(job_id, status="completed", result_filename=filename)
    app = create_app(settings=settings, upstream=FakeUpstream(), image_upstream=FakeImageUpstream())

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        ) as session:
            response = await session.get(
                f"/v1/videos/{job_id}/content",
                headers={"Authorization": "Bearer protocol-key"},
            )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_restart_does_not_resubmit_unknown_submission(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="restart-prefix",
        api_key="restart-key",
        poll_interval_seconds=0.001,
        max_queued_jobs=5,
        retention_hours=48,
        max_upload_bytes=10 * 1024 * 1024,
        max_video_bytes=200 * 1024 * 1024,
    )
    store = JobStore(tmp_path)
    job_id = store.create(
        {
            "prompt": "Do not duplicate this generation",
            "duration": 5,
            "aspect_ratio": "16:9",
            "resolution": "720p",
            "generate_audio": True,
            "grounding": True,
            "image_name": None,
        }
    )
    store.update(job_id, status="submitting")
    upstream = FakeUpstream()
    app = create_app(settings=settings, upstream=upstream)

    async with app.router.lifespan_context(app):
        for _ in range(20):
            if store.get(job_id)["status"] == "failed":
                break
            await asyncio.sleep(0.005)

    job = store.get(job_id)
    assert job["status"] == "failed"
    assert "duplicate billing" in job["error"]
    assert upstream.submitted == []


@pytest.mark.asyncio
async def test_restart_does_not_resubmit_unknown_image_generation(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        url_prefix="image-restart-prefix",
        api_key="image-restart-key",
        poll_interval_seconds=0.001,
    )
    store = JobStore(tmp_path)
    job_id = store.create({"kind": "image", "prompt": "do not duplicate", "aspect_ratio": "square"})
    store.update(job_id, status="submitting")
    image_upstream = FakeImageUpstream()
    app = create_app(
        settings=settings,
        upstream=FakeUpstream(),
        image_upstream=image_upstream,
    )

    restarted = None
    async with app.router.lifespan_context(app):
        for _ in range(100):
            restarted = JobStore(tmp_path).get(job_id)
            if restarted is not None and restarted["status"] == "failed":
                break
            await asyncio.sleep(0.01)

    assert restarted is not None
    assert restarted["status"] == "failed"
    assert "not resubmitted" in restarted["error"]
    assert image_upstream.submitted == []


@pytest.mark.asyncio
async def test_rejects_non_image_upload(client) -> None:
    session, _upstream, _settings = client
    response = await session.post(
        "/fox-secret/upload/image",
        files={"image": ("fake.png", b"not an image", "image/png")},
    )
    assert response.status_code == 400
