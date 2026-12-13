"""KT4 v3. Read-only legacy audit, inert installation, no network CLI."""

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

if sys.platform == "linux":
    import fcntl

PRODUCT = "5c5e5e50113d4e49051a7d311807394c6a677924"
OLD = "1ef1642dfe24cdc0af5f4a60ae31011233cf42cc"
CID = "11a725030a09b5bb06cab5d787da5f9a489f3de0d5694b68001dd39316ecf014"
IID = "sha256:ca7c6b0d7a60965819596f244eeec6a40af60392c97f430f90adf44de50f4622"
CONFIG = "b1e391901f071bbeb6e53b7bebb0b30c6dc66f5c0a5e456012e7b41a32cc08b0"
V2 = "f0e00395cd958e9d5acd5867231e6a1482d8e579"
V2_HASH = "8047970ec4cb7f98a97ebe307723346aae6fd11ef03fb73786b03e0d74f70266"
OLD_HOST = "754350daa75a285b0a203efb492ebab6b4cefc0af1ea730c5624956db118b364"
HOST = "5e14aa8e5bf3e691791fd068a3438f7ba79c26a85170df3558b952d100d388bd"
V1 = "7762f949412603f95b35c9749680828245ed129ed39550a091593d90fb5ce112"
CYCLE = "64ea079f-1f33-4289-91b3-ba0372a17619"
PERMIT = "54abbb2f-d2a8-4733-ae79-e56e4802d3ed"
BODY = "d5b65167930f223234cd0549aa235a37eb390601dd7fcfeb1cb23c6b92716444"
PROFILE = "cloudru-get-order-diagnostic-live-v1"
MODEL = "ai-sage/GigaChat3-10B-A1.8B"
BASE = Path("/var/lib/ai-agents-qa-demo")
LEGACY = Path("/etc/ai-agents-qa-demo/cloud-live-1ef1642dfe24")
LOG = "kt4-live-evidence-1ef1642dfe24"
STATE = "kt4-cloud-live-v1"
SECOND = "kt4-attest-v2-1ef1642dfe24"
SLOT = "kt4-attest-v3-slot-2"
# No operator-provided switch, env, first-run enrollment or remote sender.
OWNER_GRANT = None
ROOT = 0
USER = 10003


def need(ok):
    if not ok:
        raise RuntimeError("blocked")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        + b"\n"
    )


def unique(items):
    out = {}
    for k, v in items:
        need(k not in out)
        out[k] = v
    return out


def parse(data):
    return json.loads(data, object_pairs_hook=unique)


def ext4(fd):
    lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    [mount] = [line.split()[1] for line in lines if line.startswith("mnt_id:")]
    [entry] = [
        line
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
        if line.split()[0] == mount
    ]
    need(
        entry.split(" - ", 1)[1].split()[0] == "ext4"
        and "rw" in entry.split()[5].split(",")
    )
    return mount


def identity(s):
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def check_node(fd, parent, name, owner, directory):
    s = os.fstat(fd)
    need(
        (s.st_uid, s.st_gid) == owner
        and stat.S_IMODE(s.st_mode) == (0o700 if directory else 0o600)
    )
    need(
        stat.S_ISDIR(s.st_mode)
        if directory
        else stat.S_ISREG(s.st_mode) and s.st_nlink == 1
    )
    need(os.path.samestat(s, os.stat(name, dir_fd=parent, follow_symlinks=False)))
    need(s.st_dev == os.fstat(parent).st_dev and ext4(fd) == ext4(parent))
    return s


@contextlib.contextmanager
def folder(parent, name, owner=None):
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NOATIME, dir_fd=parent)
    try:
        uid = ROOT if owner is None else owner
        check_node(fd, parent, name, (uid, uid), True)
        yield fd
        check_node(fd, parent, name, (uid, uid), True)
    finally:
        os.close(fd)


def read(parent, name, owner=None):
    uid = ROOT if owner is None else owner
    fd = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME, dir_fd=parent
    )
    with os.fdopen(fd, "rb") as f:
        before = check_node(fd, parent, name, (uid, uid), False)
        need(before.st_size <= 4_000_000)
        raw = f.read(4_000_001)
        after = check_node(fd, parent, name, (uid, uid), False)
        need(
            len(raw) == before.st_size
            and identity(before) == identity(after)
            and before.st_atime_ns == after.st_atime_ns
        )
        return raw, identity(after) + [digest(raw), after.st_atime_ns]


