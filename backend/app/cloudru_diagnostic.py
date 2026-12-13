"""Offline Cloud.ru probe. No live transport, business operations or tool dispatch."""

import asyncio
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

import httpx2

from app import logistics_agent_storage_posix as storage
from app.logistics_agent_cloudru import MODEL_ID, CloudRuModel, _payload
from app.logistics_agent_model import (
    IntentHint,
    ModelInput,
    ModelUnavailable,
    Proposal,
    Step,
)

PROFILE = "cloudru-get-order-diagnostic-v1"
BODY = "d5b65167930f223234cd0549aa235a37eb390601dd7fcfeb1cb23c6b92716444"
REQUEST = ModelInput(Step.ORDER, IntentHint.RESCHEDULE, (), 30000, 1536, 128)
ROOT = Path("/var/lib/kt4-cloudru-diagnostic")
OWNER = (10002, 10002)
BLOCKED = "BLOCKED_PRECONDITION"


def _bound(payload: bytes) -> int:
    if hashlib.sha256(payload).hexdigest() != BODY:
        raise ValueError
    # Frozen offline fixture only. No provider-side token guarantee.
    return 1536


def _ext4(fd: int) -> None:
    lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    mount = next(line.split()[1] for line in lines if line.startswith("mnt_id:"))
    for entry in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = entry.split()
        if fields[0] == mount and fields[fields.index("-") + 1] == "ext4":
            return
    raise PermissionError


if sys.platform == "linux":

    def _check_file(directory: int, fd: int) -> None:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or (info.st_uid, info.st_gid) != OWNER
            or info.st_dev != os.fstat(directory).st_dev
        ):
            raise PermissionError

    def _read(directory: int, name: str) -> bytes:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        try:
            _check_file(directory, fd)
            return os.read(fd, 4097)
        finally:
            os.close(fd)

    def _publish(directory: int, name: str, data: dict[str, object]) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        try:
            _check_file(directory, fd)
            line = (json.dumps(data, sort_keys=True) + "\n").encode()
            if os.write(fd, line) != len(line):
                raise OSError
            os.fsync(fd)
            os.fsync(directory)
        finally:
            os.close(fd)

    @contextmanager
    def _admission(sha: str) -> Iterator[tuple[int, str]]:
        if (os.geteuid(), os.getegid()) != OWNER:
            raise PermissionError
        with storage.directory(ROOT) as directory:
            if os.fstat(directory).st_gid != OWNER[1] or not storage.lock(directory):
                raise PermissionError
            _ext4(directory)
            if set(os.listdir(directory)) != {"offline.allow", "service.key"}:
                raise PermissionError
            expected = f"OFFLINE {PROFILE} {sha} {BODY}\n".encode()
            if _read(directory, "offline.allow") != expected:
                raise PermissionError
            key = _read(directory, "service.key")
            if not re.fullmatch(rb"synthetic-[a-zA-Z0-9-]{8,96}\n", key):
                raise PermissionError
            yield directory, key[:-1].decode("ascii")
else:

    @contextmanager
    def _admission(sha: str) -> Iterator[tuple[int, str]]:
        raise PermissionError
        yield

    def _publish(directory: int, name: str, data: dict[str, object]) -> None:
        raise PermissionError


async def _probe(
    model: CloudRuModel, deadline: float, report: dict[str, object]
) -> str:
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return "TIMEOUT"
        async with asyncio.timeout(remaining):
            reply = await model.propose(REQUEST)
        if monotonic() >= deadline:
            return "TIMEOUT"
    except TimeoutError:
        return "TIMEOUT"
    except ModelUnavailable as error:
        return "TIMEOUT" if str(error) == "CLOUD_TIMEOUT" else "REJECTED"
    except Exception:
        return "UNKNOWN"
    receipt = reply.receipt
    if receipt is None or receipt.model_id != MODEL_ID:
        return "REJECTED"
    report.update(model_id=receipt.model_id, response_sha256=receipt.response_id_sha256)
    if reply.usage is not None:
        report.update(
            input_tokens=reply.usage.input_tokens,
            output_tokens=reply.usage.output_tokens,
        )
    if reply.proposals != (Proposal("get_order", {"order_ref": "current"}),):
        return "REJECTED"
    if reply.usage is None:
        return "UNKNOWN_USAGE"
    report["reserve"] = "SYNTHETIC_USAGE_KNOWN"
    return "OFFLINE_OK"


async def run_offline(*, code_sha: str, transport: httpx2.MockTransport) -> str:
    """Trusted release SHA and synthetic transport only. No live fallback."""
    start = monotonic()
    if (
        type(transport) is not httpx2.MockTransport
        or type(code_sha) is not str
        or not re.fullmatch("[0-9a-f]{40}", code_sha)
    ):
        return BLOCKED
    spent = False
    try:
        with _admission(code_sha) as (directory, key):
            _bound(_payload(REQUEST))
            sent = False

            async def once(request: httpx2.Request) -> httpx2.Response:
                nonlocal sent
                if sent or monotonic() >= start + 30:
                    raise TimeoutError
                sent = True
                return await transport.handle_async_request(request)

            model = CloudRuModel(
                model_id=MODEL_ID,
                api_key=key,
                input_bound=_bound,
                test_transport=httpx2.MockTransport(once),
            )
            report: dict[str, object] = dict(
                code_sha=code_sha,
                profile=PROFILE,
                body_sha256=BODY,
                max_input_tokens=1536,
                max_output_tokens=128,
                deadline_ms=30000,
                reserve="HELD_FULL",
                category="SPENT",
                duration_ms=0,
                model_id=None,
                response_sha256=None,
                input_tokens=None,
                output_tokens=None,
            )
            if monotonic() >= start + 30:
                return "TIMEOUT"
            spent = True
            _publish(directory, "spent.jsonl", report)
            outcome = await _probe(model, start + 30, report)
            report.update(
                category=outcome, duration_ms=int((monotonic() - start) * 1000)
            )
            _publish(directory, "result.jsonl", report)
            return outcome
    except Exception:
        return "UNKNOWN" if spent else BLOCKED


def _fixture(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "object": "chat.completion",
            "id": "offline-only",
            "model": MODEL_ID,
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_order",
                                    "arguments": '{"order_ref":"current"}',
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 1099, "completion_tokens": 24},
        },
    )


if __name__ == "__main__":
    result = BLOCKED
    if len(sys.argv) == 2:
        result = asyncio.run(
            run_offline(code_sha=sys.argv[1], transport=httpx2.MockTransport(_fixture))
        )
    print(result)
    sys.exit(0 if result == "OFFLINE_OK" else 1)
