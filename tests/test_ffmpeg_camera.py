"""ffmpeg command line, error classification, PID file, retry policy, German texts."""

import datetime
import os
import signal
import unittest

import _util  # noqa: F401
from rekorder import camera
from rekorder import ffmpeg as ff
from rekorder.service import retention_text


class ClassifyTests(unittest.TestCase):
    SAMPLES = [
        ("[rtsp @ 0x7f] method DESCRIBE failed: 401 Unauthorized", ("auth", "auth")),
        ("rtsp://***@192.168.1.31/x: Server returned 401 Unauthorized (authorization failed)", ("auth", "auth")),
        ("[tcp @ 0x1] Connection to tcp://192.168.1.31:554 failed: Connection refused", ("unreachable", "refused")),
        ("rtsp://***@h/x: Operation timed out", ("unreachable", "timeout")),
        ("[tcp @ 0x1] Connection to tcp://h:554 failed: No route to host", ("unreachable", "no_route")),
        ("Connection to tcp://h:554 failed: Network is unreachable", ("unreachable", "network")),
        ("rtsp://***@h/x: Server returned 404 Not Found", ("error", "not_found")),
        ("rtsp://h/x: Invalid data found when processing input", ("error", "invalid_data")),
        ("[rtsp @ 0x1] method DESCRIBE failed: 503 Service Unavailable", ("error", "busy")),
        ("503 Service Unavailable", ("error", "busy")),
        ("[rtsp @ 0x1] method SETUP failed: 461 Unsupported transport", ("error", "server_error")),
        ("Server returned 403 Forbidden (access denied)", ("auth", "forbidden")),
        ("Failed to resolve hostname kamera.local: nodename nor servname provided", ("unreachable", "dns")),
    ]

    def test_samples(self):
        for line, expected in self.SAMPLES:
            self.assertEqual(ff.classify_line(line), expected, line)

    def test_harmless_lines(self):
        for line in ("[mp4 @ 0x1] Non-monotonous DTS in output stream 0:0; previous: 401, current: 404; changing",
                     "frame=  500 fps= 12 q=-1.0 size=    1024kB time=00:00:41.66 bitrate= 201.3kbits/s",
                     "[segment @ 0x1] Opening '/x/2026-11-24/15-00-00.mp4' for writing",
                     "Last message repeated 1 times"):
            self.assertIsNone(ff.classify_line(line), line)

    def test_priority(self):
        a = ff.classify_line("Connection refused")
        b = ff.classify_line("method DESCRIBE failed: 401 Unauthorized")
        self.assertEqual(ff.better(a, b), b)
        self.assertEqual(ff.better(b, a), b)
        self.assertEqual(ff.better(None, a), a)
        self.assertEqual(ff.better(a, None), a)


class CommandTests(unittest.TestCase):
    def test_rtsp_command(self):
        cmd = ff.build_command("rtsp://192.168.1.31:554/mpeg/media.amp", "abcdef0001", "p@ss wörd",
                               "/Volumes/Archiv/KameraRekorder", "DoorBird-31", 600, ffmpeg="/x/ffmpeg")
        self.assertEqual(cmd, [
            "/x/ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "warning",
            "-rtsp_transport", "tcp", "-timeout", "15000000",
            "-i", "rtsp://abcdef0001:p%40ss%20w%C3%B6rd@192.168.1.31:554/mpeg/media.amp",
            "-map", "0:v:0", "-c:v", "copy", "-an", "-sn", "-dn",
            "-f", "segment", "-segment_time", "600", "-segment_atclocktime", "1",
            "-reset_timestamps", "1", "-strftime", "1", "-segment_format", "mp4",
            "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
            "/Volumes/Archiv/KameraRekorder/DoorBird-31/%Y-%m-%d/%H-%M-%S.mp4"])

    def test_tcp_test_source_has_no_rtsp_flags(self):
        cmd = ff.build_command("tcp://127.0.0.1:9", "", "", "/a/b", "C", 10)
        self.assertNotIn("-rtsp_transport", cmd)
        self.assertIn("-timeout", cmd)
        self.assertIn("tcp://127.0.0.1:9", cmd)

    def test_percent_in_storage_path_escaped(self):
        self.assertEqual(ff.output_pattern("/a/100% sicher", "C"), "/a/100%% sicher/C/%Y-%m-%d/%H-%M-%S.mp4")

    def test_popen_args_dropped(self):
        proc = ff.start_process(["/bin/echo", "geheim"])
        proc.wait()
        proc.stderr.close()
        self.assertNotIn("geheim", repr(proc.args))


class PidRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("pids-")
        self.path = os.path.join(self.tmp, "ffmpeg.pids")

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def test_add_remove(self):
        r = ff.PidRegistry(self.path)
        r.add(111, "/a/C/%Y-%m-%d/%H-%M-%S.mp4")
        r.add(222, "/a/D/%Y-%m-%d/%H-%M-%S.mp4")
        r.remove(111)
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "222\t/a/D/%Y-%m-%d/%H-%M-%S.mp4\n")

    def test_kill_only_matching_processes(self):
        with open(self.path, "w") as fh:
            fh.write("1001\t/a/C/%Y-%m-%d/%H-%M-%S.mp4\n"     # ours, still running
                     "1002\t/a/D/%Y-%m-%d/%H-%M-%S.mp4\n"     # pid reused by another program
                     "1003\t/a/E/%Y-%m-%d/%H-%M-%S.mp4\n"     # gone
                     "1\t/x\n"
                     "kaputt\n")
        alive = {1001: "/opt/homebrew/bin/ffmpeg -i rtsp://u:pw@h/x ... /a/C/%Y-%m-%d/%H-%M-%S.mp4",
                 1002: "/Applications/Safari.app/Contents/MacOS/Safari"}
        sent = []

        def kill(pid, sig):
            sent.append((pid, sig))
            if sig == signal.SIGTERM:
                alive.pop(pid, None)
        killed = ff.PidRegistry(self.path).kill_leftovers(command_of=alive.get, kill=kill, sleep=lambda s: None)
        self.assertEqual(killed, [1001])
        self.assertEqual(sent, [(1001, signal.SIGTERM)])
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "")

    def test_sigkill_if_sigterm_ignored(self):
        with open(self.path, "w") as fh:
            fh.write("1001\t/a/C/p.mp4\n")
        sent = []
        ff.PidRegistry(self.path).kill_leftovers(command_of=lambda pid: "ffmpeg /a/C/p.mp4",
                                                 kill=lambda pid, sig: sent.append(sig), sleep=lambda s: None)
        self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])


class RetryPolicyTests(unittest.TestCase):
    def test_backoff_sequence(self):
        self.assertEqual([camera.retry_delay(False, n, 0) for n in range(1, 8)], [5, 10, 20, 40, 60, 60, 60])

    def test_auth(self):
        self.assertEqual(camera.retry_delay(True, 1, 1), 120)
        self.assertEqual(camera.retry_delay(True, 2, 2), 120)
        self.assertEqual(camera.retry_delay(True, 3, 3), 900)
        self.assertEqual(camera.retry_delay(True, 9, 5), 900)
        self.assertEqual(camera.retry_delay(True, 5, 1), 120)

    def test_constants(self):
        self.assertEqual(camera.STALL_SECONDS, 30)
        self.assertEqual(camera.STABLE_RESET_SECONDS, 60)


class TextTests(unittest.TestCase):
    def test_auth_failed_text(self):
        now = datetime.datetime(2026, 11, 24, 15, 4, 0).timestamp()
        title, detail = camera.describe("auth_failed", "auth", now, next_retry_at=now + 180)
        self.assertEqual(title, "Anmeldung abgelehnt")
        self.assertEqual(detail, "Die Kamera hat Benutzername oder Passwort abgelehnt. Bitte unter „Bearbeiten“ "
                                 "prüfen und das Passwort neu eingeben. Nächster Versuch um 15:07 Uhr.")

    def test_every_state_has_text(self):
        now = 1_800_000_000
        for state in camera.LEVELS:
            title, detail = camera.describe(state, None, now, connected_since=now - 60, next_retry_at=now + 5)
            self.assertTrue(title and detail, state)

    def test_storage_full(self):
        self.assertEqual(camera.describe("waiting_storage", None, 0, storage_full=True)[0], "Speicher voll")

    def test_retention_text(self):
        r = {"max_age_enabled": True, "max_age_days": 7, "min_free_gb": 10, "max_total_enabled": True,
             "max_total_gb": 50}
        self.assertEqual(retention_text(r), "Aufnahmen werden nach 7 Tagen gelöscht – früher, wenn mehr als 50 GB "
                                            "belegt sind oder weniger als 10 GB frei sind.")
        r.update(max_age_enabled=False, max_total_enabled=False, min_free_gb=2.5)
        self.assertEqual(retention_text(r), "Aufnahmen werden aufbewahrt, bis weniger als 2,5 GB frei sind – dann "
                                            "werden die ältesten gelöscht.")
        r.update(max_age_enabled=True, max_age_days=1)
        self.assertIn("nach 1 Tag gelöscht", retention_text(r))


if __name__ == "__main__":
    unittest.main()
