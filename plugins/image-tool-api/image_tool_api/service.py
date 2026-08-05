from __future__ import annotations

import hmac
import ipaddress
import json
import os
import ssl
import stat
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
WEBP_RIFF = b"RIFF"
WEBP_MAGIC = b"WEBP"
ALLOWED_ASPECT_RATIOS = frozenset({"landscape", "square", "portrait"})
DEFAULT_MAX_OUTPUT_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_HTTP_CONNECTIONS = 8
DEFAULT_CLIENT_READ_TIMEOUT_SECONDS = 15.0


class _ProviderOutputRejected(Exception):
    pass


def valid_api_key(value: str) -> bool:
    return (
        len(value) >= 32
        and len(set(value)) >= 8
        and all(33 <= ord(character) <= 126 for character in value)
    )


class _ProviderOutputUnavailable(Exception):
    pass


def _close_fd(fd: int) -> OSError | None:
    try:
        os.close(fd)
    except OSError as exc:
        return exc
    return None


def _advance_directory(directory_fd: int, component: str, flags: int) -> int:
    try:
        next_fd = os.open(component, flags, dir_fd=directory_fd)
    except OSError:
        _close_fd(directory_fd)
        raise
    close_error = _close_fd(directory_fd)
    if close_error is not None:
        _close_fd(next_fd)
        raise close_error
    return next_fd


def _open_directory_chain(path: Path, flags: int) -> int:
    components = path.parts
    if not path.is_absolute() or len(components) < 2:
        raise _ProviderOutputRejected
    directory_fd = os.open(components[0], flags)
    for component in components[1:]:
        directory_fd = _advance_directory(directory_fd, component, flags)
    return directory_fd


def _read_open_image(image_fd: int, max_output_bytes: int) -> bytes:
    before = os.fstat(image_fd)
    if not stat.S_ISREG(before.st_mode) or before.st_size < 1:
        raise _ProviderOutputRejected
    if before.st_size > max_output_bytes:
        raise _ProviderOutputRejected

    data = bytearray()
    while len(data) < before.st_size:
        chunk = os.read(image_fd, min(65_536, before.st_size - len(data)))
        if not chunk:
            break
        data.extend(chunk)

    after = os.fstat(image_fd)
    if after.st_size > max_output_bytes:
        raise _ProviderOutputRejected
    stable_fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if any(getattr(before, field) != getattr(after, field) for field in stable_fields):
        raise _ProviderOutputUnavailable
    if len(data) != after.st_size:
        raise _ProviderOutputUnavailable
    return bytes(data)


def _read_confined_image(image_path: Path, allowed_root: Path, max_output_bytes: int) -> bytes:
    if not image_path.is_absolute() or not hasattr(os, "O_NOFOLLOW"):
        raise _ProviderOutputRejected
    try:
        relative_path = image_path.relative_to(allowed_root)
    except ValueError as exc:
        raise _ProviderOutputRejected from exc
    components = relative_path.parts
    if not components or any(component in {"", ".", ".."} for component in components):
        raise _ProviderOutputRejected

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        directory_fd = _open_directory_chain(allowed_root, directory_flags)
        for component in components[:-1]:
            directory_fd = _advance_directory(directory_fd, component, directory_flags)
    except OSError as exc:
        raise _ProviderOutputRejected from exc

    try:
        image_fd = os.open(components[-1], file_flags, dir_fd=directory_fd)
    except OSError as exc:
        _close_fd(directory_fd)
        raise _ProviderOutputRejected from exc
    directory_close_error = _close_fd(directory_fd)
    if directory_close_error is not None:
        _close_fd(image_fd)
        raise _ProviderOutputRejected from directory_close_error

    try:
        data = _read_open_image(image_fd, max_output_bytes)
    except (_ProviderOutputRejected, _ProviderOutputUnavailable):
        _close_fd(image_fd)
        raise
    except OSError as exc:
        _close_fd(image_fd)
        raise _ProviderOutputUnavailable from exc
    image_close_error = _close_fd(image_fd)
    if image_close_error is not None:
        raise _ProviderOutputUnavailable from image_close_error
    return data


