from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import pytest

from image_tool_api.service import (
    PNG_MAGIC,
    ImageToolHTTPServer,
    ImageToolService,
    _ProviderOutputRejected,
    _read_confined_image,
    create_image_tool_server,
)

API_KEY = "smoke_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef"


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict[str, str]:
        return json.loads(self.body)


@contextmanager
def running_server(
    tmp_path: Path,
    invoke,
    **kwargs,
):
    server = create_image_tool_server(
        host="127.0.0.1",
        port=0,
        api_key=API_KEY,
        invoke=invoke,
        hermes_home=tmp_path,
        **kwargs,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=False)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def request(
    server: ImageToolHTTPServer,
    *,
    body: bytes,
    authorization: str | None = API_KEY,
    content_type: str = "application/json",
) -> HttpResult:
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    headers = {"Content-Type": content_type}
    if authorization is not None:
        headers["Authorization"] = f"Bearer {authorization}"
    connection = http.client.HTTPConnection(host, port, timeout=2)
    try:
        connection.request("POST", "/v1/image-generate", body=body, headers=headers)
        response = connection.getresponse()
        return HttpResult(
            response.status,
            {key: value for key, value in response.getheaders()},
            response.read(),
        )
    finally:
        connection.close()


def json_request(
    server: ImageToolHTTPServer,
    payload: dict[str, object],
    *,
    authorization: str | None = API_KEY,
) -> HttpResult:
    return request(
        server,
        body=json.dumps(payload, ensure_ascii=False).encode(),
        authorization=authorization,
    )


def test_confined_reader_rejects_final_component_symlink_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "cache" / "images"
    allowed_root.mkdir(parents=True)
    image_path = allowed_root / "result.png"
    image_path.write_bytes(PNG_MAGIC + b"original")
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG_MAGIC + b"substituted")
    real_open = os.open
    swapped = False

    def racing_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if path == image_path.name and dir_fd is not None and not swapped:
            swapped = True
            image_path.unlink()
            image_path.symlink_to(outside)
        if dir_fd is None:
            return real_open(path, flags, mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", racing_open)

    with pytest.raises(_ProviderOutputRejected):
        _read_confined_image(image_path, allowed_root, 1024)


def test_service_rejects_cache_root_symlink_outside_profile(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "images").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="remain inside Hermes profile"):
        ImageToolService(
            api_key=API_KEY,
            invoke=lambda _args: '{"success":false}',
            hermes_home=tmp_path,
        )


