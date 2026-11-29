"""ffmpeg/ffprobe: command line, error classification, process control, PID file."""

import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import urllib.parse

from .redact import build_credential_url

log = logging.getLogger("rekorder.ffmpeg")

SOCKET_TIMEOUT_US = 15 * 1000 * 1000
MOVFLAGS = "movflags=+frag_keyframe+empty_moov+default_base_moof"


def ffmpeg_path():
    return os.environ.get("KR_FFMPEG") or "/opt/homebrew/bin/ffmpeg"


def ffprobe_path():
    return os.environ.get("KR_FFPROBE") or "/opt/homebrew/bin/ffprobe"


def output_pattern(storage_path, folder):
    """Segment file pattern. '%' in the storage path is escaped for strftime."""
    base = os.path.join(storage_path, folder).replace("%", "%%")
    return os.path.join(base, "%Y-%m-%d", "%H-%M-%S.mp4")


def local_url(url, relay_port):
    """Same URL with host:port replaced by the local relay (path/query unchanged)."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, "127.0.0.1:%d" % int(relay_port), parts.path,
                                    parts.query, parts.fragment))


def build_command(url, username, password, storage_path, folder, segment_seconds, ffmpeg=None,
                  relay_port=None):
    """Full ffmpeg argv. Contains the password (URL-encoded) – never log it.

    With ``relay_port`` an rtsp/rtsps URL is pointed at 127.0.0.1:<relay_port>
    (see relay.py); other schemes are always used directly.
    """
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if relay_port is not None and scheme in ("rtsp", "rtsps"):
        url = local_url(url, relay_port)
    cmd = [ffmpeg or ffmpeg_path(), "-nostdin", "-hide_banner", "-nostats", "-loglevel", "warning"]
    if scheme in ("rtsp", "rtsps"):
        cmd += ["-rtsp_transport", "tcp"]
    if scheme in ("rtsp", "rtsps", "tcp", "http", "udp"):
        cmd += ["-timeout", str(SOCKET_TIMEOUT_US)]
    input_url = build_credential_url(url, username, password) if scheme != "file" else url
    cmd += ["-i", input_url,
            "-map", "0:v:0", "-c:v", "copy", "-an", "-sn", "-dn",
            "-f", "segment",
            "-segment_time", str(int(segment_seconds)),
            "-segment_atclocktime", "1",
            "-reset_timestamps", "1",
            "-strftime", "1",
            "-segment_format", "mp4",
            "-segment_format_options", MOVFLAGS,
            output_pattern(storage_path, folder)]
    return cmd


# ------------------------------------------------------------ classification

AUTH, ERROR, UNREACHABLE = "auth", "error", "unreachable"
_PRIORITY = {AUTH: 3, ERROR: 2, UNREACHABLE: 1}

_STATUS = r"(?:server returned|failed:|rtsp/1\.0)\s*"
_RULES = [
    (AUTH, "auth", re.compile(_STATUS + r"401\b|unauthori[sz]ed|authori[sz]ation failed", re.I)),
    (AUTH, "forbidden", re.compile(_STATUS + r"403\b|\b403 forbidden", re.I)),
    (ERROR, "not_found", re.compile(_STATUS + r"404\b|\b404 not found", re.I)),
    (ERROR, "busy", re.compile(_STATUS + r"503\b|service unavailable", re.I)),
    (ERROR, "invalid_data", re.compile(r"invalid data found|could not find codec parameters|"
                                       r"does not contain any stream|matches no streams", re.I)),
    (ERROR, "server_error", re.compile(_STATUS + r"[45]\d\d\b", re.I)),
    (ERROR, "output", re.compile(r"failed to open segment|could not write header|"
                                 r"no space left on device|permission denied|read-only file system", re.I)),
    (ERROR, "protocol", re.compile(r"protocol not found|unsupported protocol", re.I)),
    (UNREACHABLE, "refused", re.compile(r"connection refused", re.I)),
    (UNREACHABLE, "timeout", re.compile(r"timed out|connection timeout", re.I)),
    (UNREACHABLE, "no_route", re.compile(r"no route to host|host is down|host is unreachable", re.I)),
    (UNREACHABLE, "network", re.compile(r"network is unreachable|network is down", re.I)),
    (UNREACHABLE, "dns", re.compile(r"nodename nor servname|name or service not known|"
                                    r"failed to resolve|could not resolve", re.I)),
]


def classify_line(line):
    """-> (kind, reason) or None. kind in auth/error/unreachable."""
    for kind, reason, rx in _RULES:
        if rx.search(line):
            return kind, reason
    return None


def better(a, b):
    """Keep the more important of two classifications."""
    if a is None:
        return b
    if b is None:
        return a
    return b if _PRIORITY[b[0]] > _PRIORITY[a[0]] else a


# ------------------------------------------------------------ process control

def start_process(cmd):
    """Start ffmpeg in its own session (no terminal signals, no shared group)."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
    proc.args = [cmd[0], "…"]  # Popen keeps argv (with password) for its repr – drop it
    return proc