def put(fd, name, raw):
    out = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
    )
    with os.fdopen(out, "wb", buffering=0) as f:
        check_node(out, fd, name, (ROOT, ROOT), False)
        need(f.write(raw) == len(raw))
        os.fsync(out)
    os.fsync(fd)
    need(read(fd, name)[0] == raw)


def first(log):
    fixed = {"dns-attempt", "tls-attempt", "dns", "tls"}
    logs = {
        name for name in os.listdir(log) if re.fullmatch(r"(dns|tls)-.*\.log", name)
    }
    need(all(any(n.startswith(p) for n in logs) for p in ("dns-", "tls-")))
    entries = {n: read(log, n)[1] for n in fixed | logs}
    need(digest(encode({k: v[:6] for k, v in entries.items()})) == V1)
    return entries


def terminal(obj, sha, permit, category):
    need(isinstance(obj, dict) and "category" in obj)
    need(
        obj["category"] == category
        and obj["mode"] == "live"
        and obj["reserve"] == "HELD_FULL"
    )
    need(
        obj["profile"] == PROFILE
        and obj["code_sha"] == sha
        and obj["permit_id"] == permit
        and obj["body_sha256"] == BODY
    )
    need(
        [obj[k] for k in ("max_input_tokens", "max_output_tokens", "deadline_ms")]
        == [1536, 128, 30000]
    )


def history(base, log):
    rows = first(log)

    def capture(fd, prefix, name, owner=None):
        data, rows[prefix + name] = read(fd, name, owner)
        return data

    need(capture(log, "", "attempt") == (PERMIT + "\n").encode())
    need(
        parse(capture(log, "", "original")) == CID
        and parse(capture(log, "", "image")) == IID
    )
    legacy_dirs = parse(capture(log, "", "dirs"))
    route = capture(log, "", "route.allow")
    with (
        folder(base, STATE) as old,
        folder(old, "state", USER) as state,
        folder(old, "control", USER) as control,
    ):
        need(legacy_dirs == [identity(os.fstat(fd))[:2] for fd in (state, control)])
        need(set(os.listdir(state)) == {"spent.jsonl", "result.jsonl"})
        for name, category, ms in (
            ("spent.jsonl", "SPENT", 0),
            ("result.jsonl", "UNKNOWN", 1047),
        ):
            obj = parse(capture(state, "state/", name, USER))
            terminal(obj, OLD, PERMIT, category)
            need(
                obj["duration_ms"] == ms
                and all(
                    obj[k] is None
                    for k in (
                        "model_id",
                        "response_sha256",
                        "input_tokens",
                        "output_tokens",
                    )
                )
            )
        live = capture(control, "control/", "live.allow", USER)
        # Never open service.key, not even for hashing.
    with (
        folder(base, SECOND) as v2,
        folder(v2, "cycles") as cycles,
        folder(cycles, CYCLE) as cycle,
    ):
        need(digest(capture(v2, "v2/", "attest.py")) == V2_HASH)
        need(
            capture(v2, "v2/", "ready") == encode([V1, V2_HASH, OLD, CID, IID, CONFIG])
        )
        files = {name: capture(cycle, "cycle/", name) for name in os.listdir(cycle)}
        for action, status in (
            ("attest", "PASS"),
            ("authorize", "PASS"),
            ("once", "FAIL"),
        ):
            matched = [
                v
                for k, v in files.items()
                if k.startswith(action + "-") and k.endswith(".log")
            ]
            need(
                any((status + " " + action).encode() in v.splitlines() for v in matched)
            )
        dns, tls = files["dns"], files["tls"]
        address = parse(dns)["selected"]
        need(
            parse(dns)["id"] == parse(tls)["id"] == CYCLE
            and parse(tls)["ip"] == address
            and address in parse(dns)["ips"]
        )
        need(parse(files["dns-attempt"])[:2] == [CYCLE, address])
        need(
            files["tls-attempt"] == encode([CYCLE, address, digest(dns)])
            and parse(tls)["dns"] == digest(dns)
        )
        need(files["complete"] == encode([CYCLE, digest(dns), digest(tls)]))
        record = {
            "id": CYCLE,
            "ip": address,
            "cert": parse(tls)["cert"],
            "dns": digest(dns),
            "tls": digest(tls),
        }
        exp = int(live.split()[-1])
        need(
            live
            == f"AUTHORIZE_ONCE {PROFILE} {PERMIT} {OLD} {MODEL} https://foundation-models.api.cloud.ru/v1/chat/completions {BODY} 1536 128 30 {exp}\n".encode()
        )
        need(
            route
            == encode(
                {
                    "record": record,
                    "slot": CID,
                    "image": IID,
                    "product": OLD,
                    "permit": PERMIT,
                    "exp": exp,
                    "port": 443,
                    "package": V2_HASH,
                    "body": BODY,
                }
            )
        )
        armed = parse(files["armed"])
        need(
            isinstance(armed, list)
            and len(armed) == 5
            and armed[0] == digest(route)
            and all(type(n) is int and n > 0 for n in armed[1:])
            and encode(armed) == files["armed"]
        )
    return digest(encode(rows))