def test_confined_reader_rejects_cache_ancestor_symlink_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_root = tmp_path / "cache"
    allowed_root = cache_root / "images"
    allowed_root.mkdir(parents=True)
    image_path = allowed_root / "result.png"
    image_path.write_bytes(PNG_MAGIC + b"original")
    redirected_cache = tmp_path / "redirected-cache"
    redirected_images = redirected_cache / "images"
    redirected_images.mkdir(parents=True)
    (redirected_images / image_path.name).write_bytes(PNG_MAGIC + b"substituted")
    real_open = os.open
    swapped = False

    def racing_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if (path == allowed_root or (path == "cache" and dir_fd is not None)) and not swapped:
            swapped = True
            original_cache = tmp_path / "original-cache"
            cache_root.rename(original_cache)
            cache_root.symlink_to(redirected_cache, target_is_directory=True)
        if dir_fd is None:
            return real_open(path, flags, mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", racing_open)

    with pytest.raises(_ProviderOutputRejected):
        _read_confined_image(image_path, allowed_root, 1024)


def test_confined_reader_rejects_growth_after_initial_fstat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "cache" / "images"
    allowed_root.mkdir(parents=True)
    image_path = allowed_root / "result.png"
    image_path.write_bytes(PNG_MAGIC + b"small")
    real_fstat = os.fstat
    real_read = os.read
    grown = False
    requested_read_bytes: list[int] = []

    def racing_fstat(fd: int):
        nonlocal grown
        result = real_fstat(fd)
        if stat.S_ISREG(result.st_mode) and not grown:
            grown = True
            with image_path.open("ab") as output:
                output.write(b"x" * 2048)
        return result

    def tracking_read(fd: int, length: int) -> bytes:
        requested_read_bytes.append(length)
        return real_read(fd, length)

    monkeypatch.setattr(os, "fstat", racing_fstat)
    monkeypatch.setattr(os, "read", tracking_read)

    with pytest.raises(_ProviderOutputRejected):
        _read_confined_image(image_path, allowed_root, 1024)
    assert sum(requested_read_bytes) <= 1024


def test_confined_reader_bounds_exact_limit_read_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "cache" / "images"
    allowed_root.mkdir(parents=True)
    image_path = allowed_root / "result.png"
    image_data = PNG_MAGIC + b"x" * (1024 - len(PNG_MAGIC))
    image_path.write_bytes(image_data)
    real_read = os.read
    requested_read_bytes: list[int] = []

    def tracking_read(fd: int, length: int) -> bytes:
        requested_read_bytes.append(length)
        return real_read(fd, length)

    monkeypatch.setattr(os, "read", tracking_read)

    assert _read_confined_image(image_path, allowed_root, 1024) == image_data
    assert sum(requested_read_bytes) <= 1024


def test_confined_reader_closes_image_if_directory_close_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "cache" / "images"
    allowed_root.mkdir(parents=True)
    image_path = allowed_root / "result.png"
    image_path.write_bytes(PNG_MAGIC + b"image")
    real_open = os.open
    real_close = os.close
    final_fd: int | None = None
    failed = False
    close_attempts: list[int] = []

    def tracking_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal final_fd
        if dir_fd is None:
            fd = real_open(path, flags, mode)
        else:
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == image_path.name and dir_fd is not None:
            final_fd = fd
        return fd

    def flaky_close(fd: int) -> None:
        nonlocal failed
        close_attempts.append(fd)
        if final_fd is not None and fd != final_fd and not failed:
            failed = True
            real_close(fd)
            raise OSError("simulated directory close failure")
        real_close(fd)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", flaky_close)

    with pytest.raises(_ProviderOutputRejected):
        _read_confined_image(image_path, allowed_root, 1024)
    assert final_fd is not None
    assert final_fd in close_attempts


def test_directory_chain_closes_new_descriptor_if_predecessor_close_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "cache" / "images"
    allowed_root.mkdir(parents=True)
    image_path = allowed_root / "result.png"
    image_path.write_bytes(PNG_MAGIC + b"image")
    real_open = os.open
    real_close = os.close
    opened: list[int] = []
    closed: list[int] = []
    successfully_closed: set[int] = set()
    failed = False

    def tracking_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is None:
            fd = real_open(path, flags, mode)
        else:
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
        opened.append(fd)
        return fd

    def flaky_close(fd: int) -> None:
        nonlocal failed
        closed.append(fd)
        if not failed and len(opened) >= 2 and fd == opened[-2]:
            failed = True
            real_close(fd)
            successfully_closed.add(fd)
            raise OSError("simulated predecessor close failure")
        real_close(fd)
        successfully_closed.add(fd)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", flaky_close)

    try:
        with pytest.raises(_ProviderOutputRejected):
            _read_confined_image(image_path, allowed_root, 1024)
        assert opened[-1] in closed
    finally:
        for fd in opened:
            if fd not in successfully_closed:
                with suppress(OSError):
                    real_close(fd)


def test_confined_reader_rejects_non_regular_output(tmp_path: Path) -> None:
    allowed_root = tmp_path / "cache" / "images"
    directory_path = allowed_root / "not-an-image"
    directory_path.mkdir(parents=True)

    with pytest.raises(_ProviderOutputRejected):
        _read_confined_image(directory_path, allowed_root, 1024)


def test_confined_reader_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    allowed_root = tmp_path / "cache" / "images"
    allowed_root.mkdir(parents=True)
    fifo_path = allowed_root / "provider-output"
    os.mkfifo(fifo_path)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_read_confined_image, fifo_path, allowed_root, 1024)
        try:
            future.result(timeout=0.5)
        except _ProviderOutputRejected:
            return
        except FutureTimeoutError:
            writer_fd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
            os.close(writer_fd)
            with pytest.raises(_ProviderOutputRejected):
                future.result(timeout=1)
            pytest.fail("confined reader blocked while opening a FIFO")
        pytest.fail("confined reader accepted a FIFO")


def test_generate_returns_confined_provider_image(tmp_path: Path) -> None:
    image_path = tmp_path / "cache" / "images" / "result.png"
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(PNG_MAGIC + b"image-result")
    calls: list[dict[str, str]] = []

    def invoke(args: dict[str, str]) -> str:
        calls.append(args)
        return json.dumps({"success": True, "image": str(image_path)})

    with running_server(tmp_path, invoke) as server:
        response = json_request(
            server,
            {
                "prompt": "A red fox reading beside a fireplace",
                "aspect_ratio": "landscape",
            },
        )

    assert response.status == 200
    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.body == image_path.read_bytes()
    assert calls == [
        {
            "prompt": "A red fox reading beside a fireplace",
            "aspect_ratio": "landscape",
        }
    ]


