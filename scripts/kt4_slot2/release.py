"""Host-only second diagnostic. Loaded from the verified delivery buffer."""

import base64
import contextlib
import getpass
import hmac
import ipaddress
import os
import re
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
import uuid
import warnings
from pathlib import Path

# Bound by the isolated launcher, never resolved from PYTHONPATH or environment.
v = globals().get("V3")
pipe = globals().get("PIPE")
bundle = globals().get("BUNDLE")
HISTORY = "33329565f4b9b5e68f79c4cd8fb357ceec28d1bf77f82e1bb7953700a6683d0d"
ROOT = Path("/var/lib/ai-agents-qa-demo/kt4-cloud-slot2")
STATE = ROOT / "state"
RELAY = ROOT / "relay"
HOST = "foundation-models.api.cloud.ru"
TAG = "qa-kt4-slot2:bdab9369784f"
IMAGE = "sha256:e440a4621cc91f0d0b421c25988dc6506b9ae34c788e616565bf58d312bd3458"
COMPOSE = "506efe08a13364be5f7ab9d0b1936d13b2ee9cab85a9777e03b5b7a63b77ae11"
UID = 10004
PROJECT = "qa-kt4-cloudru-slot2"
NAME = PROJECT + "-probe"
DOCKER = [
    "/usr/bin/docker",
    "--config",
    "/sys/kt4-v3-no-docker-config",
    "--host",
    "unix:///var/run/docker.sock",
]
EXEC = ["/app/.venv/bin/python", "-B", "/app/worker.py"]
NS = "kt4-cloud-slot2-v1"
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C.UTF-8"}
SIGNALS = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP}


def need(test):
    if not test:
        raise RuntimeError("blocked")


def read(fd, name):
    return v.read(fd, name)[0]


def fetch(fd, name):
    raw = read(fd, name)
    obj = v.parse(raw)
    need(raw == v.encode(obj))
    return obj


def put(fd, name, obj):
    v.put(fd, name, v.encode(obj))


def run(args, timeout=25, data=None):
    return subprocess.run(
        args,
        env=ENV,
        timeout=timeout,
        check=True,
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ).stdout


def docker(*args):
    return run([*DOCKER, *args]).decode().strip()


def clock():
    return [
        time.time(),
        time.clock_gettime(time.CLOCK_BOOTTIME),
        Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    ]


def age(start, limit):
    now = clock()
    wall, elapsed = now[0] - start[0], now[1] - start[1]
    need(
        now[2] == start[2]
        and 0 <= min(wall, elapsed)
        and max(wall, elapsed) < limit
        and abs(wall - elapsed) <= 2
    )
    return max(wall, elapsed)


def audit(base, log):
    with v.trusted(v.LEGACY) as legacy:
        need(
            v.read(legacy, "host.py")[1][5] == v.OLD_HOST
            and v.read(legacy, "resolved.json")[1][5] == v.CONFIG
        )
    v.inspect_legacy()
    return v.digest(v.installation(base, log, HISTORY, bundle["v3"], bundle["pipe"]))


def signers(public):
    key = base64.b64decode(public, validate=True)
    need(len(key) == 51 and key.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 "))
    need(base64.b64encode(key).decode() == public)
    return f'owner namespaces="{NS}" ssh-ed25519 {public}\n'.encode()


def mounts(fd):
    rows = []
    for name, owner, mode in (("state", (UID, UID), 0o700), ("relay", (0, UID), 0o710)):
        f = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            s = os.fstat(f)
            need(
                (s.st_uid, s.st_gid) == owner
                and stat.S_IMODE(s.st_mode) == mode
                and v.ext4(f) == v.ext4(fd)
            )
            rows.append(v.identity(s)[:2])
        finally:
            os.close(f)
    return rows


def setup(base, seal, public):
    need(v.digest(bundle["compose"]) == COMPOSE)
    signer = signers(public)
    if ROOT.name not in os.listdir(base):
        os.mkdir(ROOT.name, 0o700, dir_fd=base)
        os.fsync(base)
    with v.folder(base, ROOT.name) as fd:
        names = ["owners", "compose.yaml", "state", "relay", "installed"]
        need(set(os.listdir(fd)) in [set(names[:n]) for n in range(len(names) + 1)])
        os.fsync(base)
        for name, blob in (("owners", signer), ("compose.yaml", bundle["compose"])):
            if name not in os.listdir(fd):
                v.put(fd, name, blob)
            need(read(fd, name) == blob)
            with os.fdopen(
                os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb"
            ) as f:
                os.fsync(f.fileno())
        for name in ("state", "relay"):
            if name not in os.listdir(fd):
                os.mkdir(name, 0o700, dir_fd=fd)
                with contextlib.ExitStack() as stack:
                    child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, child)
                    os.fchown(child, UID if name == "state" else 0, UID)
                    os.fchmod(child, 0o700 if name == "state" else 0o710)
                    os.fsync(child)
                os.fsync(fd)
        empty(fd)
        config = installation(fd, seal)
        if "installed" not in os.listdir(fd):
            put(fd, "installed", config)
        need(fetch(fd, "installed") == config and set(os.listdir(fd)) == set(names))
        print(
            "installed_sha256="
            + v.digest(read(fd, "installed"))
            + " owners_sha256="
            + config["owner"]
        )
        os.fsync(fd)


