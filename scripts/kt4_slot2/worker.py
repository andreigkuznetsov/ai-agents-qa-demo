"""Slot 2 image entry. No execution of proposed tools or TCP connector."""

import asyncio
import json
import os
import re
import socket
import stat
import sys
from pathlib import Path
from time import monotonic

from app import cloudru_diagnostic_live as profile
from app.cloudru_diagnostic import BODY, REQUEST, _bound, _ext4
from app.logistics_agent_cloudru import (
    ENDPOINT,
    MODEL_ID,
    CloudRuModel,
    DiagnosticTransport,
    _payload,
)
from app.logistics_agent_storage_posix import directory, lock

UID = 10004
STATE = Path("/var/lib/kt4-second")
RELAY = Path("/run/kt4-cloud-live")


def require(value):
    if not value:
        raise PermissionError


def check(fd):
    require(os.getuid() == os.getgid() == UID and set(os.getgroups()) <= {UID})
    require(os.fstat(fd).st_gid == UID)
    _ext4(fd)
    require(
        os.statvfs("/").f_flag & os.ST_RDONLY
        and not os.fstatvfs(fd).f_flag & os.ST_RDONLY
    )
    link = RELAY.lstat()
    require(
        stat.S_ISDIR(link.st_mode)
        and (link.st_uid, link.st_gid, stat.S_IMODE(link.st_mode)) == (0, UID, 0o710)
    )
    require(os.statvfs(RELAY).f_flag & os.ST_RDONLY)
    require(set(os.listdir("/sys/class/net")) == {"lo"})
    require(
        not any(
            Path(p).exists()
            for p in (
                "/var/run/docker.sock",
                "/var/lib/kt4-operator",
                "/var/lib/kt4-cloud-live",
                "/run/kt4-cloud-control",
            )
        )
    )
    require(
        MODEL_ID == "ai-sage/GigaChat3-10B-A1.8B"
        and ENDPOINT == "https://foundation-models.api.cloud.ru/v1/chat/completions"
    )
    require(_bound(_payload(REQUEST)) == 1536 and REQUEST.max_output_tokens == 128)
    return [[s.st_dev, s.st_ino] for s in (os.fstat(fd), link)]


def save(fd, name, record):
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    out = os.open(
        name, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=fd
    )
    with os.fdopen(out, "wb", buffering=0) as f:
        info = os.fstat(out)
        require(
            info.st_nlink == 1
            and info.st_uid == info.st_gid == UID
            and stat.S_IMODE(info.st_mode) == 0o600
        )
        require(f.write(raw) == len(raw))
        os.fsync(out)
        os.fsync(fd)


def receive(token, deadline):
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(min(5, deadline - monotonic()))
        peer.connect(str(RELAY / "secret.sock"))
        peer.sendall(token.encode())
        raw = peer.makefile("rb").read(4097)
        require(len(raw) <= 4096 and re.fullmatch(rb"[A-Za-z0-9._~+/-]+=*\n", raw))
        return raw[:-1].decode("ascii")


async def execute(fd, token, deadline):
    start = monotonic()
    require(re.fullmatch("[0-9a-f]{64}", token) and 0 < deadline - start <= 30)
    require(lock(fd) and not os.listdir(fd))
    report = {
        "category": "SPENT",
        "spent": True,
        "reserve": "HELD_FULL",
        "approval_sha256": token,
        "body_sha256": BODY,
    }
    save(fd, "spent.jsonl", report)
    data = {}
    transport = None
    try:
        key = receive(token, deadline)
        transport = DiagnosticTransport(deadline, BODY, None)
        model = CloudRuModel(
            model_id=MODEL_ID,
            api_key=key,
            input_bound=_bound,
            diagnostic_transport=transport,
        )
        category = await profile._call(model, deadline, data)
    except TimeoutError:
        category = "TIMEOUT"
    except Exception:
        category = "UNKNOWN"
    if monotonic() >= deadline:
        category = "TIMEOUT"
    code = data.get("failure_code", "UNEXPECTED" if category == "UNKNOWN" else "NONE")
    report.update(
        category=category,
        failure_code=code,
        duration_ms=int((monotonic() - start) * 1000),
        receipt=data.get("model_id") == MODEL_ID,
    )
    if (
        transport is not None
        and type(transport.http_status) is int
        and 100 <= transport.http_status <= 599
    ):
        report["http_status"] = transport.http_status
    for k in ("response_sha256", "input_tokens", "output_tokens"):
        if k in data:
            report[k] = data[k]
    save(fd, "result.jsonl", report)
    return category


def main(args):
    os.umask(0o077)
    with directory(STATE) as fd:
        identity = check(fd)
        if args == ["check"]:
            print(json.dumps(identity, separators=(",", ":")))
            return 0
        require(len(args) == 3 and args[0] == "run")
        result = asyncio.run(execute(fd, args[1], float(args[2])))
        print(result)
        return 0 if result == "PROPOSAL_VALID" else 1


if __name__ == "__main__":
    try:
        rc = main(sys.argv[1:])
    except BaseException:
        rc = 2
    sys.exit(rc)
