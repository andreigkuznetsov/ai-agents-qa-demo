import asyncio
import hashlib
import json
import multiprocessing
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx2
import pytest

from app import cloudru_diagnostic as d
from app import logistics_agent_storage_posix as storage
from app.logistics_agent_cloudru import MODEL_ID

SHA = "a" * 40
SECRET = "synthetic-private-marker"
PRIVATE = "private-response-marker"
Handler = Callable[[httpx2.Request], httpx2.Response]


def run(handler: Handler) -> str:
    return asyncio.run(
        d.run_offline(code_sha=SHA, transport=httpx2.MockTransport(handler))
    )


def answer(case: str = "ok") -> httpx2.Response:
    call = {
        "type": "function",
        "function": {
            "name": "get_order",
            "arguments": '{"order_ref":"current"}' if case != "args" else "{}",
        },
    }
    message = {
        "role": "assistant",
        "tool_calls": [call] * (2 if case == "batch" else 1),
    }
    return httpx2.Response(
        200,
        json={
            "id": PRIVATE,
            "model": PRIVATE if case == "model" else MODEL_ID,
            "object": "chat.completion",
            "usage": None
            if case == "usage"
            else {"prompt_tokens": 1099, "completion_tokens": 24},
            "choices": [{"finish_reason": "tool_calls", "message": message}],
        },
    )


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, object]]:
    files: dict[str, dict[str, object]] = {}

    @contextmanager
    def admit(sha: str) -> Iterator[tuple[int, str]]:
        if files:
            raise PermissionError
        yield 1, SECRET

    def publish(fd: int, name: str, data: dict[str, object]) -> None:
        assert name not in files
        files[name] = data.copy()

    monkeypatch.setattr(d, "_admission", admit)
    monkeypatch.setattr(d, "_publish", publish)
    return files