def installation(fd, seal):
    need(
        read(fd, "compose.yaml") == bundle["compose"]
        and v.digest(bundle["compose"]) == COMPOSE
    )
    return {
        "release": bundle["sha"],
        "owner": v.digest(read(fd, "owners")),
        "source": bundle["digest"],
        "history": HISTORY,
        "v3": seal,
        "compose": COMPOSE,
        "image": IMAGE,
        "mounts": mounts(fd),
        "root": v.identity(os.fstat(fd))[:2],
    }


def empty(fd):
    need("attempt" not in os.listdir(fd))
    with v.folder(fd, "state", UID) as state:
        need(not os.listdir(state))
    need(not os.listdir(RELAY))


def isolated(row, cid):
    need(
        re.fullmatch("[0-9a-f]{64}", cid)
        and cid != v.CID
        and row["Id"] == cid
        and row["Image"] == IMAGE
        and IMAGE != v.IID
    )
    c, h, n = row["Config"], row["HostConfig"], row["NetworkSettings"]
    labels = c["Labels"]
    need(row["Name"] == "/" + NAME and c["Image"] == TAG and c["User"] == "10004:10004")
    need(
        labels["org.opencontainers.image.revision"] == v.PRODUCT
        and labels["io.kt4.purpose"] == "diagnostic-slot2"
    )
    need(
        labels["com.docker.compose.project"] == PROJECT
        and labels["com.docker.compose.service"] == "probe"
    )
    need(
        c["Entrypoint"] == ["/usr/bin/sleep"]
        and c["Cmd"] == ["infinity"]
        and not c.get("Healthcheck")
    )
    need(
        h["NetworkMode"] == "none"
        and set(n.get("Networks") or {}) <= {"none"}
        and not n.get("Ports")
        and not h["PortBindings"]
        and not h["PublishAllPorts"]
        and not c.get("ExposedPorts")
    )
    need(
        h["ReadonlyRootfs"]
        and not h["Privileged"]
        and not h["AutoRemove"]
        and not h["CapAdd"]
        and h["CapDrop"] == ["ALL"]
        and h["SecurityOpt"] in (["no-new-privileges:true"], ["no-new-privileges"])
        and h["RestartPolicy"]["Name"] == "no"
        and not h.get("PidMode")
        and h.get("IpcMode") in ("private", "")
    )
    need(
        not any(
            h.get(k)
            for k in ("Devices", "DeviceRequests", "GroupAdd", "Tmpfs", "VolumesFrom")
        )
    )
    need(any(u == {"Name": "core", "Soft": 0, "Hard": 0} for u in h["Ulimits"]))
    expected = {
        (str(STATE), "/var/lib/kt4-second", True),
        (str(RELAY), "/run/kt4-cloud-live", False),
    }
    need(
        len(row["Mounts"]) == 2
        and {(m["Source"], m["Destination"], m["RW"]) for m in row["Mounts"]}
        == expected
    )
    need(
        all(
            m["Type"] == "bind" and m["Propagation"] == "rprivate"
            for m in row["Mounts"]
        )
    )