@contextlib.contextmanager
def locked(base):
    with folder(base, LOG) as log:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield log
        finally:
            fcntl.flock(log, fcntl.LOCK_UN)


def installation(base, log, snapshot, code, relay, install=False, *, armed=False):
    need(digest(relay) == HOST and history(base, log) == snapshot)
    if install and SLOT not in os.listdir(base):
        os.mkdir(SLOT, 0o700, dir_fd=base)
        os.fsync(base)
    with folder(base, SLOT) as slot:
        seal = encode(
            [PRODUCT, digest(code), HOST, snapshot, identity(os.fstat(slot))[:2], V2]
        )
        expected = {"attest.py": code, "host.py": relay, "ready": seal}
        names = set(os.listdir(slot))
        allowed = set(expected) | ({"armed"} if armed else set())
        if not install:
            need(names == allowed)
        if install:
            need(not armed)
            # Prefix recovery only. Never recreate marker files or repair partial bytes.
            need(names in [set(list(expected)[:i]) for i in range(4)])
            os.fsync(base)
        for name, data in expected.items():
            if install and name not in names:
                put(slot, name, data)
            need(read(slot, name)[0] == data)
            if install:
                with contextlib.closing(
                    os.fdopen(
                        os.open(name, os.O_NOFOLLOW | os.O_NOATIME, dir_fd=slot), "rb"
                    )
                ) as f:
                    os.fsync(f.fileno())
                os.fsync(slot)
        need(history(base, log) == snapshot and set(os.listdir(slot)) == allowed)
        return seal


def valid_id(value):
    parsed = uuid.UUID(value)
    need(parsed.version == 4 and str(parsed) == value)


def verify_binding(grant, observed, seal):
    # A separately reviewed release must pin the exact owner grant and
    # supply observations from its trusted Docker/attestation verifier.
    need(OWNER_GRANT is not None and digest(encode(grant)) == OWNER_GRANT)
    need(
        grant["seal"] == digest(seal)
        and grant["product"] == PRODUCT
        and grant["body"] == BODY
    )
    need(grant["cid"] != CID and grant["iid"] != IID and grant["compose"] != CONFIG)
    for field in ("cid", "compose", "network"):
        need(re.fullmatch("[0-9a-f]{64}", grant[field]))
    need(re.fullmatch("sha256:[0-9a-f]{64}", grant["iid"]))
    for key in ("cycle", "permit"):
        valid_id(grant[key])
    need(len({grant["cycle"], grant["permit"], CYCLE, PERMIT}) == 4)
    need(encode(grant) == encode(observed))
    need(35 <= grant["expires"] - time.time() <= 180)
    return encode([digest(seal), OWNER_GRANT])


FAILURES = frozenset(
    [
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
        "HTTP_STATUS",
        "UNCLASSIFIED",
        "UNEXPECTED",
        "RECEIPT",
    ]
)


def outcome(result, rc, stdout, relay, permit):
    need(relay in (None, "client_closed"))
    category = result["category"]
    terminal(result, PRODUCT, permit, category)
    need(
        category
        in {"UNKNOWN", "UNKNOWN_USAGE", "REJECTED", "PROPOSAL_VALID", "TIMEOUT"}
        or re.fullmatch("CLOUD_HTTP_(401|403|429|5[0-9]{2})", category)
    )
    ms = result["duration_ms"]
    need(type(ms) is int and 0 <= ms <= 60000)
    safe = {"category": category, "duration_ms": ms, "spent": True}
    if "http_status" in result:
        status = result["http_status"]
        need(type(status) is int and 100 <= status <= 599)
        safe["http_status"] = status
    if category == "PROPOSAL_VALID":
        need(
            rc == 0
            and stdout == b"PROPOSAL_VALID\n"
            and ms < 30000
            and safe.get("http_status") == 200
        )
        need(
            result["model_id"] == MODEL
            and re.fullmatch("[0-9a-f]{64}", result["response_sha256"])
        )
        for field, limit in (("input_tokens", 1536), ("output_tokens", 128)):
            need(type(result[field]) is int and 0 < result[field] <= limit)
        need("failure_code" not in result)
    else:
        need(rc == 1 and stdout == (category + "\n").encode())
        if category == "UNKNOWN":
            need(result["failure_code"] in FAILURES)
            safe["failure_code"] = result["failure_code"]
    return safe


