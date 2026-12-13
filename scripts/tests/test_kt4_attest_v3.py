"""Synthetic fixtures only. No dispatch implementation able to reach a provider."""

import hashlib
import importlib.util
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "kt4_attest_v3"


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


a = module("attest")
host = module("host")
code = (ROOT / "attest.py").read_bytes().replace(b"\r\n", b"\n")
relay = (ROOT / "host.py").read_bytes().replace(b"\r\n", b"\n")


def sample(category="PROPOSAL_VALID", permit=""):
    return {
        "mode": "live",
        "code_sha": a.PRODUCT,
        "permit_id": permit,
        "category": category,
        "profile": a.PROFILE,
        "reserve": "HELD_FULL",
        "body_sha256": a.BODY,
        "deadline_ms": 30000,
        "max_input_tokens": 1536,
        "max_output_tokens": 128,
        "duration_ms": 15,
        "http_status": 200,
        "model_id": a.MODEL,
        "response_sha256": "f" * 64,
        "input_tokens": 1099,
        "output_tokens": 19,
    }


class Contract(unittest.TestCase):
    def test_closed(self):
        self.assertEqual(a.HOST, hashlib.sha256(relay).hexdigest())
        self.assertIsNone(a.OWNER_GRANT)
        with self.assertRaises(RuntimeError):
            a.verify_binding({}, {}, b"")
        for rc, stdout in ((1, b"PROPOSAL_VALID\n"), (0, b"UNKNOWN\n")):
            with self.assertRaises(RuntimeError):
                a.outcome(sample(), rc, stdout, "client_closed", "")
        obj = sample("UNKNOWN")
        obj.update(failure_code="TEXT_POLICY", content="synthetic-private")
        safe = a.outcome(obj, 1, b"UNKNOWN\n", "client_closed", "")
        self.assertEqual(
            safe,
            {
                "category": "UNKNOWN",
                "duration_ms": 15,
                "spent": True,
                "http_status": 200,
                "failure_code": "TEXT_POLICY",
            },
        )
        for field, val in [
            ("failure_code", "synthetic-private"),
            ("http_status", True),
            ("duration_ms", -1),
        ]:
            with self.assertRaises(RuntimeError):
                a.outcome({**obj, field: val}, 1, b"UNKNOWN\n", None, "")

    def test_inspect(self):
        for cid, iid, network, ports in [
            (a.CID, a.IID, "none", "{}"),
            ("other", a.IID, "none", "{}"),
            (a.CID, "other", "none", "{}"),
            (a.CID, a.IID, "bridge", "{}"),
            (a.CID, a.IID, "none", "bound"),
        ]:
            raw = f"{cid} {iid} running {network} {ports} 10003:10003 {a.OLD} qa-kt4-cloudru-live"
            with patch.object(a.subprocess, "run") as run:
                run.return_value.stdout = raw.encode()
                if (cid, iid, network, ports) == (a.CID, a.IID, "none", "{}"):
                    a.inspect_legacy()
                else:
                    with self.assertRaises(RuntimeError):
                        a.inspect_legacy()
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[-1], a.CID)
                self.assertEqual(cmd[5:7], ["container", "inspect"])

    def test_fin(self):
        for reverse in (False, True):
            c, left = socket.socketpair()
            right, s = socket.socketpair()
            with c, left, right, s, ThreadPoolExecutor(1) as pool:
                for stream in (c, s):
                    stream.settimeout(4)
                left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                job = pool.submit(host.pipe, left, right, time.monotonic() + 5)
                first, second = (s, c) if reverse else (c, s)
                first.sendall(b"x")
                first.shutdown(socket.SHUT_WR)
                self.assertEqual(second.recv(1), b"x")
                self.assertEqual(second.recv(1), b"")
                second.sendall(b"y" * 32768)
                second.shutdown(socket.SHUT_WR)
                self.assertEqual(
                    b"".join(iter(lambda first=first: first.recv(257), b"")),
                    b"y" * 32768,
                )
                self.assertIsNone(job.result(6))