def inspect(cid):
    need(re.fullmatch("[0-9a-f]{64}", cid) and cid != v.CID)
    (row,) = v.parse(docker("container", "inspect", cid))
    isolated(row, cid)
    return row


def inventory(cid=None):
    import grp
    import pwd

    need(not any(x.pw_uid == UID or x.pw_gid == UID for x in pwd.getpwall()))
    need(not any(g.gr_gid == UID for g in grp.getgrall()))
    ids = docker("ps", "-a", "--no-trunc", "--quiet").splitlines()
    for other in ids:
        need(re.fullmatch("[0-9a-f]{64}", other))
        if other == cid:
            continue
        fields = '[{{json .Name}},{{json .Config.User}},{{json (index .Config.Labels "com.docker.compose.project")}},{{json .Mounts}}]'
        name, user, project, binds = v.parse(
            docker("container", "inspect", "--format", fields, other)
        )
        need(name != "/" + NAME and project != PROJECT)
        need(str(UID) not in (user or "").split(":"))
        for mount in binds or []:
            if mount["Type"] == "bind":
                src = Path(mount["Source"]).resolve()
                need(not (src.is_relative_to(ROOT) or ROOT.is_relative_to(src)))


def runtime(fd, active=True):
    cid = fetch(fd, "cid")
    inventory(cid)
    (image,) = v.parse(docker("image", "inspect", TAG))
    need(
        image["Id"] == IMAGE
        and image["Architecture"] == "amd64"
        and image["Os"] == "linux"
    )
    row = inspect(cid)
    need(row["Config"]["Env"] == image["Config"]["Env"])
    if active:
        need(row["State"]["Status"] == "running" and row["State"]["Running"])
        need(v.parse(docker("exec", cid, *EXEC, "check")) == mounts(fd))
    return row


def create(fd):
    empty(fd)
    need("cid" not in os.listdir(fd))
    inventory()
    need(docker("image", "inspect", "--format", "{{.Id}}", TAG) == IMAGE)
    need("create-start" not in os.listdir(fd))
    put(fd, "create-start", IMAGE)
    args = [
        "compose",
        "-p",
        PROJECT,
        "--env-file",
        "/dev/null",
        "-f",
        str(ROOT / "compose.yaml"),
    ]
    docker(*args, "create", "--no-recreate", "--no-build", "--pull", "never", "probe")
    cid = docker("container", "inspect", "--format", "{{.Id}}", NAME)
    need(inspect(cid)["State"]["Status"] == "created")
    put(fd, "cid", cid)
    print("cid=" + cid)


def challenge(fd, ip, cycle, permit, stamp):
    need(str(ipaddress.IPv4Address(ip)) == ip and ipaddress.IPv4Address(ip).is_global)
    for value in (cycle, permit):
        v.valid_id(value)
    need(
        len({cycle, permit, v.CYCLE, v.PERMIT, "0d45dcf0-8b8d-490b-ab68-6a8729c282ea"})
        == 5
    )
    return {
        "purpose": NS,
        "cycle": cycle,
        "permit": permit,
        "ip": ip,
        "created": stamp,
        "endpoint": "https://" + HOST + "/v1/chat/completions",
        "model": v.MODEL,
        "body_sha256": v.BODY,
        "limits": [1536, 128, 30],
        "post": 1,
        "retry": False,
        "fallback": False,
        "execute": False,
        "tool": "get_order",
        "tool_choice": "auto",
        "max_key_rub": 1,
        "reserve_estimate_rub": "0.03",
        "cid": fetch(fd, "cid"),
        "image": IMAGE,
        "compose": COMPOSE,
        "product": v.PRODUCT,
        "history": HISTORY,
        "release": bundle["sha"],
        "installed": v.digest(read(fd, "installed")),
    }


def current(fd):
    data = fetch(fd, "challenge")
    age(data["created"], 3600)
    need(
        data
        == challenge(fd, data["ip"], data["cycle"], data["permit"], data["created"])
    )
    return data


