"""Slot 2. Private ext4 fixtures, loopback/UDS only. Never invoke production main."""

import base64
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import test_kt4_attest_v3 as prior

v = prior.a
ROOT = Path(__file__).resolve().parents[1] / "kt4_slot2"
CID = "a" * 64
TOKEN = "b" * 64
IP = "192.0.2.1"


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class Slot(unittest.TestCase):
    def setUp(self):
        f = prior.Migration("test_preserve")
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.f = f
        self.seal = v.digest(f.install())
        self.addCleanup(signal.signal, signal.SIGALRM, signal.getsignal(signal.SIGALRM))
        m = prior.module("../kt4_slot2/release")
        m.v = v
        m.pipe = prior.host.pipe
        m.ROOT = f.root / "second"
        m.RELAY = m.ROOT / "relay"
        m.STATE = m.ROOT / "state"
        m.UID = os.getuid()
        m.HISTORY = f.snapshot
        m.bundle = {
            "compose": (ROOT / "compose.yaml").read_bytes().replace(b"\r\n", b"\n"),
            "sha": "c" * 40,
            "digest": TOKEN,
        }
        self.m = m
        self.public = base64.b64encode(
            b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 " + bytes(32)
        ).decode()
        self.row = {"Id": CID}
        self.addCleanup(self.history)

    def history(self):
        with v.locked(self.f.base) as log:
            self.assertEqual(v.history(self.f.base, log), self.f.snapshot)

    def prepare(self):
        m = self.m
        if os.getuid() == 0:
            m.setup(self.f.base, self.seal, self.public)
        else:
            m.ROOT.mkdir(mode=0o700)
            m.STATE.mkdir(mode=0o700)
            m.RELAY.mkdir(mode=0o700)
            self.f.file(m.ROOT, "installed", b"fixture")
        self.fd = os.open(m.ROOT, os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        m.put(self.fd, "cid", CID)

    def test_interrupted(self):
        if os.getuid():
            self.skipTest("root required for fchown")
        m = self.m
        write = v.put

        def interrupt(*args):
            write(*args)
            raise InterruptedError

        with patch.object(v, "put", interrupt), self.assertRaises(InterruptedError):
            m.setup(self.f.base, self.seal, self.public)
        before = (m.ROOT / "owners").stat()
        self.prepare()
        self.assertEqual(before.st_ino, (m.ROOT / "owners").stat().st_ino)
        self.assertEqual(
            m.fetch(self.fd, "installed"), m.installation(self.fd, self.seal)
        )
        with patch.object(m, "COMPOSE", TOKEN), self.assertRaises(RuntimeError):
            m.installation(self.fd, self.seal)

    def test_binding(self):
        self.prepare()
        m = self.m
        fresh = str(uuid.uuid4())
        for value in (v.CYCLE, v.PERMIT, fresh, "oops"):
            with self.assertRaises((RuntimeError, ValueError)):
                m.challenge(self.fd, "8.8.8.8", value, fresh, m.clock())
        for cid, iid in [(v.CID, m.IMAGE), (CID, v.IID), ("2" * 64, m.IMAGE)]:
            with self.assertRaises(RuntimeError):
                m.isolated({"Id": CID, "Image": iid}, cid)
        for stamp in (
            [time.time(), 0, "previous boot"],
            [time.time() - 901, 0, m.clock()[2]],
        ):
            with self.assertRaises(RuntimeError):
                m.age(stamp, 900)

    def test_old_key(self):
        key = self.f.file(
            self.f.root / v.STATE / "control", "service.key", b"fake-first\n"
        )
        s = key.stat()
        fd = os.open(self.f.cycle, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        meta = [
            self.m.fetch(fd, "armed")[0],
            s.st_dev,
            s.st_ino,
            s.st_ctime_ns,
            s.st_mtime_ns,
        ]
        with patch.object(self.m, "fetch", return_value=meta):
            with self.assertRaises(RuntimeError):
                self.m.different(self.f.base, b"fake-first\n")
            self.m.different(self.f.base, b"fake-new\n")
        self.assertEqual(key.stat().st_atime_ns, s.st_atime_ns)

    def test_signature(self):
        if not Path("/usr/bin/ssh-keygen").exists():
            self.skipTest("OpenSSH required")
        self.prepare()
        m = self.m
        data = m.challenge(
            self.fd, "8.8.8.8", str(uuid.uuid4()), str(uuid.uuid4()), m.clock()
        )
        path = str(self.f.root / "example")
        m.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path])
        public = m.signers(Path(path + ".pub").read_text().split()[1])
        sig = m.run(
            ["/usr/bin/ssh-keygen", "-Y", "sign", "-n", m.NS, "-f", path],
            data=v.encode(data),
        )
        m.verify_signature(public, sig, v.encode(data))
        with self.assertRaises(subprocess.CalledProcessError):
            m.verify_signature(public, sig, v.encode({**data, "post": 2}))

    def test_broker(self):
        if os.getuid():
            self.skipTest("root peer required")
        self.prepare()
        m = self.m
        path = m.ROOT / "hold.sock"
        with m.listen(path, 0) as listener:
            pid = self.f.child(
                lambda: m.broker(listener, b"fake-only\n", TOKEN, time.monotonic() + 5)
            )
            # SO_PEERCRED uses the process that called listen().
            m.put(
                self.fd, "holder", [os.getpid(), path.stat().st_ino, TOKEN, m.clock()]
            )
            self.assertIsNone(m.custody(self.fd, "authorize", TOKEN))
            self.assertEqual(m.custody(self.fd, "once", TOKEN), b"fake-only\n")
            self.assertEqual(os.waitpid(pid, 0)[1], 0)
        with self.assertRaises(OSError):
            m.custody(self.fd, "once", TOKEN)

    def call(self, send):
        m = self.m
        with (
            v.locked(self.f.base),
            patch.object(m, "permit", return_value=(IP, TOKEN)),
            patch.object(m, "transmit", send),
        ):
            m.once(self.fd, self.row)

    def no_retry(self):
        with self.assertRaises(RuntimeError):
            self.call(lambda *_: self.fail())
        self.assertEqual(self.m.fetch(self.fd, "attempt"), TOKEN)

    def test_race(self):
        self.prepare()

        def sender(*_):
            self.f.file(self.m.ROOT, "mock-post", b"1")
            return {"category": "PROPOSAL_VALID"}, None

        with v.locked(self.f.base):

            def blocked():
                with self.assertRaises(BlockingIOError):
                    self.call(sender)

            self.assertEqual(os.waitpid(self.f.child(blocked), 0)[1], 0)

        def contender():
            try:
                self.call(sender)
            except (BlockingIOError, RuntimeError):
                pass

        ids = [self.f.child(contender) for _ in range(2)]
        self.assertEqual([os.waitpid(i, 0)[1] for i in ids], [0, 0])
        self.assertEqual((self.m.ROOT / "mock-post").read_bytes(), b"1")
        self.assertEqual(
            self.m.fetch(self.fd, "terminal")["category"], "PROPOSAL_VALID"
        )
        self.no_retry()

    def test_crash(self):
        self.prepare()

        def early():
            with patch.object(self.m, "put", side_effect=lambda *_: os._exit(43)):
                self.call(lambda *_: self.fail())

        self.assertEqual(
            os.waitstatus_to_exitcode(os.waitpid(self.f.child(early), 0)[1]), 43
        )
        self.assertFalse((self.m.ROOT / "attempt").exists())

        def later(*_):
            self.assertEqual(self.m.fetch(self.fd, "attempt"), TOKEN)
            os._exit(47)

        self.assertEqual(
            os.waitstatus_to_exitcode(
                os.waitpid(self.f.child(lambda: self.call(later)), 0)[1]
            ),
            47,
        )
        self.no_retry()

    def test_sent(self):
        self.prepare()

        def sent(*_):
            self.f.file(self.m.ROOT, "post", b"1")
            os._exit(48)

        self.assertEqual(
            os.waitstatus_to_exitcode(
                os.waitpid(self.f.child(lambda: self.call(sent)), 0)[1]
            ),
            48,
        )
        self.no_retry()

    def test_unknown(self):
        self.prepare()
        with self.assertRaises(RuntimeError):
            self.call(lambda *_: ({"category": "UNKNOWN"}, "client_closed"))
        self.assertEqual(self.m.fetch(self.fd, "terminal")["category"], "UNKNOWN")
        self.no_retry()

    def test_timeout(self):
        self.prepare()
        with self.assertRaises(RuntimeError):
            self.call(lambda *_: ({"category": "TIMEOUT"}, None))
        self.no_retry()

    def test_exchange(self):
        self.prepare()
        m = self.m
        self.row["State"] = {"Pid": os.getpid()}
        common = dict(
            spent=True, reserve="HELD_FULL", approval_sha256=TOKEN, body_sha256=v.BODY
        )
        receipt = dict(
            common,
            category="UNKNOWN",
            failure_code="INVALID_JSON",
            receipt=False,
            duration_ms=24,
            http_status=200,
        )
        # Substitute docker exec only. Real Unix peers and forwarding, no IP socket.
        child = r"""
import os, socket, sys
def save(name,raw):
    with open(name,"xb") as out:
        os.fchmod(out.fileno(),0o600)
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    fd=os.open(".",os.O_DIRECTORY)
    os.fsync(fd)
    os.close(fd)
save("spent.jsonl",SPENT)
with socket.socket(socket.AF_UNIX) as client:
    client.connect("../relay/secret.sock")
    client.sendall(TOKEN.encode())
    assert client.makefile("rb").read()==b"synthetic\n"
with socket.socket(socket.AF_UNIX) as client:
    client.connect("../relay/egress.sock")
    client.sendall(b"POST fixture")
    client.shutdown(socket.SHUT_WR)
    assert client.makefile("rb").read()==b"partial"
save("result.jsonl",RECORD)
print("UNKNOWN")
sys.exit(1)
"""
        m.DOCKER = [
            sys.executable,
            "-IB",
            "-c",
            f"TOKEN={TOKEN!r}\nSPENT={v.encode(dict(common, category='SPENT'))!r}\nRECORD={v.encode(receipt)!r}\n"
            + child,
        ]
        real = socket.socket

        class Local(real):
            def connect(inner, target):
                self.assertEqual(target, (IP, 443))

        server, peer = socket.socketpair()

        def fixture(family, *args, **kwargs):
            if family == socket.AF_INET:
                return Local(fileno=server.detach())
            self.assertEqual(family, socket.AF_UNIX)
            return real(family, *args, **kwargs)

        with (
            peer,
            contextlib.chdir(m.STATE),
            patch.object(m, "custody", return_value=b"synthetic\n"),
            patch.object(m, "attested", return_value=(IP, TOKEN)),
            patch.object(socket, "socket", fixture),
        ):
            peer.sendall(b"partial")
            peer.shutdown(socket.SHUT_WR)
            with self.assertRaises(RuntimeError):
                self.call(m.transmit)
            peer.settimeout(1)
            self.assertEqual(peer.makefile("rb").read(), b"POST fixture")
        self.assertEqual(
            m.fetch(self.fd, "terminal")["report"], v.digest(v.encode(receipt))
        )
        self.no_retry()

    def test_receipt(self):
        self.prepare()
        m = self.m
        common = dict(
            spent=True, reserve="HELD_FULL", approval_sha256=TOKEN, body_sha256=v.BODY
        )
        m.put(self.fd, "attempt", TOKEN)
        with v.folder(self.fd, "state", m.UID) as state:
            m.put(state, "spent.jsonl", dict(common, category="SPENT"))
            m.report(self.fd, TOKEN)
            record = dict(
                common,
                category="PROPOSAL_VALID",
                failure_code="NONE",
                receipt=True,
                duration_ms=1100,
                http_status=200,
                response_sha256=TOKEN,
                input_tokens=1100,
                output_tokens=25,
            )
            m.put(state, "result.jsonl", record)
        self.assertEqual(m.report(self.fd, TOKEN, 0, b"PROPOSAL_VALID\n"), record)
        for rc, stdout in [(1, b"PROPOSAL_VALID\n"), (0, b"client_closed\n")]:
            with self.assertRaises(RuntimeError):
                m.report(self.fd, TOKEN, rc, stdout)
        self.no_retry()
