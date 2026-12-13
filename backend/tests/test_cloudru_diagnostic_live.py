import asyncio
import hashlib
import json
import multiprocessing
import os
import select
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, time

import httpx2
import pytest
from test_cloudru_diagnostic import PRIVATE, SECRET, SHA, Handler, answer

from app import cloudru_diagnostic_live as live
from app import logistics_agent_storage_posix as storage
from app.cloudru_diagnostic import BLOCKED, REQUEST
from app.logistics_agent_cloudru import ENDPOINT, DiagnosticTransport
from app.logistics_agent_model import ModelUnavailable

PERMIT = "e513ec72-3e35-49e7-bf59-47d5ba295ec4"
BODY = "d5b65167930f223234cd0549aa235a37eb390601dd7fcfeb1cb23c6b92716444"
Reports = dict[str, dict[str, object]]


def invoke(handler: Handler) -> str:
    return asyncio.run(
        live.run(code_sha=SHA, permit=PERMIT, mock=httpx2.MockTransport(handler))
    )


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> Reports:
    records: Reports = {}

    @contextmanager
    def files(sha: str, permit: str) -> Iterator[tuple[int, str, int]]:
        if records:
            raise PermissionError
        yield 1, SECRET, int(time()) + 120

    def save(fd: int, name: str, record: dict[str, object]) -> None:
        assert name not in records
        records[name] = record.copy()

    monkeypatch.setattr(live, "_files", files)
    monkeypatch.setattr(live, "_save", save)
    return records