def verify_signature(public, signature, raw):
    need(
        0 < len(signature) < 2048
        and signature.startswith(b"-----BEGIN SSH SIGNATURE-----")
    )
    with contextlib.ExitStack() as stack:
        paths = []
        for data in (public, signature):
            file = stack.enter_context(os.fdopen(os.memfd_create("approval"), "w+b"))
            file.write(data)
            file.seek(0)
            paths.append(f"/proc/{os.getpid()}/fd/{file.fileno()}")
        run(
            [
                "/usr/bin/ssh-keygen",
                "-Y",
                "verify",
                "-f",
                paths[0],
                "-I",
                "owner",
                "-n",
                NS,
                "-s",
                paths[1],
            ],
            6,
            raw,
        )


def approved(fd):
    data = current(fd)
    verify_signature(read(fd, "owners"), read(fd, "signed"), v.encode(data))
    return data


def dns(fd):
    grant = approved(fd)
    need("dns-begin" not in os.listdir(fd))
    put(fd, "dns-begin", grant["cycle"])
    answers = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
    need(grant["ip"] in {r[4][0] for r in answers})
    put(fd, "dns", [grant["cycle"], grant["ip"], clock()])


def address(fd):
    grant = approved(fd)
    cycle, ip, stamp = fetch(fd, "dns")
    need(
        cycle == grant["cycle"]
        and ip == grant["ip"]
        and fetch(fd, "dns-begin") == cycle
    )
    age(stamp, 900)
    return ip


def tls(fd):
    ip = address(fd)
    binding = v.digest(read(fd, "dns"))
    put(fd, "tls-begin", binding)
    context = ssl.create_default_context()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
        raw.settimeout(8)
        raw.connect((ip, 443))
        with context.wrap_socket(raw, server_hostname=HOST) as secure:
            cert = v.digest(secure.getpeercert(binary_form=True))
    need(address(fd) == ip)
    put(fd, "tls", [binding, cert, clock()])
    print("certificate_sha256=" + cert)


def attested(fd):
    ip = address(fd)
    binding, cert, stamp = fetch(fd, "tls")
    need(
        binding == fetch(fd, "tls-begin") == v.digest(read(fd, "dns"))
        and re.fullmatch("[0-9a-f]{64}", cert)
    )
    age(stamp, 600)
    return ip, v.digest(
        b"".join(read(fd, n) for n in ("challenge", "signed", "dns", "tls"))
    )


