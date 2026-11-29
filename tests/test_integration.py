"""End-to-end test: real service process + real ffmpeg + synthetic source (tools/testkamera.py).

Everything is verified through the HTTP API and the file system. Takes ~3 minutes.
Skip with KR_SKIP_INTEGRATION=1.
"""

import base64
import datetime
import socket
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
import urllib.parse

import _util
from rekorder.storage import MARKER, free_bytes

SECRET = 'In"teg r@tion:/#%$\'\\ä'
SECRET2 = "Zweites Passwort?§€"
SEG = 10


SECRET3 = "RTSP gehe1m@:/#%ü"


class FakeRTSP:
    """Minimal fake RTSP camera on 127.0.0.1 (reached only through the relay).

    mode "401": answers every request with RTSP/1.0 401 Unauthorized (Basic).
    mode "close": closes every connection immediately without a byte.
    """

    def __init__(self, mode):
        self.mode = mode
        self.requests = []          # request lines as received
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            if self.mode == "close":
                return
            conn.settimeout(20)
            buf = b""
            while True:
                while b"\r\n\r\n" not in buf:
                    data = conn.recv(4096)
                    if not data:
                        return
                    buf += data
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode("latin-1").split("\r\n")
                self.requests.append(lines[0])
                cseq = "0"
                for line in lines[1:]:
                    if line.lower().startswith("cseq:"):
                        cseq = line.split(":", 1)[1].strip()
                conn.sendall(("RTSP/1.0 401 Unauthorized\r\nCSeq: %s\r\n"
                              "WWW-Authenticate: Basic realm=\"DoorBird\"\r\nContent-Length: 0\r\n\r\n"
                              % cseq).encode())
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


class FakeCameraHTTP(BaseHTTPRequestHandler):
    """/auth -> 401 (wrong password), everything else -> 404 (wrong path)."""

    def do_GET(self):
        if self.path.startswith("/auth"):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="cam"')
        else:
            self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass
LAYOUT = re.compile(r"^Testkamera/\d{4}-\d{2}-\d{2}/\d{2}-\d{2}-\d{2}\.mp4$")