def test_exact_request(
    records: dict[str, dict[str, object]], capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx2.Request] = []

    def send(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        assert records["spent.jsonl"]["reserve"] == "HELD_FULL"
        return d._fixture(request)

    assert run(send) == "OFFLINE_OK"
    assert run(send) == d.BLOCKED
    (request,) = seen
    assert request.method == "POST"
    assert (
        str(request.url) == "https://foundation-models.api.cloud.ru/v1/chat/completions"
    )
    assert request.headers["authorization"] == "Bearer " + SECRET
    assert (
        "idempotency-key" not in request.headers
        and SECRET.encode() not in request.content
    )
    assert (
        hashlib.sha256(request.content).hexdigest()
        == "d5b65167930f223234cd0549aa235a37eb390601dd7fcfeb1cb23c6b92716444"
    )
    body = json.loads(request.content)
    assert body["model"] == "ai-sage/GigaChat3-10B-A1.8B"
    assert [t["function"]["name"] for t in body["tools"]] == ["get_order"]
    report = records["result.jsonl"]
    assert report["response_sha256"] == hashlib.sha256(b"offline-only").hexdigest()
    assert report["model_id"] == body["model"]
    assert (report["input_tokens"], report["output_tokens"]) == (1099, 24)
    assert set(report) == {
        "code_sha",
        "profile",
        "body_sha256",
        "max_input_tokens",
        "max_output_tokens",
        "deadline_ms",
        "reserve",
        "category",
        "duration_ms",
        "model_id",
        "response_sha256",
        "input_tokens",
        "output_tokens",
    }
    assert SECRET not in str(records) and PRIVATE not in str(records)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("model", "REJECTED"),
        ("args", "REJECTED"),
        ("batch", "REJECTED"),
        ("usage", "UNKNOWN_USAGE"),
        ("timeout", "TIMEOUT"),
        ("error", "UNKNOWN"),
    ],
)
def test_rejected_or_unknown(
    case: str,
    expected: str,
    records: dict[str, dict[str, object]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = 0

    def send(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if case == "timeout":
            raise httpx2.ReadTimeout(SECRET)
        if case == "error":
            raise RuntimeError(PRIVATE)
        return answer(case)

    assert run(send) == expected
    original = json.dumps(records)
    assert run(send) == d.BLOCKED and calls == 1
    assert json.dumps(records) == original
    assert records["result.jsonl"]["reserve"] == "HELD_FULL"
    assert SECRET not in original and PRIVATE not in original
    assert capsys.readouterr() == ("", "")


def test_deadline_before_http(
    records: dict[str, dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    times = iter([0, 1, 31, 31])
    monkeypatch.setattr(d, "monotonic", lambda: next(times))
    assert run(lambda _: pytest.fail("late request")) == "TIMEOUT"
    assert records["result.jsonl"]["reserve"] == "HELD_FULL"
    monkeypatch.setattr(d, "monotonic", lambda: 32)
    assert run(lambda _: pytest.fail("replay")) == d.BLOCKED


def test_deadline_at_transport(
    records: dict[str, dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    times = iter([0, 1, 2, 30, 30])
    monkeypatch.setattr(d, "monotonic", lambda: next(times))
    assert run(lambda _: pytest.fail("expired during client setup")) == "TIMEOUT"
    assert records["result.jsonl"]["reserve"] == "HELD_FULL"


def test_live_blocked(
    records: dict[str, dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import cast

    assert (
        asyncio.run(
            d.run_offline(code_sha=SHA, transport=cast(httpx2.MockTransport, None))
        )
        == d.BLOCKED
    )
    monkeypatch.setattr(d, "BODY", "0" * 64)
    assert run(lambda _: pytest.fail("payload changed")) == d.BLOCKED
    assert not records


@pytest.fixture
def private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if sys.platform != "linux":
        pytest.skip("Linux directory descriptors and flock required")
    root = tmp_path / "diagnostic"
    root.mkdir(mode=0o700)
    for name, value in (
        ("service.key", SECRET),
        ("offline.allow", f"OFFLINE {d.PROFILE} {SHA} {d.BODY}"),
    ):
        path = root / name
        path.write_bytes((value + "\n").encode())
        path.chmod(0o600)
    _configure(root, monkeypatch)
    return root


def _configure(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "linux":
        raise RuntimeError
    monkeypatch.setattr(d, "ROOT", root)
    monkeypatch.setattr(d, "OWNER", (os.geteuid(), os.getegid()))
    # CI may run on overlay. Exercise real descriptors/permissions, not VDS mount admission.
    monkeypatch.setattr(storage, "_local_filesystem", lambda fd, path: None)
    monkeypatch.setattr(d, "_ext4", lambda fd: None)


@pytest.mark.parametrize(
    "case",
    [
        "directory",
        "key",
        "symlink",
        "dir_link",
        "hardlink",
        "gid",
        "permit",
        "existing",
        "sync",
    ],
)
def test_storage_refusal(
    private: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = private / "service.key"
    if case == "directory":
        private.chmod(0o755)
    elif case == "key":
        key.chmod(0o644)
    elif case == "symlink":
        target = key.rename(private.parent / "secret")
        key.symlink_to(target)
    elif case == "dir_link":
        target = private.rename(private.parent / "target")
        private.symlink_to(target)
    elif case == "hardlink":
        (private.parent / "alias").hardlink_to(key)
    elif case == "gid":
        monkeypatch.setattr(d, "OWNER", (d.OWNER[0], d.OWNER[1] + 1))
    elif case == "permit":
        (private / "offline.allow").write_bytes(b"live")
    elif case == "existing":
        (private / "result.jsonl").write_bytes(b"original")
    else:

        def fail(fd: int) -> None:
            raise OSError

        monkeypatch.setattr(os, "fsync", fail)
    assert run(lambda _: pytest.fail("unexpected request")) == (
        "UNKNOWN" if case == "sync" else d.BLOCKED
    )
    if case == "existing":
        assert (private / "result.jsonl").read_bytes() == b"original"
    if case == "sync":
        assert run(lambda _: pytest.fail("retry")) == d.BLOCKED


def test_mount_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    def read(path: Path) -> str:
        if "fdinfo" in str(path):
            return "mnt_id: 42"
        return "12 1 8:1 / / rw - ext4 /dev/disk rw\n42 1 0:1 / /tmp rw - overlay overlay rw"

    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(PermissionError):
        d._ext4(4)


def _child(private: Path, phase: str) -> None:
    monkeypatch = pytest.MonkeyPatch()
    _configure(private, monkeypatch)
    if phase == "busy":
        assert run(lambda _: pytest.fail("concurrent send")) == d.BLOCKED
        return
    if phase == "isolated":
        _check_isolation()
        return
    marker = private.parent / "sent"

    def send(request: httpx2.Request) -> httpx2.Response:
        marker.touch(exist_ok=False)
        os._exit(42)

    publish = d._publish

    def interrupt(fd: int, name: str, data: dict[str, object]) -> None:
        if phase == "before":
            os._exit(42)
        publish(fd, name, data)
        if phase == "spent":
            os._exit(42)

    monkeypatch.setattr(d, "_publish", interrupt)
    run(send)
    pytest.fail("crash point missed")


def _spawn(private: Path, phase: str, expected: int = 0) -> None:
    process = multiprocessing.get_context("spawn").Process(
        target=_child, args=(private, phase)
    )
    process.start()
    try:
        process.join(10)
        assert process.exitcode == expected
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


@pytest.mark.parametrize("phase", ["before", "spent", "sent"])
def test_crash(private: Path, phase: str) -> None:
    _spawn(private, phase, 42)
    marker = private.parent / "sent"
    assert marker.exists() == (phase == "sent")
    assert not (private / "result.jsonl").exists()
    assert (private / "spent.jsonl").exists() == (phase != "before")
    assert run(lambda _: answer()) == ("OFFLINE_OK" if phase == "before" else d.BLOCKED)


def test_process_lock(private: Path) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux")

    def send(request: httpx2.Request) -> httpx2.Response:
        assert (private / "spent.jsonl").exists()
        return answer()

    with d._admission(SHA):
        _spawn(private, "busy")
        assert not (private / "spent.jsonl").exists()
    assert run(send) == "OFFLINE_OK"
    original = (private / "result.jsonl").read_bytes()
    assert run(lambda _: pytest.fail("replay")) == d.BLOCKED
    assert (private / "result.jsonl").read_bytes() == original
    assert SECRET.encode() not in original


def test_isolated_process(private: Path) -> None:
    _spawn(private, "isolated")


def _check_isolation() -> None:
    paths: list[str] = []

    def audit(event: str, args: tuple[object, ...]) -> None:
        if event in {"socket.connect", "socket.getaddrinfo", "sqlite3.connect"}:
            os._exit(3)
        if event in {"open", "os.listdir"}:
            paths.append(str(args[0]))

    sys.addaudithook(audit)
    assert run(lambda _: answer()) == "OFFLINE_OK"
    assert "service.key" in paths
    assert not any("operator" in path or "sqlite" in path for path in paths)