def test_generate_rejects_unauthorized_headers_before_reading_body(tmp_path: Path) -> None:
    calls = 0

    def invoke(_args: dict[str, str]) -> str:
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not be called")

    with running_server(tmp_path, invoke) as server:
        host = str(server.server_address[0])
        port = int(server.server_address[1])
        with socket.create_connection((host, port), timeout=2) as connection:
            connection.settimeout(2)
            connection.sendall(
                b"POST /v1/image-generate HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 1000\r\n"
                b"Connection: close\r\n\r\n"
            )
            response = connection.recv(4096)

    assert b" 401 " in response
    assert calls == 0


def test_generate_rejects_provider_path_outside_hermes_image_cache(tmp_path: Path) -> None:
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG_MAGIC + b"not-servable")

    def invoke(_args: dict[str, str]) -> str:
        return json.dumps({"success": True, "image": str(outside)})

    with running_server(tmp_path, invoke) as server:
        response = json_request(
            server,
            {"prompt": "outside", "aspect_ratio": "square"},
        )

    assert response.status == 502
    assert response.json() == {"error": "provider_output_rejected"}


def test_generate_rejects_spoofed_image_bytes(tmp_path: Path) -> None:
    spoofed = tmp_path / "cache" / "images" / "spoofed.png"
    spoofed.parent.mkdir(parents=True)
    spoofed.write_bytes(b"not actually an image")

    def invoke(_args: dict[str, str]) -> str:
        return json.dumps({"success": True, "image": str(spoofed)})

    with running_server(tmp_path, invoke) as server:
        response = json_request(
            server,
            {"prompt": "spoof", "aspect_ratio": "portrait"},
        )

    assert response.status == 502
    assert response.json() == {"error": "provider_output_rejected"}


def test_generate_redacts_provider_error_text(tmp_path: Path) -> None:
    def invoke(_args: dict[str, str]) -> str:
        return json.dumps(
            {
                "success": False,
                "error": "sensitive provider response must not cross boundary",
            }
        )

    with running_server(tmp_path, invoke) as server:
        response = json_request(
            server,
            {"prompt": "provider failure", "aspect_ratio": "landscape"},
        )

    assert response.status == 502
    assert response.json() == {"error": "provider_failed"}
    assert b"sensitive" not in response.body


def test_generate_rejects_invalid_aspect_before_invocation(tmp_path: Path) -> None:
    calls = 0

    def invoke(_args: dict[str, str]) -> str:
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not be called")

    with running_server(tmp_path, invoke) as server:
        response = json_request(
            server,
            {"prompt": "bad aspect", "aspect_ratio": "21:9"},
        )

    assert response.status == 400
    assert response.json() == {"error": "invalid_aspect_ratio"}
    assert calls == 0


def test_generate_enforces_http_body_limit(tmp_path: Path) -> None:
    def invoke(_args: dict[str, str]) -> str:
        raise AssertionError("provider must not be called")

    with running_server(tmp_path, invoke, max_body_bytes=128) as server:
        response = json_request(
            server,
            {"prompt": "x" * 200, "aspect_ratio": "square"},
        )

    assert response.status == 413
    assert response.json() == {"error": "request_too_large"}


def test_generate_accepts_maximum_unicode_prompt(tmp_path: Path) -> None:
    image_path = tmp_path / "cache" / "images" / "result.png"
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(PNG_MAGIC + b"image-result")

    def invoke(_args: dict[str, str]) -> str:
        return json.dumps({"success": True, "image": str(image_path)})

    with running_server(tmp_path, invoke) as server:
        response = json_request(
            server,
            {"prompt": "🦊" * 20_000, "aspect_ratio": "square"},
        )

    assert response.status == 200, response.body


