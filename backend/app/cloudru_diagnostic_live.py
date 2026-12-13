"""Single owner-authorized diagnostic. Never registered with the operator CLI."""

import asyncio
import json
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from time import monotonic, time
from uuid import UUID

import httpx2

from app import logistics_agent_storage_posix as storage
from app.cloudru_diagnostic import BLOCKED, BODY, REQUEST, _bound, _ext4
from app.logistics_agent_cloudru import (
    ENDPOINT,
    MODEL_ID,
    CloudRuModel,
    DiagnosticTransport,
    _payload,
)
from app.logistics_agent_model import ModelUnavailable, Proposal

PROFILE = "cloudru-get-order-diagnostic-live-v1"
STATE = Path("/var/lib/kt4-cloud-live")
CONTROL = Path("/run/kt4-cloud-control")
OWNER = (10003, 10003)


def _approval(sha: str, permit: str, expires: int) -> bytes:
    return (
        f"AUTHORIZE_ONCE {PROFILE} {permit} {sha} {MODEL_ID} {ENDPOINT} "
        f"{BODY} 1536 128 30 {expires}\n"
    ).encode("ascii")


if sys.platform == "linux":

    def _file(directory: int, name: str, *, create: bool = False) -> int:
        flags = os.O_WRONLY | os.O_EXCL | os.O_CREAT if create else os.O_RDONLY
        fd = os.open(
            name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
                or (info.st_uid, info.st_gid) != OWNER
                or info.st_dev != os.fstat(directory).st_dev
                or info.st_size > 4096
            ):
                raise PermissionError
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _read(directory: int, name: str) -> bytes:
        with os.fdopen(_file(directory, name), "rb") as f:
            raw = f.read(4097)
            if len(raw) > 4096:
                raise PermissionError
            return raw

    @contextmanager
    def _files(sha: str, permit: str) -> Iterator[tuple[int, str, int]]:
        if (os.geteuid(), os.getegid()) != OWNER:
            raise PermissionError
        with storage.directory(STATE) as state, storage.directory(CONTROL) as control:
            for fd in (state, control):
                _ext4(fd)
                if os.fstat(fd).st_gid != OWNER[1]:
                    raise PermissionError
            if not storage.lock(state) or os.listdir(state):
                raise PermissionError
            if set(os.listdir(control)) != {"live.allow", "service.key"}:
                raise PermissionError
            raw = _read(control, "live.allow")
            expires = int(raw.split()[-1])
            if (
                raw != _approval(sha, permit, expires)
                or not 0 < expires - time() <= 300
            ):
                raise PermissionError
            key = _read(control, "service.key")
            if not re.fullmatch(rb"[A-Za-z0-9._~+/-]+=*\n", key):
                raise PermissionError
            yield state, key[:-1].decode("ascii"), expires

    def _save(directory: int, name: str, data: dict[str, object]) -> None:
        line = (json.dumps(data, sort_keys=True) + "\n").encode()
        with os.fdopen(_file(directory, name, create=True), "wb", buffering=0) as f:
            if f.write(line) != len(line):
                raise OSError
            os.fsync(f.fileno())
            os.fsync(directory)
else:

    def _files(sha: str, permit: str) -> AbstractContextManager[tuple[int, str, int]]:
        raise PermissionError

    def _save(directory: int, name: str, data: dict[str, object]) -> None:
        raise PermissionError


_FAILURES = frozenset(
    {
        "INVALID_JSON",
        "ERROR_FIELD",
        "ROUTE_FIELD",
        "OBJECT_TYPE",
        "MODEL_MISMATCH",
        "RESPONSE_ID",
        "CHOICES",
        "MESSAGE",
        "INVALID_USAGE",
        "FINISH_REASON",
        "TEXT_TYPE",
        "TEXT_POLICY",
        "CALLS_TYPE",
        "CONTENT_ENCODING",
        "BODY_LIMIT",
        "TLS",
        "CONNECT",
        "PROTOCOL",
        "READ",
        "WRITE",
        "CLOSE",
        "HTTP_CLIENT",
        "IO",
        "INPUT_LIMIT",
        "DIAGNOSTIC_DENIED",
        "INVALID_MODEL_INPUT",
        "CLOUD_UNAVAILABLE",
    }
)