def test_single_request(reports: Reports, capsys: pytest.CaptureFixture[str]) -> None:
    seen = []

    def send(req: httpx2.Request) -> httpx2.Response:
        assert reports["spent.jsonl"]["category"] == "SPENT"
        assert (
            req.method == "POST"
            and str(req.url)
            == "https://foundation-models.api.cloud.ru/v1/chat/completions"
        )
        assert req.headers["authorization"] == "Bearer " + SECRET
        assert "idempotency-key" not in req.headers and "cookie" not in req.headers
        assert (
            len(req.content) == 750 and hashlib.sha256(req.content).hexdigest() == BODY
        )
        data = json.loads(req.content)
        assert data["model"] == "ai-sage/GigaChat3-10B-A1.8B"
        assert (
            not data["stream"]
            and not data["parallel_tool_calls"]
            and data["max_completion_tokens"] == 128
        )
        assert [tool["function"]["name"] for tool in data["tools"]] == ["get_order"]
        assert all(value.encode() not in req.content for value in (SECRET, PERMIT, SHA))
        seen.append(1)
        return answer()

    assert invoke(send) == "PROPOSAL_VALID"
    report = reports["result.jsonl"]
    assert report["permit_id"] == PERMIT and report["mode"] == "mock"
    assert report["input_tokens"] == 1099 and report["output_tokens"] == 24
    assert report["response_sha256"] == hashlib.sha256(PRIVATE.encode()).hexdigest()
    assert report["reserve"] == "HELD_FULL"
    assert invoke(send) == BLOCKED and seen == [1]
    assert SECRET not in str(reports) and PRIVATE not in str(reports)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("model", "UNKNOWN"),
        ("tool", "REJECTED"),
        ("args", "REJECTED"),
        ("batch", "REJECTED"),
        ("usage", "UNKNOWN_USAGE"),
        ("timeout", "TIMEOUT"),
        ("disconnect", "UNKNOWN"),
        ("large", "UNKNOWN"),
        ("307", "UNKNOWN"),
        ("401", "CLOUD_HTTP_401"),
        ("403", "CLOUD_HTTP_403"),
        ("429", "CLOUD_HTTP_429"),
        ("500", "CLOUD_HTTP_500"),
        ("503", "CLOUD_HTTP_503"),
    ],
)
def test_negative(
    case: str, expected: str, reports: Reports, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []

    def send(req: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if case.isdigit():
            return httpx2.Response(
                int(case),
                text=SECRET,
                headers={"location": "https://other.invalid/" + PRIVATE},
            )
        if case == "timeout":
            raise httpx2.ReadTimeout(SECRET)
        if case == "disconnect":
            raise httpx2.ReadError(PRIVATE)
        if case == "large":
            return httpx2.Response(200, content=b" " * 65537)
        if case == "tool":
            return httpx2.Response(
                200, content=answer().content.replace(b"get_order", b"create_case")
            )
        return answer(case)

    assert invoke(send) == expected
    saved = json.dumps(reports)
    assert invoke(send) == BLOCKED and calls == [1]
    assert (
        json.dumps(reports) == saved
        and reports["result.jsonl"]["reserve"] == "HELD_FULL"
    )
    assert SECRET not in saved and PRIVATE not in saved
    assert capsys.readouterr() == ("", "")


def test_deadline(reports: Reports, monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter([0, 0, 1, 31, 31])
    monkeypatch.setattr(live, "monotonic", lambda: next(times))
    assert invoke(lambda _: pytest.fail("expired")) == "TIMEOUT"
    assert reports["result.jsonl"]["reserve"] == "HELD_FULL"


def test_model_pin(reports: Reports, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "MODEL_ID", "openai/gpt-oss-120b")
    assert invoke(lambda _: pytest.fail("fallback")) == BLOCKED
    assert not reports


def test_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    options: list[dict[str, object]] = []

    def transport(**kwargs: object) -> httpx2.MockTransport:
        options.append(kwargs)
        return httpx2.MockTransport(lambda _: pytest.fail("forbidden request"))

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", transport)
    tunnel = DiagnosticTransport(0, BODY, None)
    assert options == [
        dict(
            uds="/run/kt4-cloud-live/egress.sock",
            retries=0,
            verify=True,
            trust_env=False,
            http2=False,
        )
    ]
    from app.logistics_agent_cloudru import _payload

    for url, err in (
        ("https://other.invalid/", ModelUnavailable),
        (ENDPOINT, TimeoutError),
    ):
        request = httpx2.Request("POST", url, content=_payload(REQUEST))
        with pytest.raises(err):
            asyncio.run(tunnel.handle_async_request(request))


def test_tls_boundary(monkeypatch: pytest.MonkeyPatch, reports: Reports) -> None:
    import ssl

    events: list[str] = []

    class NoWire:
        async def start_tls(
            self, ssl_context: ssl.SSLContext, server_hostname: str, **kwargs: object
        ) -> None:
            assert (
                ssl_context.check_hostname
                and ssl_context.verify_mode == ssl.CERT_REQUIRED
            )
            events.append(server_hostname)
            raise ssl.SSLCertVerificationError("synthetic failure")

    async def connect(backend: object, path: str, **kwargs: object) -> NoWire:
        events.append(path)
        return NoWire()

    async def deny(*args: object, **kwargs: object) -> None:
        pytest.fail("direct TCP")

    monkeypatch.setattr("httpcore2._backends.auto.AutoBackend.connect_tcp", deny)
    monkeypatch.setattr(
        "httpcore2._backends.auto.AutoBackend.connect_unix_socket", connect
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    assert asyncio.run(live.run(code_sha=SHA, permit=PERMIT)) == "UNKNOWN"
    assert asyncio.run(live.run(code_sha=SHA, permit=PERMIT)) == BLOCKED
    assert events == [
        "/run/kt4-cloud-live/egress.sock",
        "foundation-models.api.cloud.ru",
    ]
    assert reports["result.jsonl"]["reserve"] == "HELD_FULL"


def configure(root: Path, patch: pytest.MonkeyPatch) -> None:
    if sys.platform != "linux":
        raise RuntimeError
    patch.setattr(live, "CONTROL", root / "control")
    patch.setattr(live, "STATE", root / "state")
    patch.setattr(live, "OWNER", (os.geteuid(), os.getegid()))
    # CI filesystems vary. Exercise the real descriptor checks, lock and fsync.
    patch.setattr(storage, "_local_filesystem", lambda fd, path: None)
    patch.setattr(live, "_ext4", lambda fd: None)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if sys.platform != "linux":
        pytest.skip("Linux directory handles and flock required")
    configure(tmp_path, monkeypatch)
    live.STATE.mkdir(0o700)
    live.CONTROL.mkdir(0o700)
    for name, data in (
        ("service.key", (SECRET + "\n").encode()),
        ("live.allow", live._approval(SHA, PERMIT, int(time()) + 150)),
    ):
        path = live.CONTROL / name
        path.write_bytes(data)
        path.chmod(0o600)
    return tmp_path


@pytest.mark.parametrize(
    "case",
    [
        "symlink",
        "hardlink",
        "directory",
        "key",
        "mode",
        "expired",
        "permit",
        "sha",
        "fsync",
    ],
)
def test_denied(root: Path, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    key = live.CONTROL / "service.key"
    permit = live.CONTROL / "live.allow"
    if case == "symlink":
        key.symlink_to(key.rename(root / "secret"))
    elif case == "hardlink":
        (root / "link").hardlink_to(key)
    elif case == "directory":
        live.STATE.symlink_to(live.STATE.rename(root / "state2"))
    elif case == "key":
        key.chmod(0o640)
    elif case == "mode":
        live.STATE.chmod(0o755)
    elif case == "expired":
        permit.write_bytes(live._approval(SHA, PERMIT, int(time()) - 1))
    elif case == "sha":
        permit.write_bytes(live._approval("b" * 40, PERMIT, int(time()) + 100))
    elif case == "permit":
        permit.write_bytes(b"OFFLINE")
    else:

        def fail(fd: int) -> None:
            raise OSError

        monkeypatch.setattr(os, "fsync", fail)
    assert invoke(lambda _: pytest.fail("unexpected request")) == (
        "UNKNOWN" if case == "fsync" else BLOCKED
    )
    assert invoke(lambda _: pytest.fail("replay")) == BLOCKED


def child(root: Path, phase: str) -> None:
    patch = pytest.MonkeyPatch()
    configure(root, patch)

    def audit(event: str, args: tuple[object, ...]) -> None:
        if event in {"socket.connect", "socket.getaddrinfo", "sqlite3.connect"} or (
            event == "open"
            and any(
                s in str(args[0]) for s in ("kt4-operator", "sqlite", "docker.sock")
            )
        ):
            os._exit(5)

    sys.addaudithook(audit)
    if phase == "busy":
        assert invoke(lambda _: pytest.fail("race")) == BLOCKED
        return
    save = live._save

    def interrupt(fd: int, name: str, record: dict[str, object]) -> None:
        if phase == "before":
            os._exit(42)
        save(fd, name, record)
        if phase == "spent":
            os._exit(42)

    patch.setattr(live, "_save", interrupt)

    def send(request: httpx2.Request) -> httpx2.Response:
        assert (live.STATE / "spent.jsonl").exists()
        (root / "sent").touch(exist_ok=False)
        os._exit(42)

    invoke(send)
    pytest.fail("crash missed")


def spawn(root: Path, phase: str, expected: int) -> None:
    p = multiprocessing.get_context("spawn").Process(target=child, args=(root, phase))
    p.start()
    try:
        p.join(12)
        assert p.exitcode == expected
    finally:
        if p.is_alive():
            p.kill()
            p.join(5)
        p.close()


@pytest.mark.parametrize("phase", ["before", "spent", "sent"])
def test_crash(root: Path, phase: str) -> None:
    spawn(root, phase, 42)
    assert (root / "sent").exists() == (phase == "sent")
    assert not (live.STATE / "result.jsonl").exists()
    if phase == "before":
        assert invoke(lambda _: answer()) == "PROPOSAL_VALID"
    else:
        assert invoke(lambda _: pytest.fail("replay")) == BLOCKED


def test_process_lock(root: Path) -> None:
    with live._files(SHA, PERMIT):
        spawn(root, "busy", 0)
    assert invoke(lambda _: answer()) == "PROPOSAL_VALID"
    original = {p.name: p.read_bytes() for p in live.STATE.iterdir()}
    assert invoke(lambda _: pytest.fail("second")) == BLOCKED
    assert {p.name: p.read_bytes() for p in live.STATE.iterdir()} == original
    assert SECRET.encode() not in b"".join(original.values())


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("400", "HTTP_STATUS"),
        ("404", "HTTP_STATUS"),
        ("422", "HTTP_STATUS"),
        ("bad_json", "INVALID_JSON"),
        ("duplicate", "INVALID_JSON"),
        ("error", "ERROR_FIELD"),
        ("provider", "ROUTE_FIELD"),
        ("object", "OBJECT_TYPE"),
        ("model", "MODEL_MISMATCH"),
        ("id", "RESPONSE_ID"),
        ("choices", "CHOICES"),
        ("message", "MESSAGE"),
        ("text", "TEXT_POLICY"),
        ("length", "FINISH_REASON"),
        ("content", "TEXT_TYPE"),
        ("calls", "CALLS_TYPE"),
        ("counts", "INVALID_USAGE"),
        ("large", "BODY_LIMIT"),
        ("connect", "CONNECT"),
        ("read", "READ"),
        ("write", "WRITE"),
        ("unexpected", "UNEXPECTED"),
        ("opaque", "UNCLASSIFIED"),
    ],
)
def test_unknown_reason(
    case: str, expected: str, reports: Reports, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []

    def send(req: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        assert reports["spent.jsonl"]["category"] == "SPENT"
        if case.isdigit():
            return httpx2.Response(
                int(case), text=PRIVATE, headers={"x-private": SECRET}
            )
        errors = {
            "connect": httpx2.ConnectError,
            "read": httpx2.ReadError,
            "write": httpx2.WriteError,
            "unexpected": RuntimeError,
            "opaque": ModelUnavailable,
        }
        if case in errors:
            raise errors[case](SECRET)
        if case == "bad_json":
            return httpx2.Response(200, content=b"\xff")
        if case == "duplicate":
            return httpx2.Response(200, content=b'{"id":"a","id":"b"}')
        if case == "large":
            return httpx2.Response(200, content=b"x" * 65537)
        obj = answer().json()
        if case in {"error", "provider", "object", "model", "choices"}:
            obj[case] = PRIVATE
        elif case == "id":
            obj["id"] = ""
        elif case == "message":
            obj["choices"][0]["message"] = None
        elif case == "calls":
            obj["choices"][0]["message"]["tool_calls"] = {}
        else:
            obj["choices"] = [
                {
                    "finish_reason": "length" if case == "length" else "stop",
                    "message": {
                        "role": "assistant",
                        "content": None if case == "content" else PRIVATE,
                    },
                }
            ]
            if case == "counts":
                obj["usage"]["completion_tokens"] = 0
        return httpx2.Response(200, json=obj)

    assert invoke(send) == "UNKNOWN"
    result = reports["result.jsonl"]
    assert result["failure_code"] == expected
    assert result.get("http_status") == (
        int(case)
        if case.isdigit()
        else None
        if expected in {"CONNECT", "READ", "WRITE", "UNEXPECTED", "UNCLASSIFIED"}
        else 200
    )
    assert all(
        result[k] is None
        for k in ("model_id", "response_sha256", "input_tokens", "output_tokens")
    )
    assert result["reserve"] == "HELD_FULL"
    saved = json.dumps(reports)
    assert invoke(send) == BLOCKED and calls == [1] and json.dumps(reports) == saved
    assert SECRET not in saved and PRIVATE not in saved
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("complete", None),
        ("chunked", None),
        ("truncated", "PROTOCOL"),
        ("encoding", "CONTENT_ENCODING"),
        ("close", "CLOSE"),
    ],
)
def test_http_framing(
    case: str, reason: str | None, reports: Reports, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real httpx2/httpcore2 HTTP/1.1 stack, synthetic stream below TLS.
    body = answer().content
    if case == "chunked":
        head = b"Transfer-Encoding: chunked\r\n"
        body = b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"
    else:
        head = b"Content-Length: %d\r\n" % len(body)
    if case == "encoding":
        head += b"Content-Encoding: gzip\r\n"
    if case == "truncated":
        body = body[:-1]
    parts = iter([b"HTTP/1.1 200 OK\r\n" + head + b"\r\n", body[:10], body[10:], b""])
    posts = []
    connections = []

    class Stream:
        async def start_tls(self, **kwargs: object) -> "Stream":
            assert kwargs["server_hostname"] == "foundation-models.api.cloud.ru"
            return self

        def get_extra_info(self, info: str) -> None:
            return None

        async def write(self, buffer: bytes, **kwargs: object) -> None:
            if buffer.startswith(b"POST /v1/chat/completions HTTP/1.1"):
                posts.append(1)

        async def read(self, *args: object, **kwargs: object) -> bytes:
            return next(parts)

        async def aclose(self) -> None:
            if case == "close":
                raise httpx2.CloseError(SECRET)

    async def connect(backend: object, path: str, **kwargs: object) -> Stream:
        connections.append(path)
        return Stream()

    async def deny(*args: object, **kwargs: object) -> None:
        pytest.fail("TCP forbidden")

    monkeypatch.setattr("httpcore2._backends.auto.AutoBackend.connect_tcp", deny)
    monkeypatch.setattr(
        "httpcore2._backends.auto.AutoBackend.connect_unix_socket", connect
    )
    assert asyncio.run(live.run(code_sha=SHA, permit=PERMIT)) == (
        "UNKNOWN" if reason else "PROPOSAL_VALID"
    )
    assert asyncio.run(live.run(code_sha=SHA, permit=PERMIT)) == BLOCKED
    assert posts == [1] and connections == ["/run/kt4-cloud-live/egress.sock"]
    assert reports["result.jsonl"].get("failure_code") == reason
    assert reports["result.jsonl"]["http_status"] == 200
    assert SECRET not in str(reports) and PRIVATE not in str(reports)


# Standalone host.py candidate, extracted verbatim for the offline patch.
# No deployment entrypoint, no dependence on the app or test fixtures.
def pipe(client: socket.socket, upstream: socket.socket, deadline: float) -> str | None:
    import time

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError("timeout")
        return left

    peers = {client: upstream, upstream: client}
    pending: dict[socket.socket, bytes] = {}
    total = 0
    for stream in peers:
        stream.setblocking(False)
    # The caller owns and closes both sockets on every exit.
    while peers:
        reading = [src for src, dest in peers.items() if dest not in pending]
        readable, writable, _ = select.select(reading, list(pending), [], remaining())
        remaining()
        for dest in writable:
            remaining()
            try:
                sent = dest.send(pending[dest])
            except BlockingIOError:
                continue
            except BrokenPipeError:
                # A fully closed UDS cannot receive late TLS records. Only
                # after client EOF and all client bytes have been forwarded.
                # once() must still verify process exit, stdout and result.
                if dest is client and client not in peers:
                    remaining()
                    return "client_closed"
                raise
            if not sent:
                raise ConnectionError
            pending[dest] = pending[dest][sent:]
            if not pending[dest]:
                del pending[dest]
        for src in readable:
            remaining()
            dest = peers[src]
            try:
                chunk = src.recv(min(16384, 262145 - total))
            except BlockingIOError:
                continue
            if not chunk:
                # A source is readable only after its last buffer was flushed.
                dest.shutdown(socket.SHUT_WR)
                del peers[src]
                continue
            total += len(chunk)
            if total > 262144:
                raise RuntimeError("wire_limit")
            pending[dest] = chunk
    remaining()
    return None


def drain(stream: socket.socket) -> bytes:
    blocks = []
    while part := stream.recv(16384):
        blocks.append(part)
    return b"".join(blocks)


@pytest.mark.parametrize("reverse", [False, True])
def test_half_close(reverse: bool) -> None:
    from concurrent.futures import ThreadPoolExecutor

    c, left = socket.socketpair()
    right, s = socket.socketpair()
    with c, left, right, s, ThreadPoolExecutor(1) as pool:
        first, other = (s, c) if reverse else (c, s)
        first.settimeout(4)
        other.settimeout(4)
        left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        job = pool.submit(pipe, left, right, monotonic() + 5)
        first.sendall(b"initial")
        first.shutdown(socket.SHUT_WR)
        assert drain(other) == b"initial"
        # Sent only after the first FIN has crossed the relay.
        other.sendall(b"response" * 4096)
        other.shutdown(socket.SHUT_WR)
        assert drain(first) == b"response" * 4096
        assert job.result(timeout=6) is None


@pytest.mark.parametrize("early", [False, True])
def test_relay_client_close(early: bool) -> None:
    from concurrent.futures import ThreadPoolExecutor

    if sys.platform != "linux":
        pytest.skip("Linux AF_UNIX shutdown semantics")
    c, left = socket.socketpair()
    right, s = socket.socketpair()
    with c, left, right, s, ThreadPoolExecutor(1) as pool:
        s.settimeout(3)
        job = pool.submit(pipe, left, right, monotonic() + 4)
        c.sendall(b"request")
        if early:
            # The client is still writing. Do not hide a write failure.
            c.shutdown(socket.SHUT_RD)
            s.sendall(b"response")
            with pytest.raises(BrokenPipeError):
                job.result(timeout=5)
        else:
            c.close()
            assert drain(s) == b"request"
            s.sendall(b"late record")
            assert job.result(timeout=5) == "client_closed"


@pytest.mark.parametrize("case", ["timeout", "backpressure", "limit", "broken"])
def test_relay_failure(case: str) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux socketpair buffers and shutdown errors")
    c, left = socket.socketpair()
    right, s = socket.socketpair()
    with c, left, right, s:
        for stream in (c, s):
            stream.settimeout(3)
        if case == "broken":
            s.close()
            c.sendall(b"pending")
            with pytest.raises(OSError):
                pipe(left, right, monotonic() + 2)
            return
        if case == "limit":
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(1) as pool:
                job = pool.submit(pipe, left, right, monotonic() + 4)
                for _ in range(16):
                    c.sendall(b"x" * 16384)
                    data = bytearray()
                    while len(data) < 16384:
                        block = s.recv(16384 - len(data))
                        assert block
                        data.extend(block)
                    assert data == b"x" * 16384
                s.sendall(b"!")
                with pytest.raises(RuntimeError, match="^wire_limit$"):
                    job.result(timeout=5)
            return
        if case == "backpressure":
            right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            right.setblocking(False)
            with pytest.raises(BlockingIOError):
                for _ in range(1024):
                    right.send(b"x" * 16384)
            c.sendall(b"x")
        else:
            c.shutdown(socket.SHUT_WR)
        start = monotonic()
        with pytest.raises(RuntimeError, match="^timeout$"):
            pipe(left, right, start + 0.1)
        assert 0.09 <= monotonic() - start < 2


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("plain", "UNKNOWN"),
        ("stop", "REJECTED"),
        ("ask_for_details", "REJECTED"),
        ("valid", "PROPOSAL_VALID"),
        ("foreign", "REJECTED"),
        ("extra", "REJECTED"),
        ("object", "REJECTED"),
        ("duplicate", "REJECTED"),
        ("mixed", "REJECTED"),
    ],
)
def test_auto_contract(case: str, expected: str, reports: Reports) -> None:
    seen = []

    def send(req: httpx2.Request) -> httpx2.Response:
        seen.append(1)
        data = json.loads(req.content)
        assert data["tool_choice"] == "auto" and data["parallel_tool_calls"] is False
        assert data["tools"] == [
            {
                "type": "function",
                "function": {
                    "name": "get_order",
                    "strict": True,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "order_ref": {"type": "string", "const": "current"}
                        },
                        "required": ["order_ref"],
                        "additionalProperties": False,
                    },
                },
            }
        ]
        obj = answer().json()
        choice = obj["choices"][0]
        if case in {"plain", "stop", "ask_for_details"}:
            choice.update(
                finish_reason="stop",
                message={
                    "role": "assistant",
                    "content": PRIVATE if case == "plain" else case,
                },
            )
        elif case == "mixed":
            choice["message"]["content"] = PRIVATE
        elif case != "valid":
            choice["message"]["tool_calls"][0]["function"]["arguments"] = {
                "foreign": '{"order_ref":"other"}',
                "extra": '{"order_ref":"current","other":true}',
                "object": {"order_ref": "current"},
                "duplicate": '{"order_ref":"other","order_ref":"current"}',
            }[case]
        return httpx2.Response(200, json=obj)

    assert invoke(send) == expected
    if case == "plain":
        assert reports["result.jsonl"]["failure_code"] == "TEXT_POLICY"
    assert invoke(send) == BLOCKED and seen == [1]
    assert PRIVATE not in str(reports) and SECRET not in str(reports)


