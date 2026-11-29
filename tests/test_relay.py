"""TCP relay (relay.py), URL rewriting for RTSP and the relay-aware failure classification."""

import errno
import os
import socket
import threading
import time
import unittest
import urllib.parse

import _util  # noqa: F401
from rekorder import camera
from rekorder import ffmpeg as ff
from rekorder.redact import redact_text
from rekorder.relay import Relay, classify_error, display_address, upstream_address


def recv_exact(sock, n, timeout=10):
    sock.settimeout(timeout)
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(65536, n - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def wait_eof(sock, timeout=5):
    """True if the peer closed within timeout (EOF or reset)."""
    sock.settimeout(timeout)
    try:
        while True:
            if not sock.recv(65536):
                return True
    except (ConnectionResetError, BrokenPipeError):
        return True
    except socket.timeout:
        return False


class FakeUpstream:
    """Listening socket on 127.0.0.1; each accepted connection goes to ``handler(conn)``."""

    def __init__(self, handler, family=socket.AF_INET, host="127.0.0.1"):
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.handler = handler
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self.handler, args=(c,), daemon=True).start()

    def close(self):
        self.sock.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass


def echo(conn):
    try:
        while True:
            data = conn.recv(65536)
            if not data:
                break
            conn.sendall(data)
    except OSError:
        pass
    finally:
        conn.close()


class RelayTestBase(unittest.TestCase):
    def setUp(self):
        self.cleanups = []

    def tearDown(self):
        for fn in reversed(self.cleanups):
            try:
                fn()
            except Exception:
                pass

    def upstream(self, handler, **kw):
        up = FakeUpstream(handler, **kw)
        self.cleanups.append(up.close)
        return up

    def relay(self, host, port, **kw):
        r = Relay(host, port, **kw)
        self.cleanups.append(r.close)
        return r

    def client(self, relay):
        c = socket.create_connection(("127.0.0.1", relay.port), timeout=5)
        self.cleanups.append(c.close)
        return c


class PumpTests(RelayTestBase):
    def test_binary_both_ways_large(self):
        greeting = os.urandom(200 * 1024)   # upstream -> client first, > 64 kB

        def handler(conn):
            conn.sendall(greeting)
            echo(conn)
        up = self.upstream(handler)
        r = self.relay("127.0.0.1", up.port)
        c = self.client(r)
        self.assertEqual(recv_exact(c, len(greeting)), greeting)
        payload = bytes(range(256)) * 2000 + b"\x00\r\n\r\nRTSP/1.0\xff" * 10   # ~512 kB binary
        sender = threading.Thread(target=c.sendall, args=(payload,))
        sender.start()
        self.assertEqual(recv_exact(c, len(payload)), payload)
        sender.join(5)
        s = r.summary()
        self.assertEqual(s["established"], 1)
        self.assertIsNone(s["failure"])
        self.assertEqual(s["upstream_bytes"], len(greeting) + len(payload))

    def test_client_close_closes_upstream(self):
        got_eof = threading.Event()

        def handler(conn):
            conn.settimeout(10)
            try:
                while conn.recv(1024):
                    pass
                got_eof.set()
            except OSError:
                got_eof.set()
        up = self.upstream(handler)
        r = self.relay("127.0.0.1", up.port)
        c = self.client(r)
        c.sendall(b"hallo")
        time.sleep(0.2)
        c.close()
        self.assertTrue(got_eof.wait(5))
        time.sleep(0.2)
        self.assertFalse(r.summary()["upstream_closed"])  # we closed it, not the camera

    def test_upstream_close_closes_client(self):
        def handler(conn):
            conn.sendall(b"tschuess")
            conn.close()
        up = self.upstream(handler)
        r = self.relay("127.0.0.1", up.port)
        c = self.client(r)
        self.assertEqual(recv_exact(c, 8), b"tschuess")
        self.assertTrue(wait_eof(c))
        time.sleep(0.1)
        s = r.summary()
        self.assertTrue(s["upstream_closed"])
        self.assertEqual(s["upstream_bytes"], 8)

    def test_upstream_closing_at_once_is_recorded_even_while_client_sends(self):
        for _ in range(20):  # repeat: the two directions race
            up = self.upstream(lambda conn: conn.close())
            r = self.relay("127.0.0.1", up.port)
            c = self.client(r)
            try:
                c.sendall(b"OPTIONS rtsp://127.0.0.1/x RTSP/1.0\r\nCSeq: 1\r\n\r\n" * 50)
            except OSError:
                pass
            self.assertTrue(wait_eof(c))
            time.sleep(0.05)
            s = r.summary()
            self.assertTrue(s["upstream_closed"], s)
            self.assertEqual(s["upstream_bytes"], 0)
            r.close()
            up.close()

    def test_close_during_transfer_is_prompt_and_frees_port(self):
        stop = threading.Event()

        def flood(conn):
            try:
                while not stop.is_set():
                    conn.sendall(b"x" * 65536)
            except OSError:
                pass
        up = self.upstream(flood)
        self.cleanups.append(stop.set)
        r = self.relay("127.0.0.1", up.port)
        c = self.client(r)
        self.assertEqual(len(recv_exact(c, 65536)), 65536)
        port = r.port
        t0 = time.monotonic()
        r.close()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(wait_eof(c))
        probe = socket.socket()
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))   # port is free again
        probe.close()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()

    def test_close_while_connect_pending_is_prompt(self):
        gate = threading.Event()

        def slow_connect(addr, timeout):
            gate.wait(10)
            raise socket.timeout("timed out")
        r = self.relay("192.0.2.1", 554, connect=slow_connect)
        self.cleanups.append(gate.set)
        c = self.client(r)
        time.sleep(0.2)
        self.assertEqual(r.summary()["pending"], 1)
        t0 = time.monotonic()
        r.close()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(wait_eof(c))

    def test_several_connections_over_lifetime(self):
        up = self.upstream(echo)
        r = self.relay("127.0.0.1", up.port)
        for i in range(3):
            c = self.client(r)
            c.sendall(b"nr%d" % i)
            self.assertEqual(recv_exact(c, 3), b"nr%d" % i)
            c.close()
        self.assertEqual(r.summary()["established"], 3)

    def test_ipv6_upstream(self):
        try:
            up = self.upstream(echo, family=socket.AF_INET6, host="::1")
        except OSError:
            self.skipTest("IPv6 loopback nicht verfügbar")
        r = self.relay("::1", up.port)
        c = self.client(r)
        c.sendall(b"v6")
        self.assertEqual(recv_exact(c, 2), b"v6")