async def _call(model: CloudRuModel, deadline: float, data: dict[str, object]) -> str:
    try:
        left = deadline - monotonic()
        if left <= 0:
            return "TIMEOUT"
        async with asyncio.timeout(left):
            reply = await model.propose(REQUEST)
        if monotonic() >= deadline:
            return "TIMEOUT"
    except TimeoutError:
        return "TIMEOUT"
    except ModelUnavailable as exc:
        code = str(exc)
        if code == "CLOUD_TIMEOUT":
            return "TIMEOUT"
        if re.fullmatch("CLOUD_HTTP_(401|403|429|5[0-9]{2})", code):
            return code
        if re.fullmatch("CLOUD_HTTP_[1-5][0-9]{2}", code):
            data["failure_code"] = "HTTP_STATUS"
        else:
            data["failure_code"] = code if code in _FAILURES else "UNCLASSIFIED"
        return "UNKNOWN"
    except Exception:
        data["failure_code"] = "UNEXPECTED"
        return "UNKNOWN"
    if reply.receipt is None or reply.receipt.model_id != MODEL_ID:
        data["failure_code"] = "RECEIPT"
        return "UNKNOWN"
    data.update(model_id=MODEL_ID, response_sha256=reply.receipt.response_id_sha256)
    if reply.usage is not None:
        data.update(
            input_tokens=reply.usage.input_tokens,
            output_tokens=reply.usage.output_tokens,
        )
    if reply.proposals != (Proposal("get_order", {"order_ref": "current"}),):
        return "REJECTED"
    if reply.usage is None:
        return "UNKNOWN_USAGE"
    return "PROPOSAL_VALID"


async def run(
    *, code_sha: str, permit: str, mock: httpx2.MockTransport | None = None
) -> str:
    start = monotonic()
    spent = False
    try:
        if (
            not re.fullmatch("[0-9a-f]{40}", code_sha)
            or str(UUID(permit)) != permit
            or UUID(permit).version != 4
        ):
            return BLOCKED
        if (
            MODEL_ID != "ai-sage/GigaChat3-10B-A1.8B"
            or ENDPOINT != "https://foundation-models.api.cloud.ru/v1/chat/completions"
        ):
            return BLOCKED
        _bound(_payload(REQUEST))
        with _files(code_sha, permit) as (state, key, expires):
            deadline = min(start + 30, monotonic() + expires - time())
            if monotonic() >= deadline:
                return BLOCKED
            transport = DiagnosticTransport(deadline, BODY, mock)
            model = CloudRuModel(
                model_id=MODEL_ID,
                api_key=key,
                input_bound=_bound,
                diagnostic_transport=transport,
            )
            report: dict[str, object] = dict(
                profile=PROFILE,
                code_sha=code_sha,
                permit_id=permit,
                mode="live" if mock is None else "mock",
                body_sha256=BODY,
                deadline_ms=30000,
                max_input_tokens=1536,
                max_output_tokens=128,
                category="SPENT",
                reserve="HELD_FULL",
                model_id=None,
                response_sha256=None,
                input_tokens=None,
                output_tokens=None,
                duration_ms=0,
            )
            spent = True
            _save(state, "spent.jsonl", report)
            status = await _call(model, deadline, report)
            http_status = transport.http_status
            if type(http_status) is int and 100 <= http_status <= 599:
                report["http_status"] = http_status
            report.update(
                category=status, duration_ms=int((monotonic() - start) * 1000)
            )
            _save(state, "result.jsonl", report)
            return status
    except Exception:
        return "UNKNOWN" if spent else BLOCKED


if __name__ == "__main__":
    os.umask(0o077)
    result = BLOCKED
    if len(sys.argv) == 3:
        result = asyncio.run(run(code_sha=sys.argv[1], permit=sys.argv[2]))
    print(result)
    sys.exit(0 if result == "PROPOSAL_VALID" else 1)
