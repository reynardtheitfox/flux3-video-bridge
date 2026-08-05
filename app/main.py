from __future__ import annotations

import asyncio
import base64
import binascii
import dataclasses
import json
import logging
import secrets
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Optional

import anyio
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, UnidentifiedImageError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.image_upstream import HermesImageClient
from app.image_workflow import (
    ImageRequest,
    image_request_from_dict,
    parse_image_workflow,
    parse_openai_image_request,
)
from app.store import JobStore
from app.upstream import NousFalVideoClient, UpstreamError
from app.video_models import DEFAULT_VIDEO_MODEL, SUPPORTED_VIDEO_MODELS
from app.workflow import Flux3Request, WorkflowError, parse_flux3_workflow

logger = logging.getLogger("marinara-hermes-media-bridge")
_MAX_IMAGE_EDGE = 8_192
_MAX_IMAGE_PIXELS = 16_777_216


class RequestBodyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        path_limits: dict[str, int] | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.path_limits = path_limits or {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        max_bytes = self.path_limits.get(str(scope.get("path", "")), self.max_bytes)
        declared = dict(scope.get("headers", [])).get(b"content-length")
        declared_error: tuple[int, str] | None = None
        if declared:
            try:
                if int(declared) > max_bytes:
                    declared_error = (413, "Request body too large")
            except ValueError:
                declared_error = (400, "Invalid Content-Length")

        received = 0
        request_error: tuple[int, str] | None = None
        override_sent = False

        async def limited_receive() -> Message:
            nonlocal received, request_error
            if declared_error is not None:
                request_error = declared_error
                return {"type": "http.request", "body": b"", "more_body": False}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_bytes:
                    request_error = (413, "Request body too large")
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        async def limited_send(message: Message) -> None:
            nonlocal override_sent
            if request_error is not None:
                if not override_sent:
                    override_sent = True
                    status_code, detail = request_error
                    await JSONResponse({"detail": detail}, status_code=status_code)(scope, receive, send)
                return
            await send(message)

        await self.app(scope, limited_receive, limited_send)


def _image_type(data: bytes) -> tuple[str, str] | None:
    formats = {
        "PNG": ("png", "image/png"),
        "JPEG": ("jpg", "image/jpeg"),
        "WEBP": ("webp", "image/webp"),
    }
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                detected = formats.get(image.format or "")
                width, height = image.size
                if (
                    detected is None
                    or width < 1
                    or height < 1
                    or width > _MAX_IMAGE_EDGE
                    or height > _MAX_IMAGE_EDGE
                    or width * height > _MAX_IMAGE_PIXELS
                ):
                    return None
                image.verify()
            with Image.open(BytesIO(data)) as image:
                image.load()
        return detected
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        ValueError,
    ):
        return None


def _image_as_png(data: bytes, max_bytes: int) -> bytes:
    detected = _image_type(data)
    if detected is None:
        raise ValueError("Generated image is malformed or unsafe")
    if detected[0] == "png":
        if len(data) > max_bytes:
            raise ValueError("Generated PNG exceeds the configured limit")
        return data

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                image.load()
                converted = image.convert("RGBA" if "A" in image.getbands() else "RGB")
                output = BytesIO()
                converted.save(output, format="PNG")
                png = output.getvalue()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        ValueError,
    ) as exc:
        raise ValueError("Generated image could not be normalized") from exc
    if len(png) > max_bytes or _image_type(png) is None:
        raise ValueError("Normalized PNG exceeds the configured limit or is invalid")
    return png


def _decode_inline_image(value: object, max_bytes: int) -> tuple[bytes, str]:
    if not isinstance(value, str) or not value.startswith("data:"):
        raise HTTPException(status_code=400, detail="Frame images must use inline data URLs")
    header, separator, encoded = value.partition(",")
    mime_by_header = {
        "data:image/png;base64": "image/png",
        "data:image/jpeg;base64": "image/jpeg",
        "data:image/webp;base64": "image/webp",
    }
    declared_mime = mime_by_header.get(header.lower())
    if not separator or declared_mime is None:
        raise HTTPException(
            status_code=400,
            detail="Only base64 PNG, JPEG, and WebP frame images are accepted",
        )
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="Frame image contains invalid base64 data") from None
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="Frame image exceeds configured upload limit")
    detected = _image_type(data)
    if detected is None:
        raise HTTPException(status_code=400, detail="Frame image is malformed or unsafe")
    if detected[1] != declared_mime:
        raise HTTPException(status_code=400, detail="Frame image media type does not match its contents")
    return data, detected[0]