class FailureTests(RelayTestBase):
    def assertFailure(self, relay, reason):
        c = self.client(relay)
        self.assertTrue(wait_eof(c))
        self.assertTrue(relay.wait_settled(5))
        self.assertEqual(relay.summary()["failure"], reason)
        self.assertEqual(relay.summary()["established"], 0)

    def test_refused_real_closed_port(self):
        self.assertFailure(self.relay("127.0.0.1", _util.free_port()), "refused")

    def test_injected_errors(self):
        cases = [
            (socket.timeout("timed out"), "timeout"),
            (OSError(errno.ETIMEDOUT, "Operation timed out"), "timeout"),
            (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), "refused"),
            (OSError(errno.EHOSTUNREACH, "No route to host"), "no_route"),
            (OSError(errno.EHOSTDOWN, "Host is down"), "no_route"),
            (OSError(errno.ENETUNREACH, "Network is unreachable"), "network"),
            (OSError(errno.ENETDOWN, "Network is down"), "network"),
            (socket.gaierror(8, "nodename nor servname provided"), "dns"),
            (OSError(errno.EACCES, "Permission denied"), "connect_failed"),
        ]
        for exc, reason in cases:
            self.assertEqual(classify_error(exc), reason, exc)

            def connect(addr, timeout, exc=exc):
                raise exc
            self.assertFailure(self.relay("192.0.2.1", 554, connect=connect), reason)

    def test_connect_gets_address_and_timeout(self):
        seen = []

        def connect(addr, timeout):
            seen.append((addr, timeout))
            raise socket.timeout()
        self.assertFailure(self.relay("192.0.2.1", 8554, connect=connect), "timeout")
        self.assertEqual(seen, [(("192.0.2.1", 8554), 15.0)])

    def test_success_clears_previous_failure(self):
        up = self.upstream(echo)
        calls = []

        def connect(addr, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")
            return socket.create_connection(("127.0.0.1", up.port), timeout)
        r = self.relay("192.0.2.1", 554, connect=connect)
        self.assertFailure(r, "refused")
        c = self.client(r)
        c.sendall(b"ok")
        self.assertEqual(recv_exact(c, 2), b"ok")
        self.assertIsNone(r.summary()["failure"])


class UrlTests(unittest.TestCase):
    def test_upstream_address(self):
        self.assertEqual(upstream_address("rtsp://192.168.1.31:554/mpeg/media.amp"), ("192.168.1.31", 554))
        self.assertEqual(upstream_address("rtsp://192.168.1.31/mpeg/media.amp"), ("192.168.1.31", 554))
        self.assertEqual(upstream_address("rtsps://kamera.local/x"), ("kamera.local", 322))
        self.assertEqual(upstream_address("RTSP://Kamera.Local:8554/x"), ("kamera.local", 8554))
        self.assertEqual(upstream_address("rtsp://[fe80::1]:8554/x"), ("fe80::1", 8554))
        self.assertEqual(upstream_address("rtsp://[2001:db8::5]/x"), ("2001:db8::5", 554))
        for direct in ("tcp://127.0.0.1:5", "http://127.0.0.1/x", "udp://127.0.0.1:5", "file:///tmp/x"):
            self.assertIsNone(upstream_address(direct))
        self.assertEqual(display_address("fe80::1", 554), "[fe80::1]:554")
        self.assertEqual(display_address("10.0.0.1", 554), "10.0.0.1:554")

    def test_local_url_keeps_path_and_query(self):
        self.assertEqual(ff.local_url("rtsp://192.168.1.31:554/mpeg/media.amp", 40001),
                         "rtsp://127.0.0.1:40001/mpeg/media.amp")
        self.assertEqual(ff.local_url("rtsp://h/x/y?a=1&b=%20c", 40001), "rtsp://127.0.0.1:40001/x/y?a=1&b=%20c")
        self.assertEqual(ff.local_url("rtsp://[fe80::1]:8554/live", 40001), "rtsp://127.0.0.1:40001/live")
        self.assertEqual(ff.local_url("rtsps://kamera.local/s", 40001), "rtsps://127.0.0.1:40001/s")
        self.assertEqual(ff.local_url("rtsp://h", 40001), "rtsp://127.0.0.1:40001")

    def test_build_command_through_relay_with_credentials(self):
        pw = 'p@ss:w/rd#%$ "ä'
        cmd = ff.build_command("rtsp://192.168.1.31:554/mpeg/media.amp?ch=1", "user@x", pw, "/a/b", "C", 600,
                               ffmpeg="/x/ffmpeg", relay_port=40001)
        url = cmd[cmd.index("-i") + 1]
        self.assertEqual(url, "rtsp://user%40x:p%40ss%3Aw%2Frd%23%25%24%20%22%C3%A4@127.0.0.1:40001"
                              "/mpeg/media.amp?ch=1")
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(urllib.parse.unquote(parts.password), pw)
        self.assertEqual((parts.hostname, parts.port), ("127.0.0.1", 40001))
        self.assertNotIn("192.168.1.31", " ".join(cmd))
        self.assertIn("-rtsp_transport", cmd)
        # redaction still covers the rewritten URL
        line = "[rtsp @ 0x1] " + url + ": Server returned 401 Unauthorized"
        out = redact_text(line, [pw])
        self.assertNotIn(urllib.parse.quote(pw, safe=""), out)
        self.assertIn("rtsp://***@127.0.0.1:40001", out)

    def test_non_rtsp_stays_direct(self):
        cmd = ff.build_command("tcp://127.0.0.1:9", "", "", "/a/b", "C", 10, relay_port=40001)
        self.assertIn("tcp://127.0.0.1:9", cmd)


class CombineTests(unittest.TestCase):
    def test_relay_failure_wins_over_ffmpeg_output(self):
        for ffmpeg_cls in (("error", "invalid_data"), None, ("unreachable", "timeout")):
            self.assertEqual(camera.combine_classification(ffmpeg_cls, {"failure": "refused", "pending": 0}),
                             (("unreachable", "refused"), None))

    def test_auth_from_ffmpeg_keeps_priority(self):
        self.assertEqual(camera.combine_classification(("auth", "auth"), {"failure": "refused"}),
                         (("auth", "auth"), None))

    def test_pending_connect_counts_as_timeout(self):
        self.assertEqual(camera.combine_classification(("error", "invalid_data"), {"failure": None, "pending": 1}),
                         (("unreachable", "timeout"), None))

    def test_camera_closed_immediately(self):
        info = {"failure": None, "pending": 0, "upstream_closed": True, "upstream_bytes": 0}
        self.assertEqual(camera.combine_classification(("error", "invalid_data"), info), (None, "camera_closed"))
        info["upstream_bytes"] = 500  # camera did answer: keep ffmpeg's view
        self.assertEqual(camera.combine_classification(("error", "invalid_data"), info),
                         (("error", "invalid_data"), None))

    def test_without_relay(self):
        self.assertEqual(camera.combine_classification(("error", "not_found"), None), (("error", "not_found"), None))

    def test_no_route_text_mentions_local_network_permission(self):
        title, detail = camera.describe("unreachable", "no_route", 0, next_retry_at=60)
        self.assertEqual(title, "Nicht erreichbar")
        self.assertIn("kein Weg zur Kamera im Netzwerk", detail)
        self.assertIn("Lokales Netzwerk", detail)
        self.assertIn("„Python“", detail)
        self.assertNotIn("Lokales Netzwerk", camera.describe("unreachable", "refused", 0)[1])
        self.assertIn("sofort wieder beendet", camera.describe("retrying", "camera_closed", 0, next_retry_at=5)[1])


if __name__ == "__main__":
    unittest.main()