def ffprobe(path):
    p = subprocess.run([_util.FFPROBE, "-v", "error", "-show_entries", "stream=codec_name,width,height",
                        "-show_entries", "format=duration", "-of", "json", path],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    data = json.loads(p.stdout.decode() or "{}")
    return p.returncode, data


def skip_reason():
    if os.environ.get("KR_SKIP_INTEGRATION") == "1":
        return "KR_SKIP_INTEGRATION=1"
    if not _util.have_ffmpeg():
        return "ffmpeg/ffprobe nicht gefunden"
    os.makedirs(_util.TMP_BASE, exist_ok=True)
    free = free_bytes(_util.TMP_BASE) or 0
    if free < 3 * 1000 ** 3:
        return "weniger als 3 GB frei"
    return None


@unittest.skipIf(skip_reason(), skip_reason() or "")
class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = _util.make_tempdir("integration-")
        cls.home = os.path.join(cls.tmp, "home")
        cls.storage = os.path.join(cls.home, "Aufnahmen")
        os.makedirs(os.path.join(cls.home, "logs"))
        cls.http_port = _util.free_port()
        cls.src_port = _util.free_port()
        cls.dead_port = _util.free_port()
        cls.fake_http = ThreadingHTTPServer(("127.0.0.1", 0), FakeCameraHTTP)
        threading.Thread(target=cls.fake_http.serve_forever, daemon=True).start()
        http_base = "http://127.0.0.1:%d" % cls.fake_http.server_address[1]
        cls.rtsp401 = FakeRTSP("401")
        cls.rtsp_close = FakeRTSP("close")
        cls.rtsp_dead_port = _util.free_port()
        cfg = {
            "version": 1, "web": {"host": "127.0.0.1", "port": cls.http_port},
            "storage": {"path": cls.storage},
            "retention": {"max_age_enabled": True, "max_age_days": 7, "min_free_gb": 1,
                          "max_total_enabled": False, "max_total_gb": 50},
            "segment_seconds": SEG,
            "cameras": [
                {"id": "cam-111111", "name": "Testkamera", "folder": "Testkamera",
                 "url": "tcp://127.0.0.1:%d" % cls.src_port, "username": "", "enabled": True},
                {"id": "cam-222222", "name": "Ohne Passwort", "folder": "OhnePasswort",
                 "url": "tcp://127.0.0.1:%d" % cls.dead_port, "username": "nutzer", "enabled": True},
                {"id": "cam-333333", "name": "Falsches Ziel", "folder": "FalschesZiel",
                 "url": "tcp://127.0.0.1:%d" % cls.dead_port, "username": "admin", "enabled": True},
                {"id": "cam-444444", "name": "Falsches Passwort", "folder": "FalschesPasswort",
                 "url": http_base + "/auth/video", "username": "admin", "enabled": True},
                {"id": "cam-555555", "name": "Falscher Pfad", "folder": "FalscherPfad",
                 "url": http_base + "/gibtsnicht", "username": "", "enabled": True},
                {"id": "cam-666666", "name": "RTSP Anmeldung", "folder": "RTSPAnmeldung",
                 "url": "rtsp://127.0.0.1:%d/mpeg/media.amp?kanal=1" % cls.rtsp401.port,
                 "username": "admin", "enabled": True},
                {"id": "cam-777777", "name": "RTSP schliesst", "folder": "RTSPschliesst",
                 "url": "rtsp://127.0.0.1:%d/live" % cls.rtsp_close.port, "username": "", "enabled": True},
                {"id": "cam-888888", "name": "RTSP aus", "folder": "RTSPaus",
                 "url": "rtsp://127.0.0.1:%d/live" % cls.rtsp_dead_port, "username": "", "enabled": True},
            ]}
        with open(os.path.join(cls.home, "config.json"), "w") as fh:
            json.dump(cfg, fh)
        fd = os.open(os.path.join(cls.home, "secrets.json"), os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"cam-333333": SECRET, "cam-444444": SECRET2, "cam-666666": SECRET3}, fh)
        cls.responses = []
        cls.source = None
        cls.start_source()
        env = dict(os.environ, KAMERA_REKORDER_HOME=cls.home, KR_SECRETS="file", KR_ALLOW_TEST_URLS="1")
        cls.svc_out = open(os.path.join(cls.tmp, "service-output.txt"), "wb")
        cls.svc = subprocess.Popen([sys.executable, "-m", "rekorder"], cwd=_util.APP, env=env,
                                   stdin=subprocess.DEVNULL, stdout=cls.svc_out, stderr=subprocess.STDOUT)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                cls.status()
                break
            except OSError:
                time.sleep(0.3)

    @classmethod
    def start_source(cls):
        cls.source = subprocess.Popen([sys.executable, os.path.join(_util.PROJECT, "tools", "testkamera.py"),
                                       "--port", str(cls.src_port)],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    def stop_source(cls):
        if cls.source and cls.source.poll() is None:
            cls.source.send_signal(signal.SIGTERM)
            try:
                cls.source.wait(10)
            except subprocess.TimeoutExpired:
                cls.source.kill()
                cls.source.wait()
        cls.source = None

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.svc.poll() is None:
                cls.svc.send_signal(signal.SIGTERM)
                try:
                    cls.svc.wait(40)
                except subprocess.TimeoutExpired:
                    cls.svc.kill()
                    cls.svc.wait()
            cls.stop_source()
            cls.fake_http.shutdown()
            cls.fake_http.server_close()
            cls.rtsp401.close()
            cls.rtsp_close.close()
            for pid in cls.our_ffmpeg_pids():  # nothing may be left; kill to be safe, test_99 asserts
                os.kill(pid, signal.SIGKILL)
        finally:
            cls.svc_out.close()
            _util.remove_tempdir(cls.tmp)

    @classmethod
    def our_ffmpeg_pids(cls):
        out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,command="], stdout=subprocess.PIPE).stdout.decode(
            "utf-8", "replace")
        pids = []
        for line in out.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if "ffmpeg" in cmd and cls.storage in cmd:
                pids.append(int(pid))
        return pids

    # ---------------------------------------------------------------- helpers
    @classmethod
    def request(cls, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", cls.http_port, timeout=30)
        headers = {"Host": "localhost:%d" % cls.http_port}
        data = None
        if method != "GET":
            headers.update({"Content-Type": "application/json", "X-Kamera-Rekorder": "1"})
            data = json.dumps(body if body is not None else {}).encode()
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8")
        conn.close()
        cls.responses.append(text)
        return resp.status, json.loads(text)

    @classmethod
    def status(cls):
        return cls.request("GET", "/api/status")[1]

    def cam(self, cid="cam-111111"):
        return [c for c in self.status()["cameras"] if c["id"] == cid][0]

    def wait_for(self, predicate, timeout, what, cid="cam-111111"):
        deadline = time.time() + timeout
        seen = []
        while time.time() < deadline:
            c = self.cam(cid)
            if not seen or seen[-1] != c["state"]:
                seen.append(c["state"])
            if predicate(c):
                return c, seen
            time.sleep(0.3)
        self.fail("%s nicht erreicht in %ss, Zustände: %s" % (what, timeout, seen))

    def recordings(self):
        out = []
        base = os.path.join(self.storage, "Testkamera")
        for root, _, files in os.walk(base):
            for f in files:
                if f.endswith(".mp4"):
                    out.append(os.path.relpath(os.path.join(root, f), self.storage))
        return sorted(out)

    def assertValidVideo(self, rel):
        rc, data = ffprobe(os.path.join(self.storage, rel))
        self.assertEqual(rc, 0, rel)
        streams = data.get("streams") or []
        self.assertEqual(len(streams), 1, rel)  # video only, no audio
        self.assertEqual((streams[0]["codec_name"], streams[0]["width"], streams[0]["height"]),
                         ("h264", 640, 360), rel)
        self.assertGreater(float(data["format"].get("duration") or 0), 0, rel)

    @staticmethod
    def wait_seconds(c):
        """Planned wait between the failure (state 'since') and the next attempt."""
        ts = datetime.datetime.fromisoformat
        return ts(c["next_retry_at"]).timestamp() - ts(c["since"]).timestamp()

    def current_with_data(self):
        """Current file once it holds at least one fragment (not just the moov header)."""
        deadline = time.time() + 15
        while time.time() < deadline:
            cur = self.cam()["current_file"]
            if cur and os.path.getsize(os.path.join(self.storage, cur)) > 4096:
                return cur
            time.sleep(0.2)
        self.fail("current file without data")

    def ffmpeg_pid_for(self, folder):
        with open(os.path.join(self.home, "logs", "ffmpeg.pids")) as fh:
            for line in fh:
                pid, _, pattern = line.rstrip("\n").partition("\t")
                if "/%s/" % folder in pattern:
                    return int(pid)
        return None

    # ---------------------------------------------------------------- steps (run in name order)
    def test_01_reaches_recording(self):
        c, _ = self.wait_for(lambda c: c["state"] == "recording", 45, "recording")
        self.assertEqual(c["level"], "ok")
        self.assertEqual(c["state_text"], "Nimmt auf")
        self.assertRegex(c["current_file"], LAYOUT)
        self.assertIsNotNone(c["connected_since"])
        today = datetime.date.today()
        for d in (today, today + datetime.timedelta(days=1)):
            self.assertTrue(os.path.isdir(os.path.join(self.storage, "Testkamera", d.isoformat())))

    def test_02_segments_layout_and_valid(self):
        deadline = time.time() + 60
        while len(self.recordings()) < 3 and time.time() < deadline:
            time.sleep(1)
        current = self.cam()["current_file"]
        recs = self.recordings()
        self.assertGreaterEqual(len(recs), 3, recs)
        for rel in recs:
            self.assertRegex(rel, LAYOUT)
        self.assertIn(current, recs)
        for rel in recs[:-1]:  # finished segments
            self.assertValidVideo(rel)
        # The segment that is still being written must be readable too. A segment opened a
        # moment ago holds only the (empty) moov header until the first fragment (one GOP =
        # 2 s) is flushed, so wait for that; the probe must finish while it is still current.
        for _ in range(3):
            cur = self.cam()["current_file"]
            path = os.path.join(self.storage, cur)
            deadline = time.time() + 6
            while os.path.getsize(path) <= 4096 and time.time() < deadline:
                time.sleep(0.2)
            self.assertValidVideo(cur)
            if self.cam()["current_file"] == cur:
                break
        else:
            self.fail("no stable current file to probe")
        # clock aligned cuts: later segments start shortly after a multiple of SEG seconds
        for rel in recs[1:]:
            self.assertLessEqual(int(rel[-6:-4]) % SEG, 3, rel)
        c, _ = self.wait_for(lambda c: c["video"] is not None and c["bitrate_kbps"], 30, "video/bitrate")
        self.assertEqual(c["video"]["codec"], "h264")
        self.assertEqual((c["video"]["width"], c["video"]["height"]), (640, 360))
        self.assertAlmostEqual(c["video"]["fps"], 12.0, delta=0.5)
        self.assertGreater(c["bitrate_kbps"], 0)

    def test_03_other_cameras(self):
        c, _ = self.wait_for(lambda c: c["state"] == "no_password", 20, "no_password", "cam-222222")
        self.assertIsNone(self.ffmpeg_pid_for("OhnePasswort"))
        self.assertFalse(c["has_password"])
        c, _ = self.wait_for(lambda c: c["state"] == "unreachable", 40, "unreachable", "cam-333333")
        self.assertIn("Verbindung abgelehnt", c["detail"])
        self.assertTrue(c["has_password"])
        self.assertIsNotNone(c["next_retry_at"])
        st = self.status()
        self.assertEqual(st["overall"]["level"], "error")
        self.assertIn("Falsches Ziel", st["overall"]["text"])

    def test_03b_auth_failed_and_404(self):
        c, _ = self.wait_for(lambda c: c["state"] == "auth_failed", 40, "auth_failed", "cam-444444")
        self.assertEqual(c["level"], "error")
        self.assertEqual(c["state_text"], "Anmeldung abgelehnt")
        self.assertGreaterEqual(self.wait_seconds(c), 119)  # >= 120 s (DoorBird lockout)
        self.assertIn("Nächster Versuch um", c["detail"])
        c, _ = self.wait_for(lambda c: c["state"] == "error", 40, "error", "cam-555555")
        self.assertIn("404", c["detail"])
        texts = [e["text"] for e in self.request("GET", "/api/events?limit=200")[1]["events"]]
        self.assertTrue(any(t.startswith("Falsches Passwort: Anmeldung abgelehnt") for t in texts))
        # "Neu verbinden" resets the waiting time: a new attempt happens right away
        before = self.cam("cam-444444")
        self.request("POST", "/api/cameras/cam-444444/restart", {})
        c, seen = self.wait_for(lambda c: c["state"] == "auth_failed" and c["since"] != before["since"],
                                30, "auth_failed again", "cam-444444")
        self.assertIn("connecting", seen)
        self.assertGreaterEqual(self.wait_seconds(c), 119)

    def test_03c_rtsp_through_relay(self):
        # 401 from a (fake) RTSP camera, reached through the relay
        c, _ = self.wait_for(lambda c: c["state"] == "auth_failed", 45, "auth_failed", "cam-666666")
        self.assertEqual(c["state_text"], "Anmeldung abgelehnt")
        self.assertGreaterEqual(self.wait_seconds(c), 119)
        self.assertTrue(self.rtsp401.requests)
        rx = re.compile(r"^(OPTIONS|DESCRIBE) rtsp://127\.0\.0\.1:(\d+)/mpeg/media\.amp\?kanal=1 RTSP/1\.0$")
        for line in self.rtsp401.requests:
            m = rx.match(line)
            self.assertIsNotNone(m, line)
            # the URI carries the relay's port, i.e. the request really came through the relay
            self.assertNotEqual(int(m.group(2)), self.rtsp401.port)
        # camera closes at once: not "auth", not "Unlesbare Daten"
        c, _ = self.wait_for(lambda c: c["state"] not in ("connecting",), 45, "failure", "cam-777777")
        self.assertEqual(c["state"], "retrying", c)
        self.assertIn("sofort wieder beendet", c["detail"])
        # nothing listening behind the relay -> unreachable / refused (reported by the relay)
        c, _ = self.wait_for(lambda c: c["state"] == "unreachable", 45, "unreachable", "cam-888888")
        self.assertIn("Verbindung abgelehnt", c["detail"])
        with open(os.path.join(self.home, "logs", "rekorder.log"), encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("cam-666666: Verbindungsversuch zu 127.0.0.1:%d über 127.0.0.1:" % self.rtsp401.port,
                      log_text)

    def test_04_hard_kill_leaves_readable_file_and_recovers(self):
        self.wait_for(lambda c: c["state"] == "recording", 60, "recording")
        current = self.current_with_data()
        pid = self.ffmpeg_pid_for("Testkamera")
        self.assertIsNotNone(pid)
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
        self.assertValidVideo(current)  # fragmented MP4 survives a crash
        c, seen = self.wait_for(lambda c: c["state"] == "recording" and c["connected_since"] and
                                c["interruptions_24h"] >= 1, 60, "recording again")
        self.assertIn("retrying", seen)
        self.assertNotEqual(self.ffmpeg_pid_for("Testkamera"), pid)
        events = self.request("GET", "/api/events?limit=100")[1]["events"]
        self.assertTrue(any("wieder verbunden" in e["text"] and "Lücke" in e["text"] for e in events))

    def test_05_source_stops_and_returns(self):
        self.wait_for(lambda c: c["state"] == "recording", 60, "recording")
        self.stop_source()
        c, seen = self.wait_for(lambda c: c["state"] in ("retrying", "unreachable"), 45, "retrying")
        self.assertEqual(c["state"], "retrying")
        self.assertEqual(c["level"], "warn")
        self.assertIn("Nächster Versuch", c["detail"])
        time.sleep(2)
        self.start_source()
        c, seen = self.wait_for(lambda c: c["state"] == "recording", 120, "recording after source returns")
        self.assertGreaterEqual(c["interruptions_24h"], 2)

    def test_06_storage_unavailable_and_back(self):
        self.wait_for(lambda c: c["state"] == "recording", 60, "recording")
        marker = os.path.join(self.storage, MARKER)
        with open(marker, "rb") as fh:
            marker_data = fh.read()
        os.unlink(marker)
        c, _ = self.wait_for(lambda c: c["state"] == "waiting_storage", 20, "waiting_storage")
        self.assertEqual(c["level"], "error")
        st = self.status()
        self.assertFalse(st["storage"]["available"])
        self.assertIn("Markierungsdatei", st["storage"]["problem"])
        self.assertEqual(st["overall"]["level"], "error")
        time.sleep(1)
        self.assertIsNone(self.ffmpeg_pid_for("Testkamera"))  # ffmpeg stopped
        with open(marker, "wb") as fh:
            fh.write(marker_data)
        self.wait_for(lambda c: c["state"] == "recording", 60, "recording after storage returns")
        texts = [e["text"] for e in self.request("GET", "/api/events?limit=200")[1]["events"]]
        self.assertTrue(any(t.startswith("Speicherort nicht verfügbar") for t in texts))
        self.assertTrue(any(t.startswith("Speicherort wieder verfügbar") for t in texts))

    def make_old(self, folder, days_ago, size=1000, name=None):
        start = datetime.datetime.now() - datetime.timedelta(days=days_ago)
        d = os.path.join(self.storage, folder, start.strftime("%Y-%m-%d"))
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name or start.strftime("%H-%M-%S") + ".mp4")
        with open(p, "wb") as fh:
            fh.truncate(size)
        t = time.time() - days_ago * 86400
        os.utime(p, (t, t))
        return p

    def test_07_retention_deletes_what_it_should(self):
        live_before = self.recordings()
        old1 = self.make_old("Alt", 40)
        old2 = self.make_old("Alt", 10)
        keep = self.make_old("Alt", 2)
        note = os.path.join(os.path.dirname(old1), "notiz.txt")
        with open(note, "w") as fh:
            fh.write("bleibt")
        outside = os.path.join(self.tmp, "fremd.mp4")
        with open(outside, "wb") as fh:
            fh.write(b"fremd")
        link = os.path.join(os.path.dirname(old1), "23-59-59.mp4")
        os.symlink(outside, link)
        status, st = self.request("PUT", "/api/retention", {"max_age_enabled": True, "max_age_days": 7,
                                                           "min_free_gb": 1, "max_total_enabled": False,
                                                           "max_total_gb": 50})
        self.assertEqual(status, 200)
        self.assertEqual(st["last_cleanup"]["deleted_files"], 2)
        self.assertIn("älter als 7 Tage", st["last_cleanup"]["text"])
        self.assertFalse(os.path.exists(old1))
        self.assertFalse(os.path.exists(old2))
        for p in (keep, note, outside):
            self.assertTrue(os.path.exists(p), p)
        self.assertTrue(os.path.islink(link))
        self.assertFalse(os.path.exists(os.path.dirname(old2)))  # emptied day folder removed
        for rel in live_before:
            self.assertTrue(os.path.exists(os.path.join(self.storage, rel)), rel)

        big = self.make_old("Alt", 3, size=int(1.5 * 1000 ** 3), name="12-00-00.mp4")
        status, st = self.request("PUT", "/api/retention", {"max_total_enabled": True, "max_total_gb": 1})
        self.assertEqual(status, 200)
        self.assertFalse(os.path.exists(big))
        self.assertTrue(os.path.exists(keep))
        self.assertIn("mehr als 1 GB belegt", st["last_cleanup"]["text"])
        for rel in live_before:
            self.assertTrue(os.path.exists(os.path.join(self.storage, rel)), rel)
        self.assertIsNotNone(st["storage"]["recordings_bytes"])
        self.assertIsNotNone(st["storage"]["oldest_recording"])
        texts = [e["text"] for e in self.request("GET", "/api/events?limit=200")[1]["events"]]
        self.assertTrue(any(t.startswith("2 Aufnahmen gelöscht") for t in texts))

    def test_98_password_never_leaks(self):
        enc = urllib.parse.quote(SECRET, safe="")
        blobs = list(self.responses)
        for name in ("rekorder.log", "ereignisse.jsonl"):
            with open(os.path.join(self.home, "logs", name), encoding="utf-8") as fh:
                blobs.append(fh.read())
        self.svc_out.flush()
        with open(os.path.join(self.tmp, "service-output.txt"), encoding="utf-8", errors="replace") as fh:
            blobs.append(fh.read())
        joined = "\n".join(blobs)
        self.assertIn("Connection refused", joined)  # cam-333333's ffmpeg really ran and was logged
        basic = base64.b64encode(("admin:" + SECRET3).encode()).decode()
        for needle in (SECRET, enc, "In\"teg", SECRET2, urllib.parse.quote(SECRET2, safe=""),
                       SECRET3, urllib.parse.quote(SECRET3, safe=""), basic):
            self.assertNotIn(needle, joined)

    def test_99_clean_shutdown(self):
        self.wait_for(lambda c: c["state"] == "recording", 60, "recording")
        current = self.current_with_data()
        self.svc.send_signal(signal.SIGTERM)
        self.assertEqual(self.svc.wait(40), 0)
        self.assertEqual(self.our_ffmpeg_pids(), [])
        self.assertValidVideo(current)
        with open(os.path.join(self.home, "logs", "ffmpeg.pids")) as fh:
            self.assertEqual(fh.read(), "")


if __name__ == "__main__":
    unittest.main()