def _openrouter_json_limit(max_image_bytes: int) -> int:
    encoded_image_bytes = 4 * ((max_image_bytes + 2) // 3)
    return 2 * encoded_image_bytes + 1_048_576


async def _is_mp4(path: Path) -> bool:
    async with await anyio.open_file(path, "rb") as handle:
        header = await handle.read(12)
    return len(header) >= 12 and header[4:8] == b"ftyp"


def _request_from_dict(value: dict[str, Any]) -> Flux3Request:
    return Flux3Request(**value)


async def _read_json_object(request: Request, max_bytes: int = 1_048_576) -> dict[str, Any]:
    body = bytearray()
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="JSON request too large")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Malformed JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON object required")
    return payload


def create_app(
    settings: Settings | None = None,
    upstream: Any | None = None,
    image_upstream: Any | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    openrouter_json_limit = _openrouter_json_limit(settings.max_upload_bytes)
    store = JobStore(settings.data_dir)
    queue: asyncio.Queue[str] = asyncio.Queue()
    openrouter_validation_slot = asyncio.Semaphore(1)
    worker_task: asyncio.Task[None] | None = None
    resolved_upstream = upstream
    resolved_image_upstream = image_upstream

    async def process_job(job_id: str) -> None:
        job = store.get(job_id)
        if job is None or job["status"] not in {"pending", "submitting", "in_progress"}:
            return
        is_image_job = job["request"].get("kind") == "image"
        if job["status"] in {"submitting", "in_progress"}:
            store.update(
                job_id,
                status="failed",
                error=(
                    "Bridge restarted while upstream generation state was unknown; "
                    "the job was not resubmitted to avoid duplicate billing"
                ),
            )
            return
        try:
            if is_image_job:
                request = image_request_from_dict(job["request"])
                if resolved_image_upstream is None:
                    raise WorkflowError("Hermes image generation is not configured")
                temp = store.result_dir / f"{job_id}.image.tmp"
                async_temp = anyio.Path(temp)
                await async_temp.unlink(missing_ok=True)
                store.update(job_id, status="submitting")
                try:
                    await resolved_image_upstream.generate_to(
                        request,
                        temp,
                        settings.max_image_bytes,
                        idempotency_key=job_id,
                    )
                    if not temp.is_file() or temp.stat().st_size > settings.max_image_bytes:
                        raise RuntimeError("Hermes image result exceeded the configured limit")
                    image_data = await async_temp.read_bytes()
                    detected_image = await anyio.to_thread.run_sync(_image_type, image_data)
                    if detected_image is None:
                        raise RuntimeError("Hermes image tool returned an unsupported result")
                    filename = f"{job_id}.{detected_image[0]}"
                    await async_temp.replace(store.result_dir / filename)
                finally:
                    await async_temp.unlink(missing_ok=True)
                store.update(job_id, status="completed", result_filename=filename)
                return

            request = _request_from_dict(job["request"])
            image: bytes | None = None
            image_mime: str | None = None
            if job.get("upload_name"):
                image_path = store.upload_dir / Path(str(job["upload_name"])).name
                image = await anyio.Path(image_path).read_bytes()
                detected = await anyio.to_thread.run_sync(_image_type, image)
                if detected is None:
                    raise RuntimeError("Uploaded opening frame is no longer a valid image")
                image_mime = detected[1]

            filename = f"{job_id}.mp4"
            destination = store.result_dir / filename
            temp = destination.with_suffix(".tmp")
            async_temp = anyio.Path(temp)
            await async_temp.unlink(missing_ok=True)
            store.update(job_id, status="submitting")
            try:
                await resolved_upstream.generate_to(
                    request,
                    image,
                    image_mime,
                    temp,
                    settings.max_video_bytes,
                    idempotency_key=job_id,
                )
                if not await _is_mp4(temp):
                    raise RuntimeError("Managed FAL returned a non-MP4 result")
                await async_temp.replace(destination)
            finally:
                await async_temp.unlink(missing_ok=True)
            store.update(job_id, status="completed", result_filename=filename)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            diagnostic_code = exc.code if isinstance(exc, UpstreamError) else type(exc).__name__
            logger.error(
                "%s job %s failed (%s)",
                "Image" if is_image_job else "Video",
                job_id,
                diagnostic_code,
            )
            public_error = (
                str(exc)
                if isinstance(exc, (UpstreamError, WorkflowError))
                else "Bridge operation failed; inspect container logs"
            )
            store.update(job_id, status="failed", error=public_error[:500])

    async def worker() -> None:
        while True:
            job_id = await queue.get()
            try:
                await process_job(job_id)
            finally:
                queue.task_done()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal worker_task, resolved_upstream, resolved_image_upstream
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        store.cleanup(time.time() - settings.retention_hours * 3600)
        if resolved_upstream is None:
            resolved_upstream = NousFalVideoClient()
        if resolved_image_upstream is None and settings.image_tool_url:
            if settings.image_tool_api_key is None:
                raise RuntimeError("Hermes image tool API key is unavailable")
            resolved_image_upstream = HermesImageClient(
                settings.image_tool_url,
                settings.image_tool_api_key,
                timeout_seconds=settings.image_tool_timeout_seconds,
                ca_cert=settings.image_tool_ca_cert,
            )
        worker_task = asyncio.create_task(worker(), name="media-generation-worker")
        for active_id in store.active_ids():
            queue.put_nowait(active_id)
        yield
        if worker_task:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)

    app = FastAPI(
        title="Hermes Managed Media Bridge",
        version="0.3.2",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=settings.max_upload_bytes + 1_048_576,
        path_limits={
            "/v1/videos": openrouter_json_limit,
            "/v1/images/generations": 96 * 1024,
        },
    )
    prefix = f"/{settings.url_prefix}"

    def create_job(request: Flux3Request, upload_name: str | None = None) -> str:
        if store.active_count() >= settings.max_queued_jobs:
            raise HTTPException(status_code=429, detail="Video queue is full")
        if upload_name:
            path = store.upload_dir / Path(upload_name).name
            if not path.is_file():
                raise HTTPException(status_code=400, detail="Referenced image upload does not exist")
        job_id = store.create(dataclasses.asdict(request), upload_name=upload_name)
        queue.put_nowait(job_id)
        return job_id

    def create_image_job(request: ImageRequest) -> str:
        if resolved_image_upstream is None:
            raise HTTPException(status_code=503, detail="Hermes image generation is not configured")
        if store.active_count() >= settings.max_queued_jobs:
            raise HTTPException(status_code=429, detail="Generation queue is full")
        job_id = store.create(dataclasses.asdict(request))
        queue.put_nowait(job_id)
        return job_id

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        return {
            "status": "ok",
            "active_jobs": store.active_count(),
            "worker_running": bool(worker_task and not worker_task.done()),
            "image_generation_configured": resolved_image_upstream is not None,
        }

    @app.get(prefix)
    async def comfyui_root() -> dict[str, str]:
        return {"status": "ok", "service": "marinara-hermes-media-bridge"}

    @app.get(f"{prefix}/system_stats")
    async def comfyui_system_stats() -> dict[str, object]:
        return {"system": {"os": "linux"}, "devices": []}

    def comfyui_loader_info(node_name: str, input_name: str, choices: list[str]) -> dict[str, object]:
        return {
            node_name: {
                "input": {"required": {input_name: [choices]}},
                "output": [],
                "output_name": [],
                "name": node_name,
                "display_name": node_name,
                "description": "Nous-managed PixVerse bridge compatibility metadata",
                "category": "loaders",
                "output_node": False,
            }
        }

    @app.get(f"{prefix}/object_info/CheckpointLoaderSimple")
    async def comfyui_checkpoint_info() -> dict[str, object]:
        return comfyui_loader_info("CheckpointLoaderSimple", "ckpt_name", list(SUPPORTED_VIDEO_MODELS))

    @app.get(f"{prefix}/object_info/UNETLoader")
    async def comfyui_unet_info() -> dict[str, object]:
        return comfyui_loader_info("UNETLoader", "unet_name", list(SUPPORTED_VIDEO_MODELS))

    @app.get(f"{prefix}/object_info/LoraLoader")
    async def comfyui_lora_info() -> dict[str, object]:
        return comfyui_loader_info("LoraLoader", "lora_name", [])

    @app.post(f"{prefix}/upload/image")
    async def upload_image(
        image: Annotated[UploadFile, File()],
        overwrite: Annotated[str | None, Form()] = None,
    ) -> dict[str, str]:
        del overwrite
        data = await image.read(settings.max_upload_bytes + 1)
        if len(data) > settings.max_upload_bytes:
            raise HTTPException(status_code=413, detail="Image exceeds 10 MiB limit")
        detected = await anyio.to_thread.run_sync(_image_type, data)
        if detected is None:
            raise HTTPException(status_code=400, detail="Only PNG, JPEG, and WebP images are accepted")
        filename = f"{uuid.uuid4().hex}.{detected[0]}"
        (store.upload_dir / filename).write_bytes(data)
        return {"name": filename, "subfolder": "", "type": "input"}

    @app.post(f"{prefix}/prompt")
    async def prompt(request: Request) -> dict[str, object]:
        payload = await _read_json_object(request)
        try:
            workflow = payload.get("prompt")
            is_image_workflow = isinstance(workflow, dict) and any(
                isinstance(node, dict) and node.get("class_type") == "HermesImageGenerate"
                for node in workflow.values()
            )
            if is_image_workflow:
                image_request = parse_image_workflow(workflow)
                job_id = create_image_job(image_request)
            else:
                video_request = parse_flux3_workflow(workflow)
                job_id = create_job(video_request, video_request.image_name)
        except HTTPException:
            raise
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request") from exc
        return {"prompt_id": job_id, "number": 1, "node_errors": {}}

    @app.get(f"{prefix}/history/{{job_id}}")
    async def history(job_id: str) -> dict[str, object]:
        job = store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if job["status"] == "failed":
            status = {
                "status_str": "error",
                "completed": True,
                "messages": [job.get("error") or "Generation failed"],
            }
            outputs: dict[str, object] = {}
        elif job["status"] == "completed":
            status = {"status_str": "success", "completed": True, "messages": []}
            output_file = {"filename": job["result_filename"], "subfolder": "", "type": "output"}
            if job["request"].get("kind") == "image":
                outputs = {"hermes_image": {"images": [output_file]}}
            else:
                outputs = {"flux3": {"gifs": [output_file]}}
        else:
            status = {"status_str": "running", "completed": False, "messages": []}
            outputs = {}
        return {job_id: {"prompt": [0, job_id, {}, {}, []], "outputs": outputs, "status": status}}

    @app.get(f"{prefix}/view")
    async def view(filename: str, subfolder: str = "", type: str = "output") -> FileResponse:
        del subfolder, type
        clean = Path(filename).name
        media_types = {
            ".mp4": "video/mp4",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".webp": "image/webp",
        }
        media_type = media_types.get(Path(clean).suffix.lower())
        if clean != filename or media_type is None:
            raise HTTPException(status_code=400, detail="Invalid filename")
        path = store.result_dir / clean
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Result not found")
        return FileResponse(path, media_type=media_type, filename=clean)

    def require_bearer(authorization: str | None) -> None:
        expected = f"Bearer {settings.api_key}"
        if authorization is None or not secrets.compare_digest(authorization, expected):
            raise HTTPException(
                status_code=401, detail="Invalid bearer token", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.get("/v1/models")
    async def openai_models(authorization: str | None = Header(None)) -> dict[str, object]:
        require_bearer(authorization)
        if resolved_image_upstream is None:
            raise HTTPException(status_code=503, detail="Hermes image generation is not configured")
        return {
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

    async def _create_openrouter_video(request: Request) -> dict[str, str]:
        payload = await _read_json_object(request, max_bytes=openrouter_json_limit)
        model = payload.get("model", DEFAULT_VIDEO_MODEL)
        duration = payload.get("duration", 10)
        upload_name: str | None = None
        frame_images = payload.get("frame_images")
        if frame_images is not None:
            if not isinstance(frame_images, list) or not 1 <= len(frame_images) <= 2:
                raise HTTPException(status_code=400, detail="frame_images must contain one or two frames")
            frame_urls: dict[str, object] = {}
            for frame in frame_images:
                if not isinstance(frame, dict) or frame.get("type") != "image_url":
                    raise HTTPException(status_code=400, detail="Invalid frame image entry")
                frame_type = frame.get("frame_type")
                if frame_type not in {"first_frame", "last_frame"} or frame_type in frame_urls:
                    raise HTTPException(status_code=400, detail="Invalid or duplicate frame type")
                image_url = frame.get("image_url")
                if not isinstance(image_url, dict):
                    raise HTTPException(status_code=400, detail="Invalid frame image URL")
                frame_urls[frame_type] = image_url.get("url")
            first_url = frame_urls.get("first_frame")
            if first_url is None:
                raise HTTPException(status_code=400, detail="frame_images requires a first_frame")
            first_frame, first_extension = await anyio.to_thread.run_sync(
                _decode_inline_image,
                first_url,
                settings.max_upload_bytes,
            )
            last_url = frame_urls.get("last_frame")
            if last_url is not None and last_url != first_url:
                last_frame, _ = await anyio.to_thread.run_sync(
                    _decode_inline_image,
                    last_url,
                    settings.max_upload_bytes,
                )
                if last_frame != first_frame:
                    raise HTTPException(
                        status_code=400,
                        detail="Distinct last-frame images are not supported",
                    )
            upload_name = f"{uuid.uuid4().hex}.{first_extension}"
            await anyio.Path(store.upload_dir / upload_name).write_bytes(first_frame)
        workflow = {
            "1": {
                "class_type": "HermesFlux3Video",
                "inputs": {
                    "prompt": payload.get("prompt"),
                    "duration_seconds": duration,
                    "aspect_ratio": payload.get("aspect_ratio", "16:9"),
                    "resolution": payload.get("resolution", "720p"),
                    "generate_audio": payload.get("generate_audio", True),
                    "grounding": payload.get("grounding", True),
                    "model": model,
                    **({"image": upload_name} if upload_name else {}),
                },
            }
        }
        try:
            try:
                video_request = parse_flux3_workflow(workflow)
            except WorkflowError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            job_id = create_job(video_request, upload_name)
        except Exception:
            if upload_name:
                await anyio.Path(store.upload_dir / upload_name).unlink(missing_ok=True)
            raise
        return {"id": job_id, "status": "pending"}

    @app.post("/v1/videos")
    async def openrouter_create(
        request: Request,
        authorization: Optional[str] = Header(None),  # noqa: UP045
    ) -> dict[str, str]:
        require_bearer(authorization)
        if store.active_count() >= settings.max_queued_jobs:
            raise HTTPException(status_code=429, detail="Video queue is full")
        if openrouter_validation_slot.locked():
            raise HTTPException(status_code=429, detail="Another video request is being validated")
        await openrouter_validation_slot.acquire()
        try:
            return await _create_openrouter_video(request)
        finally:
            openrouter_validation_slot.release()

    async def wait_for_image_job(job_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + settings.image_tool_timeout_seconds + 30
        while True:
            job = store.get(job_id)
            if job is None:
                raise HTTPException(status_code=502, detail="Image generation state was lost")
            if job["status"] in {"completed", "failed"}:
                return job
            if time.monotonic() >= deadline:
                raise HTTPException(status_code=504, detail="Image generation timed out")
            await asyncio.sleep(min(settings.poll_interval_seconds, 0.1))

    @app.post("/v1/images/generations")
    async def openai_image_generation(
        request: Request,
        authorization: Optional[str] = Header(None),  # noqa: UP045
    ) -> dict[str, object]:
        require_bearer(authorization)
        if resolved_image_upstream is None:
            raise HTTPException(status_code=503, detail="Hermes image generation is not configured")
        if store.active_count() >= settings.max_queued_jobs:
            raise HTTPException(status_code=429, detail="Generation queue is full")
        payload = await _read_json_object(request, max_bytes=96 * 1024)
        try:
            image_request = parse_openai_image_request(payload)
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = create_image_job(image_request)
        job = await wait_for_image_job(job_id)
        if job["status"] != "completed" or not job.get("result_filename"):
            raise HTTPException(status_code=502, detail="Image generation failed")
        result_path = store.result_dir / Path(str(job["result_filename"])).name
        try:
            image_data = await anyio.Path(result_path).read_bytes()
            png = await anyio.to_thread.run_sync(_image_as_png, image_data, settings.max_image_bytes)
        except (OSError, ValueError):
            raise HTTPException(status_code=502, detail="Image generation result was invalid") from None
        return {
            "created": int(job["created_at"]),
            "data": [{"b64_json": base64.b64encode(png).decode("ascii")}],
        }

    @app.get("/v1/videos/{job_id}")
    async def openrouter_status(job_id: str, authorization: str | None = Header(None)) -> JSONResponse:
        require_bearer(authorization)
        job = store.get(job_id)
        if job is None or job["request"].get("kind") == "image":
            raise HTTPException(status_code=404, detail="Job not found")
        status_map = {
            "pending": "pending",
            "submitting": "in_progress",
            "in_progress": "in_progress",
            "completed": "completed",
            "failed": "failed",
        }
        body: dict[str, object] = {"id": job_id, "status": status_map[job["status"]]}
        if job.get("error"):
            body["error"] = job["error"]
        return JSONResponse(body)

    @app.get("/v1/videos/{job_id}/content")
    async def openrouter_content(job_id: str, authorization: str | None = Header(None)) -> FileResponse:
        require_bearer(authorization)
        job = store.get(job_id)
        if (
            job is None
            or job["request"].get("kind") == "image"
            or job["status"] != "completed"
            or not job.get("result_filename")
        ):
            raise HTTPException(status_code=404, detail="Completed video not found")
        path = store.result_dir / Path(str(job["result_filename"])).name
        return FileResponse(path, media_type="video/mp4", filename=path.name)

    return app