def stop_process(proc, grace=5.0):
    """SIGINT (ffmpeg finishes the file) -> after 5 s SIGTERM -> SIGKILL."""
    if proc is None or proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            proc.send_signal(sig)
        except OSError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


class PidRegistry:
    """<HOME>/logs/ffmpeg.pids – one line per running ffmpeg: '<pid>\\t<output pattern>'."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._entries = {}

    def _write(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for pid, pattern in sorted(self._entries.items()):
                fh.write("{}\t{}\n".format(pid, pattern))
        os.replace(tmp, self.path)

    def add(self, pid, pattern):
        with self._lock:
            self._entries[pid] = pattern
            self._write()

    def remove(self, pid):
        with self._lock:
            if self._entries.pop(pid, None) is not None:
                self._write()

    def kill_leftovers(self, command_of=None, kill=os.kill, sleep=time.sleep):
        """Terminate ffmpeg processes from a previous run of this service.

        Only processes whose command line contains 'ffmpeg' *and* the recorded
        output pattern are touched. Command lines are never logged (they
        contain the camera password).
        """
        command_of = command_of or _command_of
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        killed = []
        for line in lines:
            pid_s, _, pattern = line.partition("\t")
            try:
                pid = int(pid_s)
            except ValueError:
                continue
            if pid <= 1 or not pattern or pid == os.getpid():
                continue
            cmdline = command_of(pid)
            if not cmdline or "ffmpeg" not in cmdline or pattern not in cmdline:
                continue
            try:
                kill(pid, signal.SIGTERM)
                for _ in range(50):
                    sleep(0.1)
                    if not command_of(pid):
                        break
                else:
                    kill(pid, signal.SIGKILL)
                killed.append(pid)
            except OSError:
                pass
        with self._lock:
            self._entries = {}
            self._write()
        if killed:
            log.warning("%d übrig gebliebene ffmpeg-Prozesse beendet.", len(killed))
        return killed


def _command_of(pid):
    try:
        out = subprocess.run(["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", errors="replace").strip() or None


# ------------------------------------------------------------ ffprobe

def probe_video(path, ffprobe=None, timeout=20):
    """{'codec','width','height','fps'} of the first video stream, or None."""
    try:
        out = subprocess.run(
            [ffprobe or ffprobe_path(), "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height,avg_frame_rate,r_frame_rate",
             "-of", "json", path],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
        data = json.loads(out.stdout.decode("utf-8", errors="replace") or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    streams = data.get("streams") or []
    if not streams:
        return None
    s = streams[0]
    fps = None
    for key in ("avg_frame_rate", "r_frame_rate"):
        fps = _rate(s.get(key))
        if fps:
            break
    return {"codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height"),
            "fps": round(fps, 2) if fps else None}


def _rate(text):
    try:
        num, _, den = (text or "").partition("/")
        num, den = float(num), float(den or 1)
        return num / den if den else None
    except ValueError:
        return None