def _detect_image(data: bytes) -> str | None:
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg"
    if len(data) >= 12 and data.startswith(WEBP_RIFF) and data[8:12] == WEBP_MAGIC:
        return "image/webp"
    return None


@dataclass(frozen=True)
class ServiceResponse:
    status: int
    body: bytes
    content_type: str


class ImageToolService:
    def __init__(
        self,
        *,
        api_key: str,
        invoke: Callable[[dict[str, str]], str | dict[str, Any]],
        hermes_home: Path,
        max_body_bytes: int = 96 * 1024,
        max_prompt_chars: int = 20_000,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        max_concurrent: int = 1,
        generation_timeout_seconds: float = 600.0,
        allowed_cidrs: tuple[str, ...] = ("127.0.0.0/8", "::1/128"),
    ) -> None:
        if not valid_api_key(api_key):
            raise ValueError("Image tool API key must be a high-entropy printable token")
        if min(max_body_bytes, max_prompt_chars, max_output_bytes, max_concurrent) < 1:
            raise ValueError("Image tool limits must be positive")
        if generation_timeout_seconds <= 0:
            raise ValueError("Image tool generation timeout must be positive")

        profile_root = Path(hermes_home).resolve()
        allowed_root = (profile_root / "cache" / "images").resolve()
        try:
            allowed_root.relative_to(profile_root)
        except ValueError as exc:
            raise ValueError("Image cache must remain inside Hermes profile") from exc

        self.api_key = api_key
        self.invoke = invoke
        self.allowed_root = allowed_root
        self.max_body_bytes = max_body_bytes
        self.max_prompt_chars = max_prompt_chars
        self.max_output_bytes = max_output_bytes
        self.generation_timeout_seconds = generation_timeout_seconds
        self.allowed_networks = tuple(ipaddress.ip_network(value) for value in allowed_cidrs)
        if not self.allowed_networks:
            raise ValueError("At least one source CIDR is required")
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._state_condition = threading.Condition()
        self._active = 0
        self._accepting = True

    @property
    def active(self) -> int:
        with self._state_condition:
            return self._active

    def begin_shutdown(self) -> None:
        with self._state_condition:
            self._accepting = False
            self._state_condition.notify_all()

    def wait_for_idle(self, timeout: float) -> bool:
        if timeout < 0:
            raise ValueError("Drain timeout must not be negative")
        with self._state_condition:
            return self._state_condition.wait_for(lambda: self._active == 0, timeout=timeout)

    def authorized(self, authorization: str) -> bool:
        expected = f"Bearer {self.api_key}"
        return hmac.compare_digest(authorization.encode(), expected.encode())

    def source_allowed(self, address: str) -> bool:
        try:
            source = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(source in network for network in self.allowed_networks)

    def _finish_provider(self) -> None:
        with self._state_condition:
            self._slots.release()
            self._active -= 1
            self._state_condition.notify_all()

    def _invoke_with_deadline(self, args: dict[str, str]) -> tuple[bool, object]:
        completed = threading.Event()
        result: dict[str, object] = {}

        def run() -> None:
            try:
                result["value"] = self.invoke(args)
            except Exception as exc:
                result["error"] = exc
            finally:
                self._finish_provider()
                completed.set()

        worker = threading.Thread(target=run, name="hermes-image-provider", daemon=True)
        try:
            worker.start()
        except Exception:
            self._finish_provider()
            raise
        if not completed.wait(self.generation_timeout_seconds):
            return False, None
        error = result.get("error")
        if isinstance(error, BaseException):
            raise RuntimeError("provider invocation failed") from error
        return True, result.get("value")

    @staticmethod
    def _json(status: int, code: str) -> ServiceResponse:
        body = json.dumps({"error": code}, separators=(",", ":")).encode()
        return ServiceResponse(status, body, "application/json")

    def generate(self, body: bytes) -> ServiceResponse:
        if len(body) > self.max_body_bytes:
            return self._json(413, "request_too_large")
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self._json(400, "invalid_json")
        if not isinstance(payload, dict):
            return self._json(400, "object_required")
        if set(payload) - {"prompt", "aspect_ratio"}:
            return self._json(400, "unsupported_field")

        prompt = payload.get("prompt")
        aspect_ratio = payload.get("aspect_ratio", "landscape")
        if not isinstance(prompt, str) or not prompt.strip():
            return self._json(400, "prompt_required")
        prompt = prompt.strip()
        if len(prompt) > self.max_prompt_chars:
            return self._json(413, "prompt_too_large")
        if not isinstance(aspect_ratio, str) or aspect_ratio not in ALLOWED_ASPECT_RATIOS:
            return self._json(400, "invalid_aspect_ratio")

        with self._state_condition:
            if not self._accepting:
                return self._json(503, "service_stopping")
            if not self._slots.acquire(blocking=False):
                return self._json(429, "generation_busy")
            self._active += 1
        try:
            completed, raw_result = self._invoke_with_deadline(
                {"prompt": prompt, "aspect_ratio": aspect_ratio}
            )
        except Exception:
            return self._json(502, "provider_failed")
        if not completed:
            return self._json(504, "provider_timeout")

        try:
            result = json.loads(raw_result) if isinstance(raw_result, str) else raw_result
        except (json.JSONDecodeError, TypeError):
            return self._json(502, "provider_contract_error")
        if not isinstance(result, dict) or not result.get("success"):
            return self._json(502, "provider_failed")

        image_value = result.get("image")
        if not isinstance(image_value, str) or not image_value:
            return self._json(502, "provider_contract_error")
        image_path = Path(image_value)
        if not image_path.is_absolute():
            return self._json(502, "provider_contract_error")
        try:
            data = _read_confined_image(
                image_path,
                self.allowed_root,
                self.max_output_bytes,
            )
        except _ProviderOutputRejected:
            return self._json(502, "provider_output_rejected")
        except _ProviderOutputUnavailable:
            return self._json(502, "provider_output_unavailable")
        mime_type = _detect_image(data)
        if mime_type is None:
            return self._json(502, "provider_output_rejected")
        return ServiceResponse(200, data, mime_type)