def exercise(base, snapshot, code, relay, grant, observe, dispatch, *, prepare=False):
    """Offline integration boundary. No live implementation of either callback."""
    with locked(base) as log:
        seal = installation(base, log, snapshot, code, relay, armed=not prepare)
        with folder(base, SLOT) as slot:
            names = set(os.listdir(slot))
            required = {"host.py", "attest.py", "ready"}
            need(names == required if prepare else names == required | {"armed"})
            token = verify_binding(grant, observe(), seal)
            if prepare:
                put(slot, "armed", token)
                return
            need(read(slot, "armed")[0] == token and history(base, log) == snapshot)
            need(verify_binding(grant, observe(), seal) == token)
            deadline = time.monotonic() + 30
            put(slot, "attempt", token)
            safe = {"spent": True, "category": "UNKNOWN", "failure_code": "UNEXPECTED"}
            try:
                need(time.monotonic() < deadline)
                closed, rc, stdout, result = dispatch(deadline)
                if closed == "client_closed":
                    put(slot, "relay", encode({"failure_code": "CLIENT_CLOSED"}))
                need(time.monotonic() < deadline)
                safe = outcome(result, rc, stdout, closed, grant["permit"])
            except TimeoutError:
                safe = {"spent": True, "category": "TIMEOUT"}
            except Exception:  # noqa: BLE001 - no untrusted exception text in evidence
                safe = {
                    "spent": True,
                    "category": "UNKNOWN",
                    "failure_code": "UNEXPECTED",
                }
            need(history(base, log) == snapshot)
            put(slot, "outcome", encode(safe))
            return safe


@contextlib.contextmanager
def trusted(path):
    need(path.is_absolute() and ".." not in path.parts)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NOATIME
    with contextlib.ExitStack() as stack:
        fd = os.open("/", flags)
        stack.callback(os.close, fd)
        for part in path.parts[1:]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
            s = os.fstat(fd)
            need(s.st_uid == 0 and not s.st_mode & 0o022)
        ext4(fd)
        yield fd


def inspect_legacy():
    # Select identity only. Never request Env, exec a process or start anything.
    fields = [
        ".Id",
        ".Image",
        ".State.Status",
        ".HostConfig.NetworkMode",
        "json .HostConfig.PortBindings",
        ".Config.User",
        'index .Config.Labels "org.opencontainers.image.revision"',
        'index .Config.Labels "com.docker.compose.project"',
    ]
    cmd = [
        "/usr/bin/docker",
        "--config",
        "/sys/kt4-v3-no-docker-config",
        "--host",
        "unix:///var/run/docker.sock",
        "container",
        "inspect",
        "--format",
        " ".join("{{" + f + "}}" for f in fields),
        CID,
    ]
    result = subprocess.run(
        cmd,
        env={"HOME": "/root", "PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=8,
        check=True,
    )
    values = result.stdout.decode("ascii").split()
    need(len(values) == 8 and values[:4] == [CID, IID, "running", "none"])
    need(
        values[4] in ("{}", "null")
        and values[5:] == ["10003:10003", OLD, "qa-kt4-cloudru-live"]
    )


def main(args):
    need(
        sys.platform == "linux"
        and sys.version_info[:2] == (3, 12)
        and sys.flags.isolated
        and sys.dont_write_bytecode
    )
    need(os.geteuid() == os.getegid() == 0)
    os.umask(0o077)
    action, *params = args
    need(len(params) == {"audit": 0, "install": 1, "check": 1}[action])
    with trusted(BASE) as base, trusted(LEGACY) as legacy, locked(base) as log:
        need(
            read(legacy, "host.py")[1][5] == OLD_HOST
            and read(legacy, "resolved.json")[1][5] == CONFIG
        )
        need(not os.path.lexists("/sys/kt4-v3-no-docker-config"))
        inspect_legacy()
        snapshot = history(base, log)
        if action == "audit":
            need(history(base, log) == snapshot)
            print("history_sha256=" + snapshot)
        else:
            need(params == [snapshot])
            installation(
                base,
                log,
                snapshot,
                globals()["SOURCE"],
                globals()["RELAY_SOURCE"],
                action == "install",
            )
    print("PASS " + action + " live=BLOCKED")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except BaseException:  # noqa: BLE001 - privileged boundary
        sys.exit("FAIL blocked")
