from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import anyio
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.store import JobStore
from app.upstream import NousFlux3Client, UpstreamError
from app.workflow import Flux3Request, WorkflowError, parse_flux3_workflow

logger = logging.getLogger("flux3-video-bridge")
TERMINAL_FAILURES = {"error", "failed", "cancelled", "expired", "request moderated", "content moderated"}
READY_STATUSES = {"ready", "completed", "succeeded", "success"}


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope.get("headers", [])).get(b"content-length")
        if declared:
            try:
                if int(declared) > self.max_bytes:
                    await JSONResponse({"detail": "Request body too large"}, status_code=413)(
                        scope, receive, send
                    )
                    return
            except ValueError:
                await JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)(
                    scope, receive, send
                )
                return

        received = 0
        too_large = False
        override_sent = False

        async def limited_receive() -> Message:
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    too_large = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        async def limited_send(message: Message) -> None:
            nonlocal override_sent
            if too_large:
                if not override_sent:
                    override_sent = True
                    await JSONResponse({"detail": "Request body too large"}, status_code=413)(
                        scope, receive, send
                    )
                return
            await send(message)

        await self.app(scope, limited_receive, limited_send)


def _image_type(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


async def _is_mp4(path: Path) -> bool:
    async with await anyio.open_file(path, "rb") as handle:
        header = await handle.read(12)
    return len(header) >= 12 and header[4:8] == b"ftyp"


def _request_from_dict(value: dict[str, Any]) -> Flux3Request:
    return Flux3Request(**value)


async def _read_json_object(request: Request, max_bytes: int = 1_048_576) -> dict[str, Any]:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="JSON request too large")
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Malformed JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON object required")
    return payload