class _ImageToolRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HermesImageToolAPI"
    sys_version = ""

    @property
    def service(self) -> ImageToolService:
        return self.server.image_tool_service  # type: ignore[attr-defined,no-any-return]

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args
        return

    def _send(self, response: ServiceResponse) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(response.body)

    def _error(self, status: int, code: str) -> None:
        self._send(ImageToolService._json(status, code))

    def _authorized(self) -> bool:
        if self.service.authorized(self.headers.get("Authorization", "")):
            return True
        self._error(401, "unauthorized")
        return False

    def _source_allowed(self) -> bool:
        if self.service.source_allowed(str(self.client_address[0])):
            return True
        self._error(403, "source_forbidden")
        return False

    def handle_expect_100(self) -> bool:
        if not self._source_allowed():
            return False
        if not self._authorized():
            return False
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or int(length) > self.service.max_body_bytes:
            self._error(413, "request_too_large")
            return False
        self.send_response_only(HTTPStatus.CONTINUE)
        self.end_headers()
        return True

    def do_GET(self) -> None:
        if not self._source_allowed():
            return
        if self.path != "/healthz":
            self._error(404, "not_found")
            return
        body = json.dumps(
            {"status": "ok", "active": self.service.active},
            separators=(",", ":"),
        ).encode()
        self._send(ServiceResponse(200, body, "application/json"))

    def do_POST(self) -> None:
        if not self._source_allowed():
            return
        if self.path != "/v1/image-generate":
            self._error(404, "not_found")
            return
        if not self._authorized():
            return
        content_type = self.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            self._error(415, "json_required")
            return
        if self.headers.get("Transfer-Encoding"):
            self._error(411, "content_length_required")
            return
        length_value = self.headers.get("Content-Length", "")
        if not length_value.isdecimal():
            self._error(411, "content_length_required")
            return
        length = int(length_value)
        if length > self.service.max_body_bytes:
            self._error(413, "request_too_large")
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self._error(400, "incomplete_body")
            return
        self._send(self.service.generate(body))

    def do_PUT(self) -> None:
        self._error(405, "method_not_allowed")

    do_DELETE = do_PUT
    do_PATCH = do_PUT


class ImageToolHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        server_address: tuple[str, int],
        service: ImageToolService,
        *,
        max_http_connections: int = DEFAULT_MAX_HTTP_CONNECTIONS,
        client_read_timeout_seconds: float = DEFAULT_CLIENT_READ_TIMEOUT_SECONDS,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        if max_http_connections < 1 or client_read_timeout_seconds <= 0:
            raise ValueError("HTTP connection limits must be positive")
        self.image_tool_service = service
        self.client_read_timeout_seconds = client_read_timeout_seconds
        self.tls_context = tls_context
        self._http_slots = threading.BoundedSemaphore(max_http_connections)
        self._http_state = threading.Condition()
        self._active_http_connections = 0
        super().__init__(server_address, _ImageToolRequestHandler)

    @property
    def active_http_connections(self) -> int:
        with self._http_state:
            return self._active_http_connections

    def get_request(self) -> tuple[Any, Any]:
        request, client_address = super().get_request()
        request.settimeout(self.client_read_timeout_seconds)
        return request, client_address

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._http_slots.acquire(blocking=False):
            if self.tls_context is None:
                body = b'{"error":"server_busy"}'
                response = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Connection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                with suppress(OSError):
                    request.sendall(response)
            self.shutdown_request(request)
            return
        with self._http_state:
            self._active_http_connections += 1
        try:
            super().process_request(request, client_address)
        except Exception:
            self._release_http_slot()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            if self.tls_context is not None:
                try:
                    request = self.tls_context.wrap_socket(request, server_side=True)
                    request.settimeout(self.client_read_timeout_seconds)
                except Exception:
                    self.shutdown_request(request)
                    return
            super().process_request_thread(request, client_address)
        finally:
            self._release_http_slot()

    def _release_http_slot(self) -> None:
        with self._http_state:
            self._active_http_connections -= 1
            self._http_state.notify_all()
        self._http_slots.release()


def create_image_tool_server(
    *,
    host: str,
    port: int,
    api_key: str,
    invoke: Callable[[dict[str, str]], str | dict[str, Any]],
    hermes_home: Path,
    max_body_bytes: int = 96 * 1024,
    max_prompt_chars: int = 20_000,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    max_concurrent: int = 1,
    max_http_connections: int = DEFAULT_MAX_HTTP_CONNECTIONS,
    client_read_timeout_seconds: float = DEFAULT_CLIENT_READ_TIMEOUT_SECONDS,
    generation_timeout_seconds: float = 600.0,
    allowed_cidrs: tuple[str, ...] = ("127.0.0.0/8", "::1/128"),
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
) -> ImageToolHTTPServer:
    if bool(tls_cert) != bool(tls_key):
        raise ValueError("TLS certificate and key must be configured together")
    service = ImageToolService(
        api_key=api_key,
        invoke=invoke,
        hermes_home=hermes_home,
        max_body_bytes=max_body_bytes,
        max_prompt_chars=max_prompt_chars,
        max_output_bytes=max_output_bytes,
        max_concurrent=max_concurrent,
        generation_timeout_seconds=generation_timeout_seconds,
        allowed_cidrs=allowed_cidrs,
    )
    tls_context = None
    if tls_cert is not None and tls_key is not None:
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_context.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))

    server = ImageToolHTTPServer(
        (host, port),
        service,
        max_http_connections=max_http_connections,
        client_read_timeout_seconds=client_read_timeout_seconds,
        tls_context=tls_context,
    )
    return server