def hidden():
    import termios

    warnings.simplefilter("error", getpass.GetPassWarning)
    tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    try:
        need(os.isatty(tty) and os.tcgetpgrp(tty) == os.getpgrp())
        original = termios.tcgetattr(tty)
        try:
            quiet = original.copy()
            quiet[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(tty, termios.TCSAFLUSH, quiet)
            need(not termios.tcgetattr(tty)[3] & (termios.ECHO | termios.ECHONL))
            raw = getpass.getpass("New service key (hidden) > ").encode("ascii") + b"\n"
        finally:
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
            try:
                termios.tcsetattr(tty, termios.TCSAFLUSH, original)
                need(termios.tcgetattr(tty) == original)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    finally:
        os.close(tty)
    need(len(raw) <= 4096 and re.fullmatch(rb"[A-Za-z0-9._~+/-]+=*\n", raw))
    return raw


def different(base, raw):
    # Host-only equality test with O_NOATIME, never copied to the second container.
    with (
        v.folder(base, v.STATE) as old,
        v.folder(old, "control", v.USER) as ctl,
        v.folder(base, v.SECOND) as previous,
        v.folder(previous, "cycles") as cycles,
        v.folder(cycles, v.CYCLE) as cycle,
    ):
        prior, meta = v.read(ctl, "service.key", v.USER)
        need(fetch(cycle, "armed")[1:] == [meta[0], meta[1], meta[4], meta[3]])
        need(not hmac.compare_digest(raw.rstrip(b"\n"), prior.rstrip(b"\n")))


def listen(path, uid):
    listener = socket.socket(socket.AF_UNIX)
    try:
        listener.bind(str(path))
        os.chown(path, uid, uid, follow_symlinks=False)
        os.chmod(path, 0o600)
        listener.listen(1)
        return listener
    except BaseException:
        listener.close()
        raise


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def credentials(conn):
    return struct.unpack(
        "3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )


def broker(listener, raw, token, deadline):
    # No API key on disk, command line, Docker API, or in the environment.
    with listener:
        print("READY key (keep this terminal open)", flush=True)
        for phase in ("authorize", "once"):
            listener.settimeout(remaining(deadline))
            with listener.accept()[0] as peer:
                need(credentials(peer)[1:] == (0, 0))
                peer.settimeout(min(3, remaining(deadline)))
                need(peer.makefile("rb").read(128) == (phase + token).encode())
                remaining(deadline)
                peer.sendall(b"ready" if phase == "authorize" else raw)


def custody(fd, phase, token):
    pid, ino, bound, start = fetch(fd, "holder")
    need(bound == token and (ROOT / "hold.sock").lstat().st_ino == ino)
    age(start, 180)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(3)
        conn.connect(str(ROOT / "hold.sock"))
        need(credentials(conn) == (pid, 0, 0))
        conn.sendall((phase + token).encode())
        conn.shutdown(socket.SHUT_WR)
        raw = conn.makefile("rb").read(4097)
        if phase == "authorize":
            need(raw == b"ready")
            return None
        need(len(raw) <= 4096 and re.fullmatch(rb"[A-Za-z0-9._~+/-]+=*\n", raw))
        return raw


def authorize(fd):
    _, token = attested(fd)
    custody(fd, "authorize", token)
    put(fd, "authorized", [token, clock(), v.digest(read(fd, "holder"))])


def permit(fd):
    ip, token = attested(fd)
    bound, start, holder = fetch(fd, "authorized")
    need(bound == token and holder == v.digest(read(fd, "holder")))
    age(start, 145)
    age(fetch(fd, "holder")[3], 145)
    age(fetch(fd, "dns")[2], 865)
    age(fetch(fd, "tls")[2], 565)
    age(fetch(fd, "challenge")["created"], 3565)
    return ip, token


def report(fd, token, rc=None, output=None):
    with v.folder(fd, "state", UID) as state:
        expected = {
            "spent": True,
            "reserve": "HELD_FULL",
            "approval_sha256": token,
            "body_sha256": v.BODY,
        }
        need(
            v.read(state, "spent.jsonl", UID)[0]
            == v.encode({**expected, "category": "SPENT"})
        )
        if rc is None:
            need(os.listdir(state) == ["spent.jsonl"])
            return
        need(set(os.listdir(state)) == {"spent.jsonl", "result.jsonl"})
        raw = v.read(state, "result.jsonl", UID)[0]
    data = v.parse(raw)
    need(
        raw == v.encode(data)
        and all(data[k] == x and type(data[k]) is type(x) for k, x in expected.items())
    )
    need(
        set(data)
        <= set(expected)
        | {
            "category",
            "duration_ms",
            "receipt",
            "response_sha256",
            "failure_code",
            "http_status",
            "input_tokens",
            "output_tokens",
        }
    )
    category = data["category"]
    need(
        type(data["receipt"]) is bool and ("response_sha256" in data) == data["receipt"]
    )
    if data["receipt"]:
        need(
            data.get("http_status") == 200
            and re.fullmatch("[a-f0-9]{64}", data["response_sha256"])
        )
    if "input_tokens" in data or "output_tokens" in data:
        need(data["receipt"])
        for name, limit in (("input_tokens", 1536), ("output_tokens", 128)):
            need(type(data[name]) is int and 0 < data[name] <= limit)
    need(
        data["failure_code"] in v.FAILURES
        if category == "UNKNOWN"
        else data["failure_code"] == "NONE"
    )
    if category.startswith("CLOUD_HTTP_"):
        need(data.get("http_status") == int(category[11:]))
    # Reuse v3's strict terminal validator. Metadata below comes from the
    # verified envelope, not untrusted body fields or stdout.
    result = {
        **data,
        "mode": "live",
        "code_sha": v.PRODUCT,
        "permit_id": token,
        "profile": v.PROFILE,
        "max_input_tokens": 1536,
        "max_output_tokens": 128,
        "deadline_ms": 30000,
        "model_id": v.MODEL if data["receipt"] else None,
    }
    if category != "UNKNOWN":
        del result["failure_code"]
    if rc == "snapshot":
        # Schema validation only. No assertion about actual process exit.
        rc = int(category != "PROPOSAL_VALID")
        output = (category + "\n").encode()
    v.outcome(result, rc, output, None, token)
    return data


def accept(listener, pid, deadline):
    listener.settimeout(remaining(deadline))
    conn = listener.accept()[0]
    try:
        peer, user, group = credentials(conn)
        need(peer > 0 and user == group == UID)
        for namespace in ("net", "pid", "mnt"):
            need(
                os.path.samefile(
                    f"/proc/{peer}/ns/{namespace}", f"/proc/{pid}/ns/{namespace}"
                )
            )
        conn.settimeout(remaining(deadline))
        return conn
    except BaseException:
        conn.close()
        raise


def transmit(fd, row, ip, token, deadline):
    raw = custody(fd, "once", token)
    pid = row["State"]["Pid"]
    with (
        listen(RELAY / "secret.sock", UID) as secret,
        listen(RELAY / "egress.sock", UID) as gateway,
    ):
        args = [*DOCKER, "exec", row["Id"], *EXEC, "run", token, str(deadline)]
        process = subprocess.Popen(
            args,
            env=ENV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        with accept(secret, pid, deadline) as worker:
            peer = credentials(worker)
            need(worker.makefile("rb").read(64) == token.encode())
            report(fd, token)
            worker.sendall(raw)
            del raw
        with accept(gateway, pid, deadline) as client:
            need(credentials(client) == peer)
            report(fd, token)
            need(attested(fd) == (ip, token))
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
                server.settimeout(min(8, remaining(deadline)))
                server.connect((ip, 443))
                relay = pipe(client, server, deadline)
    output, _ = process.communicate(timeout=remaining(deadline))
    need(relay in (None, "client_closed"))
    data = report(fd, token, process.returncode, output)
    remaining(deadline)
    return data, relay


def expire(*_):
    raise TimeoutError


def once(fd, row):
    empty(fd)
    ip, token = permit(fd)
    need(row["Id"] == fetch(fd, "cid"))
    deadline = time.monotonic() + 30
    put(fd, "attempt", token)
    signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, remaining(deadline))
        data, relay = transmit(fd, row, ip, token, deadline)
        remaining(deadline)
        result = {
            "report": v.digest(v.encode(data)),
            "category": data["category"],
            "relay": relay,
        }
    except BaseException as exc:
        overdue = time.monotonic() >= deadline
        reason = (
            "DEADLINE"
            if overdue
            else "CHANNEL"
            if isinstance(exc, OSError)
            else "UNCONFIRMED"
        )
        result = {
            "category": "TIMEOUT" if overdue else "UNKNOWN",
            "failure_code": reason,
            "duration_ms": int((time.monotonic() - deadline + 30) * 1000),
            "reserve": "HELD_FULL",
            "receipt": False,
        }
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    put(fd, "terminal", result)
    print("category=" + result["category"] + " reserve=HELD_FULL")
    need(result["category"] == "PROPOSAL_VALID")


def status(fd):
    token = fetch(fd, "attempt")
    need(token == fetch(fd, "authorized")[0])
    print("attempt=spent reserve=HELD_FULL")
    result = fetch(fd, "terminal") if "terminal" in os.listdir(fd) else {}
    if "report" not in result:
        if result:
            need(
                result["category"] in ("UNKNOWN", "TIMEOUT")
                and result["failure_code"] in ("DEADLINE", "CHANNEL", "UNCONFIRMED")
            )
            need(type(result["duration_ms"]) is int and result["duration_ms"] >= 0)
            print(
                "host="
                + result["category"]
                + " failure_code="
                + result["failure_code"]
                + " duration_ms="
                + str(result["duration_ms"])
            )
        else:
            print("host=UNKNOWN missing_terminal")
        data = report(fd, token, "snapshot")
        print("unconfirmed_worker=" + v.encode(data).decode().strip())
        print("result_sha256=" + v.digest(v.encode(data)))
        raise RuntimeError("unconfirmed")
    data = report(fd, token, "snapshot")
    need(
        data["category"] == result["category"]
        and v.digest(v.encode(data)) == result["report"]
    )
    print(v.encode(data).decode().strip())
    print("result_sha256=" + result["report"])


def load_image(fd):
    import hashlib

    empty(fd)
    inventory()
    need("create-start" not in os.listdir(fd))
    images = docker("image", "ls", "--no-trunc", "--quiet", TAG)
    if not images:
        with os.fdopen(os.memfd_create("slot2-image"), "w+b") as sealed:
            digest = hashlib.sha256()
            size = 0
            while chunk := sys.stdin.buffer.read(1048576):
                size += len(chunk)
                need(size <= 216811520)
                digest.update(chunk)
                sealed.write(chunk)
            need(
                size == 216811520
                and digest.hexdigest()
                == "70e80efab51356a443a318904dc3e6b4091990675a6f8dcd4bd6d65d686c214c"
            )
            sealed.seek(0)
            subprocess.run(
                [*DOCKER, "image", "load", "--quiet"],
                check=True,
                timeout=180,
                env=ENV,
                stdin=sealed,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    need(docker("image", "inspect", "--format", "{{.Id}}", TAG) == IMAGE)
    print("image=" + IMAGE)


def secure():
    need(len(Path("/proc/swaps").read_text().splitlines()) == 1)


def action(fd, base, name, args):
    if name == "status":
        status(fd)
        return
    if name == "load":
        load_image(fd)
        return
    if name == "create":
        create(fd)
        return
    if name == "stop":
        cid = fetch(fd, "cid")
        need(inspect(cid)["State"]["Running"])
        need(docker("stop", cid) == cid and inspect(cid)["State"]["Status"] == "exited")
        print("stopped=" + cid)
        return
    if name == "start":
        empty(fd)
        row = runtime(fd, False)
        need(
            row["State"]["Status"] in ("created", "exited")
            and "challenge" not in os.listdir(fd)
        )
        need(docker("start", row["Id"]) == row["Id"])
    row = runtime(fd)
    if name in ("start", "check"):
        print(
            "installed_sha256="
            + v.digest(read(fd, "installed"))
            + " owners_sha256="
            + v.digest(read(fd, "owners"))
        )
        print(
            "cid="
            + row["Id"]
            + " image="
            + IMAGE
            + " network=none published_ports=0 ext4=true attempt="
            + str("attempt" in os.listdir(fd))
        )
        return
    empty(fd)
    secure()
    if name == "cycle":
        data = challenge(fd, args[0], str(uuid.uuid4()), str(uuid.uuid4()), clock())
        put(fd, "challenge", data)
        print(base64.b64encode(v.encode(data)).decode())
    elif name == "approve":
        data = current(fd)
        signature = base64.b64decode(args[0], validate=True)
        verify_signature(read(fd, "owners"), signature, v.encode(data))
        put(fd, "signed", signature)
    elif name == "dns":
        dns(fd)
        print("ip=" + address(fd))
    elif name == "tls":
        tls(fd)
    elif name == "key":
        _, token = attested(fd)
        need("holder" not in os.listdir(fd))
        raw = hidden()
        different(base, raw)
        need(attested(fd)[1] == token)
        path = ROOT / "hold.sock"
        listener = listen(path, 0)
        put(fd, "holder", [os.getpid(), path.lstat().st_ino, token, clock()])
        return listener, raw, token, time.monotonic() + 180
    elif name == "authorize":
        authorize(fd)
    elif name == "once":
        once(fd, row)
    else:
        raise RuntimeError


def main(args):
    import resource

    need(
        sys.platform == "linux"
        and sys.version_info[:2] == (3, 12)
        and sys.flags.isolated
        and sys.dont_write_bytecode
    )
    need(os.geteuid() == os.getegid() == 0 and not os.path.lexists(DOCKER[2]))
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.chdir("/")
    for sig in SIGNALS:
        signal.signal(sig, expire)
    name, *params = args
    need(
        name
        in "audit install load create start check cycle approve dns tls key authorize once status stop".split()
    )
    need(len(params) == int(name in ("install", "approve", "cycle")))
    holder = None
    with v.trusted(v.BASE) as base, v.locked(base) as log:
        seal = audit(base, log)
        if name == "audit":
            print("history_sha256=" + HISTORY)
        elif name == "install":
            inventory()
            setup(base, seal, params[0])
        else:
            with v.folder(base, ROOT.name) as fd:
                need(fetch(fd, "installed") == installation(fd, seal))
                holder = action(fd, base, name, params)
        need(audit(base, log) == seal)
    if holder:
        broker(*holder)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except BaseException:
        print("FAIL slot2")
        sys.exit(1)
    print("PASS " + sys.argv[1])