@pytest.mark.parametrize("truncated", [False, True])
def test_tls_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, truncated: bool
) -> None:
    import ssl
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    from app.logistics_agent_cloudru import _payload

    if sys.platform != "linux":
        pytest.skip("Linux AF_UNIX and loopback TLS")
    monkeypatch.chdir(tmp_path)
    # Ephemeral test identity for a reserved name. Never use a real API key.
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=relay.invalid",
            "-addext",
            "subjectAltName=DNS:relay.invalid",
            "-keyout",
            "test.key",
            "-out",
            "test.crt",
        ],
        check=True,
        timeout=10,
        capture_output=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain("test.crt", "test.key")
    trust = ssl.create_default_context(cafile="test.crt")
    request_body = _payload(REQUEST)
    reply = answer().content
    requests = []

    async def exchange() -> None:
        transport = httpx2.AsyncHTTPTransport(
            uds="relay.sock", verify=trust, trust_env=False, retries=0, http2=False
        )
        async with httpx2.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=5
        ) as client:
            response = await client.post(
                "https://relay.invalid/v1/chat/completions", content=request_body
            )
            assert response.status_code == 200 and response.content == reply

    with socket.socket(socket.AF_UNIX) as uds, socket.socket() as tcp:
        uds.bind("relay.sock")
        tcp.bind(("127.0.0.1", 0))
        for listener in (uds, tcp):
            listener.settimeout(6)
            listener.listen(1)

        def relay() -> str | None:
            with uds.accept()[0] as incoming, socket.socket() as outgoing:
                outgoing.settimeout(5)
                outgoing.connect(tcp.getsockname())
                return pipe(incoming, outgoing, monotonic() + 7)

        def serve() -> None:
            with tcp.accept()[0] as raw:
                raw.settimeout(5)
                with server.wrap_socket(raw, server_side=True) as channel:
                    data = bytearray()
                    while not data.endswith(request_body):
                        block = channel.recv(8192)
                        assert block and len(data) < 16384
                        data.extend(block)
                    assert data.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
                    assert data.count(b"POST ") == 1
                    assert data.partition(b"\r\n\r\n")[2] == request_body
                    requests.append(1)
                    # HTTP end-of-message has not half-closed the TLS connection.
                    assert not select.select([channel], [], [], 0.05)[0]
                    channel.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(reply)
                    )
                    channel.sendall(reply[:-1] if truncated else reply)
                    if not truncated:
                        assert channel.recv(1) == b""

        with ThreadPoolExecutor(2) as pool:
            proxy = pool.submit(relay)
            origin = pool.submit(serve)
            if truncated:
                with pytest.raises(httpx2.RemoteProtocolError):
                    asyncio.run(exchange())
            else:
                asyncio.run(exchange())
            origin.result(timeout=8)
            outcome = proxy.result(timeout=8)
            assert outcome is None or (not truncated and outcome == "client_closed")
            assert requests == [1]