def test_generate_rejects_concurrent_provider_work(tmp_path: Path) -> None:
    image_path = tmp_path / "cache" / "images" / "result.png"
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(PNG_MAGIC + b"image-result")
    started = threading.Event()
    release = threading.Event()

    def invoke(_args: dict[str, str]) -> str:
        started.set()
        assert release.wait(timeout=2)
        return json.dumps({"success": True, "image": str(image_path)})

    with (
        running_server(tmp_path, invoke, max_concurrent=1) as server,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        first = executor.submit(
            json_request,
            server,
            {"prompt": "first", "aspect_ratio": "square"},
        )
        try:
            assert started.wait(timeout=1)
            busy = json_request(
                server,
                {"prompt": "second", "aspect_ratio": "square"},
            )
            assert busy.status == 429
            assert busy.json() == {"error": "generation_busy"}
        finally:
            release.set()
        assert first.result(timeout=2).status == 200


def test_provider_timeout_retains_capacity_until_worker_drains(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()

    def invoke(_args: dict[str, str]) -> str:
        started.set()
        release.wait(timeout=2)
        return '{"success":false}'

    service = ImageToolService(
        api_key=API_KEY,
        invoke=invoke,
        hermes_home=tmp_path,
        generation_timeout_seconds=0.01,
    )
    body = json.dumps({"prompt": "slow", "aspect_ratio": "square"}).encode()

    response = service.generate(body)
    assert response.status == 504
    assert started.is_set()
    assert service.active == 1
    assert service.generate(body).status == 429
    assert service.wait_for_idle(timeout=0.01) is False

    release.set()
    assert service.wait_for_idle(timeout=1) is True
    assert service.active == 0


def test_http_admission_is_bounded_and_stalled_headers_expire(tmp_path: Path) -> None:
    with running_server(
        tmp_path,
        lambda _args: '{"success":false}',
        max_http_connections=1,
        client_read_timeout_seconds=0.1,
    ) as server:
        host = str(server.server_address[0])
        port = int(server.server_address[1])
        with socket.create_connection((host, port), timeout=2) as stalled:
            stalled.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n")
            deadline = time.monotonic() + 1
            while server.active_http_connections != 1 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert server.active_http_connections == 1

            with socket.create_connection((host, port), timeout=2) as rejected:
                rejected.settimeout(1)
                rejected.sendall(
                    b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                )
                assert b" 503 " in rejected.recv(4096)

            deadline = time.monotonic() + 1
            while server.active_http_connections and time.monotonic() < deadline:
                time.sleep(0.005)
            assert server.active_http_connections == 0

        connection = http.client.HTTPConnection(host, port, timeout=2)
        try:
            connection.request("GET", "/healthz")
            assert connection.getresponse().status == 200
        finally:
            connection.close()


def test_create_server_wraps_listener_with_tls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    certificate = tmp_path / "server.crt"
    private_key = tmp_path / "server.key"
    certificate.write_text("certificate")
    private_key.write_text("private key")
    calls: list[tuple[object, ...]] = []

    class FakeSocket:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, value: float) -> None:
            self.timeouts.append(value)

    accepted = FakeSocket()

    class FakeContext:
        minimum_version = None

        def load_cert_chain(self, *, certfile: str, keyfile: str) -> None:
            calls.append(("load", certfile, keyfile))

        def wrap_socket(self, sock, *, server_side: bool):
            calls.append(("wrap", server_side))
            return sock

    fake_context = FakeContext()
    monkeypatch.setattr(ssl, "SSLContext", lambda protocol: fake_context)
    monkeypatch.setattr(
        "http.server.ThreadingHTTPServer.get_request",
        lambda _server: (accepted, ("127.0.0.1", 12345)),
    )
    server = create_image_tool_server(
        host="127.0.0.1",
        port=0,
        api_key=API_KEY,
        invoke=lambda _args: '{"success":false}',
        hermes_home=tmp_path,
        tls_cert=certificate,
        tls_key=private_key,
    )
    try:
        assert fake_context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert calls == [
            ("load", str(certificate), str(private_key)),
        ]
        request_socket, _address = server.get_request()
        assert request_socket is accepted
        assert accepted.timeouts == [15.0]
        assert calls == [("load", str(certificate), str(private_key))]
    finally:
        server.server_close()


def test_tls_handshake_runs_inside_bounded_request_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    certificate = tmp_path / "server.crt"
    private_key = tmp_path / "server.key"
    certificate.write_text("certificate")
    private_key.write_text("private key")
    handshake_started = threading.Event()
    release_handshake = threading.Event()
    request_completed = threading.Event()
    wrapped: list[object] = []

    class FakeSocket:
        def __init__(self) -> None:
            self.closed = False

        def sendall(self, _body: bytes) -> None:
            pass

        def shutdown(self, _how: int) -> None:
            pass

        def close(self) -> None:
            self.closed = True

        def settimeout(self, _value: float) -> None:
            pass

    first = FakeSocket()
    rejected = FakeSocket()

    class FakeContext:
        minimum_version = None

        def load_cert_chain(self, *, certfile: str, keyfile: str) -> None:
            pass

        def wrap_socket(self, sock, *, server_side: bool):
            assert server_side is True
            wrapped.append(sock)
            handshake_started.set()
            assert release_handshake.wait(timeout=2)
            return sock

    monkeypatch.setattr(ssl, "SSLContext", lambda _protocol: FakeContext())
    monkeypatch.setattr(
        "http.server.ThreadingHTTPServer.process_request_thread",
        lambda _server, _request, _address: request_completed.set(),
    )
    server = create_image_tool_server(
        host="127.0.0.1",
        port=0,
        api_key=API_KEY,
        invoke=lambda _args: '{"success":false}',
        hermes_home=tmp_path,
        max_http_connections=1,
        tls_cert=certificate,
        tls_key=private_key,
    )
    try:
        server.process_request(first, ("127.0.0.1", 12345))
        assert handshake_started.wait(timeout=1)
        assert server.active_http_connections == 1

        server.process_request(rejected, ("127.0.0.1", 12346))
        assert rejected.closed is True
        assert wrapped == [first]
    finally:
        release_handshake.set()
        assert request_completed.wait(timeout=1)
        deadline = time.monotonic() + 1
        while server.active_http_connections and time.monotonic() < deadline:
            time.sleep(0.01)
        server.server_close()

    assert server.active_http_connections == 0


def test_create_server_rejects_one_sided_tls_configuration(tmp_path: Path) -> None:
    certificate = tmp_path / "server.crt"
    certificate.write_text("certificate")

    with pytest.raises(ValueError, match="configured together"):
        create_image_tool_server(
            host="127.0.0.1",
            port=0,
            api_key=API_KEY,
            invoke=lambda _args: '{"success":false}',
            hermes_home=tmp_path,
            tls_cert=certificate,
            tls_key=None,
        )


def test_server_rejects_source_outside_allowlist(tmp_path: Path) -> None:
    with running_server(
        tmp_path,
        lambda _args: '{"success":false}',
        allowed_cidrs=("192.168.8.82/32",),
    ) as server:
        response = json_request(server, {"prompt": "blocked", "aspect_ratio": "square"})

    assert response.status == 403
    assert response.json() == {"error": "source_forbidden"}


def test_expect_continue_checks_source_before_bearer(tmp_path: Path) -> None:
    calls = 0

    def invoke(_args: dict[str, str]) -> str:
        nonlocal calls
        calls += 1
        return '{"success":false}'

    with running_server(
        tmp_path,
        invoke,
        allowed_cidrs=("192.168.8.82/32",),
    ) as server:
        host = str(server.server_address[0])
        port = int(server.server_address[1])
        with socket.create_connection((host, port), timeout=2) as connection:
            connection.sendall(
                b"POST /v1/image-generate HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Expect: 100-continue\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 1024\r\n"
                b"Connection: close\r\n\r\n"
            )
            response = connection.recv(4096)

    assert b" 403 " in response
    assert calls == 0


def test_provider_deadline_keeps_capacity_reserved_until_provider_finishes(
    tmp_path: Path,
) -> None:
    release = threading.Event()

    def invoke(_args: dict[str, str]) -> str:
        release.wait(timeout=2)
        return '{"success":false}'

    with running_server(
        tmp_path,
        invoke,
        generation_timeout_seconds=0.05,
    ) as server:
        timed_out = json_request(server, {"prompt": "slow", "aspect_ratio": "square"})
        assert timed_out.status == 504
        assert timed_out.json() == {"error": "provider_timeout"}
        assert server.image_tool_service.active == 1
        busy = json_request(server, {"prompt": "second", "aspect_ratio": "square"})
        assert busy.status == 429
        release.set()
        deadline = time.monotonic() + 1
        while server.image_tool_service.active and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.image_tool_service.active == 0


def test_server_rejects_trivially_low_diversity_bearer(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="high-entropy"):
        create_image_tool_server(
            host="127.0.0.1",
            port=0,
            api_key="x" * 64,
            invoke=lambda _args: '{"success":false}',
            hermes_home=tmp_path,
        )