@unittest.skipUnless(sys.platform == "linux", "Linux ext4 and flock")
class Migration(unittest.TestCase):
    def file(self, parent, name, value):
        path = parent / name
        with path.open("xb") as f:
            f.write(value)
        path.chmod(0o600)
        return path

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="v3-"))
        self.base = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.base)
        if os.getuid() != os.getgid():
            self.skipTest("requires matching uid/gid for private fixture")
        try:
            a.ext4(self.base)
        except RuntimeError:
            self.skipTest("real ext4 required")
        for name, value in [
            ("ROOT", os.getuid()),
            ("USER", os.getuid()),
            ("V2_HASH", a.digest(b"v2")),
        ]:
            p = patch.object(a, name, value)
            p.start()
            self.addCleanup(p.stop)
        log = self.root / a.LOG
        state = self.root / a.STATE / "state"
        control = state.parent / "control"
        second = self.root / a.SECOND
        cycle = second / "cycles" / a.CYCLE
        for d in (log, state.parent, state, control, second, cycle.parent, cycle):
            d.mkdir(mode=0o700)
        self.slot = self.root / a.SLOT
        self.log = log
        self.cycle = cycle
        self.state = state
        self.file(log, "attempt", (a.PERMIT + "\n").encode())
        for n, v in [
            ("original", a.CID),
            ("image", a.IID),
            ("dirs", [a.identity(d.stat())[:2] for d in (state, control)]),
        ]:
            self.file(log, n, a.encode(v))
        names = ("dns", "tls", "dns-attempt", "tls-attempt", "dns-a.log", "tls-b.log")
        rows = {}
        for n in names:
            path = self.file(log, n, b"legacy")
            rows[n] = a.identity(path.stat()) + [a.digest(b"legacy")]
        p = patch.object(a, "V1", a.digest(a.encode(rows)))
        p.start()
        self.addCleanup(p.stop)
        for n, cat, ms in (("spent", "SPENT", 0), ("result", "UNKNOWN", 1047)):
            obj = sample(cat, a.PERMIT)
            obj.update(
                code_sha=a.OLD,
                model_id=None,
                response_sha256=None,
                input_tokens=None,
                output_tokens=None,
                duration_ms=ms,
            )
            del obj["http_status"]
            self.file(state, n + ".jsonl", a.encode(obj))
        self.file(second, "attest.py", b"v2")
        self.file(
            second, "ready", a.encode([a.V1, a.V2_HASH, a.OLD, a.CID, a.IID, a.CONFIG])
        )
        ip = "192.0.2.1"
        dns = a.encode({"id": a.CYCLE, "selected": ip, "ips": [ip]})
        tls = a.encode(
            {"id": a.CYCLE, "ip": ip, "dns": a.digest(dns), "cert": "a" * 64}
        )
        self.file(cycle, "dns", dns)
        self.file(cycle, "dns-attempt", a.encode([a.CYCLE, ip, []]))
        self.file(cycle, "tls", tls)
        self.file(cycle, "tls-attempt", a.encode([a.CYCLE, ip, a.digest(dns)]))
        self.file(cycle, "complete", a.encode([a.CYCLE, a.digest(dns), a.digest(tls)]))
        for action, status in (
            ("attest", "PASS"),
            ("authorize", "PASS"),
            ("once", "FAIL"),
        ):
            self.file(cycle, action + "-a.log", f"{status} {action}\n".encode())
        record = {
            "id": a.CYCLE,
            "ip": ip,
            "dns": a.digest(dns),
            "tls": a.digest(tls),
            "cert": "a" * 64,
        }
        route = a.encode(
            {
                "record": record,
                "slot": a.CID,
                "image": a.IID,
                "product": a.OLD,
                "permit": a.PERMIT,
                "exp": 1,
                "port": 443,
                "package": a.V2_HASH,
                "body": a.BODY,
            }
        )
        self.file(log, "route.allow", route)
        self.file(cycle, "armed", a.encode([a.digest(route), 1, 2, 3, 4]))
        self.file(
            control,
            "live.allow",
            f"AUTHORIZE_ONCE {a.PROFILE} {a.PERMIT} {a.OLD} {a.MODEL} https://foundation-models.api.cloud.ru/v1/chat/completions {a.BODY} 1536 128 30 1\n".encode(),
        )
        # No service.key. The archive must remain verifiable without reading one.
        with a.locked(self.base) as fd:
            self.snapshot = a.history(self.base, fd)
        self.grant = {
            "product": a.PRODUCT,
            "body": a.BODY,
            "cycle": str(uuid.uuid4()),
            "permit": str(uuid.uuid4()),
            "cid": "a" * 64,
            "iid": "sha256:" + "b" * 64,
            "compose": "c" * 64,
            "network": "d" * 64,
            "expires": int(time.time()) + 170,
        }
        self.calls = self.root / "mock-counter"

    def install(self):
        with a.locked(self.base) as fd:
            seal = a.installation(self.base, fd, self.snapshot, code, relay, True)
        self.grant["seal"] = a.digest(seal)
        return seal

    def run_gate(self, prepare=False, send=None):
        with patch.object(a, "OWNER_GRANT", a.digest(a.encode(self.grant))):
            return a.exercise(
                self.base,
                self.snapshot,
                code,
                relay,
                self.grant,
                self.grant.copy,
                send or self.send,
                prepare=prepare,
            )

    def send(self, deadline):
        self.assertTrue((self.slot / "attempt").is_file())
        self.assertGreater(deadline, time.monotonic())
        with self.calls.open("ab", buffering=0) as f:
            f.write(b"x")
            os.fsync(f.fileno())
        return None, 0, b"PROPOSAL_VALID\n", sample(permit=self.grant["permit"])

    def test_preserve(self):
        def stats():
            return {
                p: (a.identity(p.stat()), p.stat().st_atime_ns)
                for root in (self.log, self.state, self.cycle)
                for p in root.iterdir()
            }

        old = stats()
        self.assertEqual(self.install(), self.install())
        with self.assertRaises(RuntimeError):
            a.exercise(
                self.base,
                self.snapshot,
                code,
                relay,
                self.grant,
                self.grant.copy,
                self.send,
                prepare=True,
            )
        self.run_gate(True)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.run_gate()["category"], "PROPOSAL_VALID")
        with self.assertRaises(RuntimeError):
            self.run_gate()
        self.assertEqual(self.calls.read_bytes(), b"x")
        self.assertEqual(old, stats())

    def test_clean_check(self):
        self.install()

        def check():
            with a.locked(self.base) as fd:
                a.installation(self.base, fd, self.snapshot, code, relay)

        check()
        self.run_gate(True)
        with self.assertRaises(RuntimeError):
            check()
        self.run_gate()
        original = (self.slot / "attempt").read_bytes()
        with self.assertRaises(RuntimeError):
            check()
        self.assertEqual((self.slot / "attempt").read_bytes(), original)

    def test_extra_check(self):
        self.install()
        p = self.slot / "foreign"
        p.symlink_to(self.log / "attempt")
        with a.locked(self.base) as fd, self.assertRaises(RuntimeError):
            a.installation(self.base, fd, self.snapshot, code, relay)
        self.assertTrue(p.is_symlink())
        self.assertEqual(
            (self.log / "attempt").read_bytes(), (a.PERMIT + "\n").encode()
        )

    def test_history(self):
        self.install()
        self.run_gate(True)
        (self.state / "result.jsonl").write_bytes(b"{}")
        with self.assertRaises(RuntimeError):
            self.run_gate()
        self.assertFalse(self.calls.exists())

    def test_incomplete_seal(self):
        p = self.cycle / "armed"
        p.write_bytes(a.encode([a.digest((self.log / "route.allow").read_bytes())]))
        with a.locked(self.base) as fd, self.assertRaises(RuntimeError):
            a.history(self.base, fd)

    def test_inode(self):
        self.install()
        p = self.cycle / "tls"
        replacement = self.file(self.root, "same-bytes", p.read_bytes())
        os.replace(replacement, p)
        with self.assertRaises(RuntimeError):
            self.run_gate(True)

    def test_links(self):
        self.install()
        os.link(self.log / "attempt", self.root / "alias")
        with self.assertRaises(RuntimeError):
            self.run_gate(True)

    def test_symlink(self):
        self.install()
        (self.slot / "attempt").symlink_to(self.log / "attempt")
        with self.assertRaises(RuntimeError):
            self.run_gate(True)

    def test_binding(self):
        self.install()
        for key, value in [
            ("permit", a.PERMIT),
            ("permit", a.CYCLE),
            ("cycle", a.CYCLE),
            ("permit", self.grant["cycle"]),
            ("cid", a.CID),
            ("iid", a.IID),
            ("compose", a.CONFIG),
            ("product", a.OLD),
            ("expires", 0),
        ]:
            with patch.dict(self.grant, {key: value}), self.assertRaises(RuntimeError):
                self.run_gate(True)
        self.assertFalse((self.slot / "armed").exists())

    def test_interrupted(self):
        put = a.put

        def interrupt(fd, name, data):
            put(fd, name, data)
            if name == "host.py":
                raise InterruptedError

        with patch.object(a, "put", interrupt), self.assertRaises(InterruptedError):
            self.install()
        inode = (self.slot / "host.py").stat().st_ino
        self.install()
        self.assertEqual((self.slot / "host.py").stat().st_ino, inode)
        (self.slot / "ready").write_bytes(b"")
        with self.assertRaises(RuntimeError):
            self.install()

    def test_fsync(self):
        self.install()
        self.run_gate(True)
        with patch.object(os, "fsync", side_effect=OSError), self.assertRaises(OSError):
            self.run_gate()
        with self.assertRaises(RuntimeError):
            self.run_gate()
        self.assertFalse(self.calls.exists())

    def test_sync_order(self):

        self.install()
        self.run_gate(True)
        events = []
        sync = os.fsync

        def trace(fd):
            events.append(Path(os.readlink(f"/proc/self/fd/{fd}")).name)
            sync(fd)

        def send(limit):
            self.assertEqual(events, ["attempt", a.SLOT])
            return self.send(limit)

        with patch.object(os, "fsync", trace):
            self.run_gate(send=send)
        self.assertEqual(events, ["attempt", a.SLOT, "mock-counter", "outcome", a.SLOT])

    def test_permission(self):
        self.install()
        (self.log / "attempt").chmod(0o640)
        with self.assertRaises(RuntimeError):
            self.run_gate(True)

    def test_observation_changed(self):
        self.install()
        self.run_gate(True)
        other = {**self.grant, "network": "e" * 64}
        observations = iter([self.grant, other])
        with (
            patch.object(a, "OWNER_GRANT", a.digest(a.encode(self.grant))),
            self.assertRaises(RuntimeError),
        ):
            a.exercise(
                self.base,
                self.snapshot,
                code,
                relay,
                self.grant,
                lambda: next(observations),
                self.send,
            )
        self.assertFalse(self.calls.exists())

    def test_timeout(self):
        self.install()
        self.run_gate(True)

        def timeout(limit):
            self.send(limit)
            raise TimeoutError("synthetic-private")

        self.assertEqual(self.run_gate(send=timeout)["category"], "TIMEOUT")
        with self.assertRaises(RuntimeError):
            self.run_gate()
        self.assertEqual(self.calls.read_bytes(), b"x")
        self.assertNotIn(b"synthetic-private", (self.slot / "outcome").read_bytes())

    def test_unknown(self):
        self.install()
        self.run_gate(True)

        def bad(limit):
            self.send(limit)
            return "client_closed", 1, b"UNKNOWN\n", sample(permit=self.grant["permit"])

        self.assertEqual(self.run_gate(send=bad)["category"], "UNKNOWN")
        with self.assertRaises(RuntimeError):
            self.run_gate()
        self.assertEqual(self.calls.read_bytes(), b"x")

    def child(self, fn):
        pid = os.fork()
        if pid == 0:
            try:
                fn()
            except BaseException:  # noqa: BLE001 - child signals only status
                os._exit(99)
            os._exit(0)
        return pid

    def test_lock(self):
        self.install()
        self.run_gate(True)
        # v2 lock(h) opens the very same directory, without O_NOATIME.
        import fcntl

        fd = os.open(self.log, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def conflict():
                with self.assertRaises(BlockingIOError):
                    self.run_gate()

            self.assertEqual(os.waitpid(self.child(conflict), 0)[1], 0)
        finally:
            os.close(fd)
        self.assertFalse(self.calls.exists())
        self.assertTrue((self.log / "attempt").exists())
        self.assertTrue(any(self.state.iterdir()))

    def test_race(self):
        self.install()
        self.run_gate(True)

        def compete():
            try:
                self.run_gate()
            except (BlockingIOError, RuntimeError):
                os._exit(2)

        pids = [self.child(compete) for _ in range(2)]
        self.assertEqual(
            sorted(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in pids),
            [0, 2],
        )
        self.assertEqual(self.calls.read_bytes(), b"x")

    def crash(self, phase):
        self.install()
        self.run_gate(True)

        def interrupt():
            def die(limit):
                if phase == "sent":
                    self.send(limit)
                os._exit(42)

            if phase == "before":
                with patch.object(a, "put", side_effect=lambda *_: os._exit(42)):
                    self.run_gate()
            else:
                self.run_gate(send=die)

        self.assertEqual(
            os.waitstatus_to_exitcode(os.waitpid(self.child(interrupt), 0)[1]), 42
        )
        self.assertEqual(self.calls.exists(), phase == "sent")
        self.assertFalse((self.slot / "outcome").exists())
        if phase == "before":
            self.run_gate()
            self.assertEqual(self.calls.read_bytes(), b"x")
        else:
            with self.assertRaises(RuntimeError):
                self.run_gate()
            self.assertEqual(self.calls.exists(), phase == "sent")

    def test_crash_before(self):
        self.crash("before")

    def test_crash_reserved(self):
        self.crash("reserved")

    def test_crash_sent(self):
        self.crash("sent")


@unittest.skipUnless(sys.platform == "linux", "Linux AF_UNIX")
class LocalTLS(unittest.TestCase):
    def test_pressure(self):
        c, left = socket.socketpair()
        right, s = socket.socketpair()
        with c, left, right, s:
            right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            right.setblocking(False)
            with self.assertRaises(BlockingIOError):
                for _ in range(128):
                    right.send(b"x" * 16384)
            c.sendall(b"x")
            with self.assertRaisesRegex(RuntimeError, "^timeout$"):
                host.pipe(left, right, time.monotonic() + 0.1)

    def test_budget(self):
        c, left = socket.socketpair()
        right, s = socket.socketpair()
        with c, left, right, s, ThreadPoolExecutor(1) as pool:
            for stream in (c, s):
                stream.settimeout(4)
            job = pool.submit(host.pipe, left, right, time.monotonic() + 5)
            for _ in range(16):
                c.sendall(b"x" * 16384)
                received = 0
                while received < 16384:
                    chunk = s.recv(16384 - received)
                    self.assertTrue(chunk)
                    received += len(chunk)
            s.sendall(b"x")
            with self.assertRaisesRegex(RuntimeError, "^wire_limit$"):
                job.result(6)

    def test_epipe(self):
        for early in (True, False):
            c, left = socket.socketpair()
            right, s = socket.socketpair()
            with c, left, right, s, ThreadPoolExecutor(1) as pool:
                s.settimeout(4)
                job = pool.submit(host.pipe, left, right, time.monotonic() + 5)
                if early:
                    c.shutdown(socket.SHUT_RD)
                    s.sendall(b"x")
                    with self.assertRaises(BrokenPipeError):
                        job.result(6)
                else:
                    c.close()
                    self.assertEqual(s.recv(1), b"")
                    s.sendall(b"x")
                    self.assertEqual(job.result(6), "client_closed")

    def test_tls(self):
        # Certificate and private test material live only in anonymous RAM files.
        with (
            os.fdopen(os.memfd_create("cert"), "wb") as cf,
            os.fdopen(os.memfd_create("key"), "wb") as kf,
        ):
            cert, key = [f"/proc/self/fd/{fd}" for fd in (cf.fileno(), kf.fileno())]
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
                    key,
                    "-out",
                    cert,
                ],
                pass_fds=(cf.fileno(), kf.fileno()),
                capture_output=True,
                check=True,
                timeout=15,
            )
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            client = ssl.create_default_context(cafile=cert)
        for truncated in (False, True):
            import http.client

            c, left = socket.socketpair()
            right, s = socket.socketpair()
            c.settimeout(5)
            s.settimeout(5)

            def serve(s=s, truncated=truncated):
                with ctx.wrap_socket(s, server_side=True) as ch:
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        part = ch.recv(4096)
                        self.assertTrue(part)
                        buf += part
                    self.assertEqual(
                        buf,
                        b"POST /synthetic HTTP/1.1\r\nHost: relay.invalid\r\nContent-Length: 0\r\n\r\n",
                    )
                    ch.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
                        + (b"x" if truncated else b"ok")
                    )
                    ch.unwrap().close()

            with c, left, right, s, ThreadPoolExecutor(2) as pool:
                tunnel = pool.submit(host.pipe, left, right, time.monotonic() + 7)
                origin = pool.submit(serve)
                with client.wrap_socket(c, server_hostname="relay.invalid") as ch:
                    ch.sendall(
                        b"POST /synthetic HTTP/1.1\r\nHost: relay.invalid\r\nContent-Length: 0\r\n\r\n"
                    )
                    response = http.client.HTTPResponse(ch)
                    response.begin()
                    if truncated:
                        with self.assertRaises(http.client.IncompleteRead):
                            response.read()
                    else:
                        self.assertEqual(response.read(), b"ok")
                    ch.unwrap().close()
                origin.result(8)
                self.assertIsNone(tunnel.result(8))