def create_app(settings: Settings | None = None, upstream: Any | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = JobStore(settings.data_dir)
    queue: asyncio.Queue[str] = asyncio.Queue()
    worker_task: asyncio.Task[None] | None = None
    resolved_upstream = upstream

    async def process_job(job_id: str) -> None:
        job = store.get(job_id)
        if job is None or job["status"] not in {"pending", "submitting", "in_progress"}:
            return
        if job["status"] == "submitting" and not job.get("upstream_id"):
            store.update(
                job_id,
                status="failed",
                error=(
                    "Bridge restarted while FLUX 3 submission state was unknown; "
                    "the job was not resubmitted to avoid duplicate billing"
                ),
            )
            return
        try:
            request = _request_from_dict(job["request"])
            upstream_id = job.get("upstream_id")
            if not upstream_id:
                image: bytes | None = None
                image_mime: str | None = None
                if job.get("upload_name"):
                    image_path = store.upload_dir / Path(str(job["upload_name"])).name
                    image = image_path.read_bytes()
                    detected = _image_type(image)
                    if detected is None:
                        raise RuntimeError("Uploaded opening frame is no longer a valid image")
                    image_mime = detected[1]
                store.update(job_id, status="submitting")
                upstream_id = await resolved_upstream.submit(request, image, image_mime)
                store.update(job_id, status="in_progress", upstream_id=upstream_id)

            while True:
                result = await resolved_upstream.poll(str(upstream_id))
                status = str(result.get("status", "unknown")).strip().lower()
                if status in READY_STATUSES:
                    video_url = result.get("video_url")
                    if not isinstance(video_url, str) or not video_url:
                        raise RuntimeError("FLUX 3 completed without a video URL")
                    filename = f"{job_id}.mp4"
                    destination = store.result_dir / filename
                    temp = destination.with_suffix(".tmp")
                    async_temp = anyio.Path(temp)
                    await async_temp.unlink(missing_ok=True)
                    try:
                        await resolved_upstream.download_to(video_url, temp, settings.max_video_bytes)
                        if not await _is_mp4(temp):
                            raise RuntimeError("FLUX 3 returned a non-MP4 result")
                        await async_temp.replace(destination)
                    finally:
                        await async_temp.unlink(missing_ok=True)
                    store.update(job_id, status="completed", result_filename=filename)
                    return
                if status in TERMINAL_FAILURES:
                    raise RuntimeError(str(result.get("error") or f"FLUX 3 generation {status}"))
                await asyncio.sleep(settings.poll_interval_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Video job %s failed (%s)", job_id, type(exc).__name__)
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
        nonlocal worker_task, resolved_upstream
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        store.cleanup(time.time() - settings.retention_hours * 3600)
        if resolved_upstream is None:
            resolved_upstream = NousFlux3Client()
        worker_task = asyncio.create_task(worker(), name="flux3-video-worker")
        for active_id in store.active_ids():
            queue.put_nowait(active_id)
        yield
        if worker_task:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)

    app = FastAPI(
        title="Nous FLUX 3 Video Bridge",
        version="0.1.5",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=settings.max_upload_bytes + 1_048_576,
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

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        return {
            "status": "ok",
            "active_jobs": store.active_count(),
            "worker_running": bool(worker_task and not worker_task.done()),
        }

    @app.get(prefix)
    async def comfyui_root() -> dict[str, str]:
        return {"status": "ok", "service": "flux3-video-bridge"}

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
                "description": "FLUX 3 bridge compatibility metadata",
                "category": "loaders",
                "output_node": False,
            }
        }

    @app.get(f"{prefix}/object_info/CheckpointLoaderSimple")
    async def comfyui_checkpoint_info() -> dict[str, object]:
        return comfyui_loader_info("CheckpointLoaderSimple", "ckpt_name", ["flux3-video"])

    @app.get(f"{prefix}/object_info/UNETLoader")
    async def comfyui_unet_info() -> dict[str, object]:
        return comfyui_loader_info("UNETLoader", "unet_name", ["flux3-video"])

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
        detected = _image_type(data)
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
            video_request = parse_flux3_workflow(workflow)
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request") from exc
        job_id = create_job(video_request, video_request.image_name)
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
            outputs = {
                "flux3": {"gifs": [{"filename": job["result_filename"], "subfolder": "", "type": "output"}]}
            }
        else:
            status = {"status_str": "running", "completed": False, "messages": []}
            outputs = {}
        return {job_id: {"prompt": [0, job_id, {}, {}, []], "outputs": outputs, "status": status}}

    @app.get(f"{prefix}/view")
    async def view(filename: str, subfolder: str = "", type: str = "output") -> FileResponse:
        del subfolder, type
        clean = Path(filename).name
        if clean != filename or not clean.endswith(".mp4"):
            raise HTTPException(status_code=400, detail="Invalid filename")
        path = store.result_dir / clean
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Video not found")
        return FileResponse(path, media_type="video/mp4", filename=clean)

    def require_bearer(authorization: str | None) -> None:
        expected = f"Bearer {settings.api_key}"
        if authorization is None or not secrets.compare_digest(authorization, expected):
            raise HTTPException(
                status_code=401, detail="Invalid bearer token", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.post("/v1/videos")
    async def openrouter_create(request: Request, authorization: str | None = Header(None)) -> dict[str, str]:
        require_bearer(authorization)
        payload = await _read_json_object(request)
        duration = payload.get("duration", 10)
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
                },
            }
        }
        try:
            video_request = parse_flux3_workflow(workflow)
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        job_id = create_job(video_request)
        return {"id": job_id, "status": "pending"}

    @app.get("/v1/videos/{job_id}")
    async def openrouter_status(job_id: str, authorization: str | None = Header(None)) -> JSONResponse:
        require_bearer(authorization)
        job = store.get(job_id)
        if job is None:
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
        if job is None or job["status"] != "completed" or not job.get("result_filename"):
            raise HTTPException(status_code=404, detail="Completed video not found")
        path = store.result_dir / Path(str(job["result_filename"])).name
        return FileResponse(path, media_type="video/mp4", filename=path.name)

    return app
