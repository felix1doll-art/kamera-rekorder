"""One watcher thread per camera supervising one ffmpeg child process (spec 5.1)."""

import collections
import datetime
import logging
import os
import threading
import time

from . import cleanup
from . import ffmpeg as ff
from . import relay as relay_mod
from .secrets import SecretsError
from .util import fmt_duration, iso

log = logging.getLogger("rekorder.camera")

LEVELS = {
    "disabled": "off", "no_password": "warn", "waiting_storage": "error", "connecting": "warn",
    "recording": "ok", "retrying": "warn", "auth_failed": "error", "unreachable": "error", "error": "error",
}

BACKOFF = (5, 10, 20, 40, 60)
AUTH_MIN_DELAY = 120
AUTH_LOCK_DELAY = 15 * 60
STABLE_RESET_SECONDS = 60
STALL_SECONDS = 30
DAY_DIR_INTERVAL = 10          # spec: <= 30 s
HEADER_BYTES = 4096            # a file this small holds only the (empty) moov header
BITRATE_WINDOW = 60
POLL = 1.0


def retry_delay(is_auth, consecutive_failures, consecutive_auth):
    """Seconds to wait before the next attempt."""
    base = BACKOFF[min(max(consecutive_failures, 1), len(BACKOFF)) - 1]
    if is_auth:
        if consecutive_auth >= 3:
            return AUTH_LOCK_DELAY
        return max(AUTH_MIN_DELAY, base)
    return base


def combine_classification(ffmpeg_cls, relay_info):
    """Decide what an attempt failed with -> (classification or None, retry reason or None).

    ffmpeg only ever sees the local relay socket, so for relayed (RTSP) cameras
    an upstream connect failure recorded by the relay wins over ffmpeg's output
    ("Invalid data", "End of file", ...). Auth errors can only come from the
    camera's answer, i.e. from ffmpeg, and keep their priority.
    """
    if ffmpeg_cls is not None and ffmpeg_cls[0] == ff.AUTH:
        return ffmpeg_cls, None
    if relay_info:
        if relay_info.get("failure"):
            return (ff.UNREACHABLE, relay_info["failure"]), None
        if relay_info.get("pending"):
            return (ff.UNREACHABLE, "timeout"), None
        if relay_info.get("upstream_closed") and not relay_info.get("upstream_bytes"):
            return None, "camera_closed"
    return ffmpeg_cls, None


def _at(ts, now):
    """'15:07 Uhr' or '25.11. 15:07 Uhr' if not today."""
    dt = datetime.datetime.fromtimestamp(ts)
    if dt.date() == datetime.datetime.fromtimestamp(now).date():
        return dt.strftime("%H:%M Uhr")
    return dt.strftime("%d.%m. %H:%M Uhr")


_UNREACHABLE_WHY = {
    "refused": "Verbindung abgelehnt",
    "timeout": "keine Antwort innerhalb von 15 Sekunden",
    "no_route": "kein Weg zur Kamera im Netzwerk",
    "network": "Netzwerk nicht erreichbar",
    "dns": "Name der Kamera unbekannt",
    "connect_failed": "Verbindung konnte nicht aufgebaut werden",
}

NO_ROUTE_HINT = (" Wenn die Kamera in anderen Programmen funktioniert, fehlt wahrscheinlich nur eine Erlaubnis "
                 "von macOS: Bitte unter Systemeinstellungen › Datenschutz & Sicherheit › Lokales Netzwerk "
                 "„Python“ einschalten.")

_ERROR_TEXT = {
    "not_found": ("Adresse falsch",
                  "Die Kamera kennt die eingetragene Adresse nicht (Fehler 404). Bitte die Adresse unter "
                  "„Bearbeiten“ prüfen."),
    "busy": ("Kamera ausgelastet",
             "Die Kamera ist gerade ausgelastet (Fehler 503) – vermutlich sind zu viele Verbindungen "
             "gleichzeitig offen."),
    "invalid_data": ("Unlesbare Daten",
                     "Von der Kamera kommen Daten, die nicht als Video gelesen werden können. Bitte die Adresse "
                     "unter „Bearbeiten“ prüfen."),
    "server_error": ("Kamera meldet Fehler",
                     "Die Kamera hat die Anfrage mit einem Fehler beantwortet. Bitte die Adresse prüfen oder die "
                     "Kamera neu starten."),
    "output": ("Schreibfehler",
               "Die Aufnahme konnte nicht auf den Speicherort geschrieben werden. Bitte prüfen, ob genug Platz "
               "frei ist und die Festplatte beschreibbar ist."),
    "protocol": ("Adresse falsch", "Die Adresse der Kamera wird nicht unterstützt. Bitte die Adresse prüfen."),
    "relay": ("Interner Fehler",
              "Der Rekorder konnte keine interne Verbindung für die Kamera öffnen. Bitte den Rekorder neu "
              "starten."),
    "no_ffmpeg": ("Aufnahmeprogramm fehlt",
                  "Das Aufnahmeprogramm ffmpeg wurde nicht gefunden. Bitte die Installation prüfen."),
    "secrets": ("Passwort nicht lesbar",
                "Das Passwort konnte nicht aus dem Schlüsselbund gelesen werden. Bitte unter „Bearbeiten“ das "
                "Passwort neu eingeben."),
}


def describe(state, reason, now, connected_since=None, next_retry_at=None, storage_problem=None,
             storage_full=False):
    """-> (state_text, detail) in German for the UI."""
    nxt = " Nächster Versuch um {}.".format(_at(next_retry_at, now)) if next_retry_at else ""
    if state == "disabled":
        return ("Ausgeschaltet", "Diese Kamera ist ausgeschaltet und nimmt nicht auf. Unter „Bearbeiten“ kann "
                                 "sie wieder eingeschaltet werden.")
    if state == "no_password":
        return ("Passwort fehlt", "Für diese Kamera ist ein Benutzername eingetragen, aber kein Passwort "
                                  "hinterlegt. Bitte unter „Bearbeiten“ das Passwort eingeben.")
    if state == "waiting_storage":
        if storage_full:
            return ("Speicher voll", "Auf dem Speicherort ist weniger als 1 GB frei – auch nach dem Löschen "
                                     "alter Aufnahmen. Bitte Platz schaffen oder einen anderen Speicherort "
                                     "wählen. Die Aufnahme geht danach von selbst weiter.")
        return ("Wartet auf Speicherort", "{} Die Aufnahme startet von selbst, sobald der Speicherort wieder "
                                          "verfügbar ist.".format(storage_problem or "Der Speicherort ist nicht "
                                                                                     "verfügbar."))
    if state == "connecting":
        return ("Verbindung wird aufgebaut", "Der Rekorder verbindet sich gerade mit der Kamera.")
    if state == "recording":
        since = " seit {}".format(_at(connected_since, now)) if connected_since else ""
        return ("Nimmt auf", "Die Aufnahme läuft{} ohne Unterbrechung.".format(since))
    if state == "retrying":
        if reason == "stall":
            why = "Von der Kamera kommen keine Bilddaten mehr an."
        elif reason == "start":
            why = "Die Verbindung konnte nicht aufgebaut werden."
        elif reason == "camera_closed":
            why = ("Die Kamera hat die Verbindung sofort wieder beendet – vielleicht sind gerade zu viele "
                   "Verbindungen zur Kamera offen.")
        else:
            why = "Die Verbindung zur Kamera wurde unterbrochen."
        return ("Neuer Versuch geplant", why + nxt)
    if state == "auth_failed":
        if reason == "forbidden":
            return ("Zugriff verweigert", "Die Kamera hat den Zugriff verweigert. Bitte prüfen, ob dieser Benutzer "
                                          "das Live-Bild sehen darf, und unter „Bearbeiten“ Benutzername und "
                                          "Passwort prüfen." + nxt)
        return ("Anmeldung abgelehnt", "Die Kamera hat Benutzername oder Passwort abgelehnt. Bitte unter "
                                       "„Bearbeiten“ prüfen und das Passwort neu eingeben." + nxt)
    if state == "unreachable":
        why = _UNREACHABLE_WHY.get(reason)
        why = " ({})".format(why) if why else ""
        hint = NO_ROUTE_HINT if reason == "no_route" else ""
        return ("Nicht erreichbar", "Die Kamera antwortet nicht{}. Bitte prüfen, ob sie Strom hat und mit dem "
                                    "Netzwerk verbunden ist und ob die Adresse stimmt.".format(why) + hint + nxt)
    if state == "error":
        title, text = _ERROR_TEXT.get(reason, ("Fehler", "Die Aufnahme konnte nicht gestartet werden. Bitte die "
                                                         "Einstellungen der Kamera prüfen."))
        return (title, text + nxt)
    return ("Unbekannt", "")


class CameraWorker(threading.Thread):
    def __init__(self, service, camera_id, start_delay=0.0):
        threading.Thread.__init__(self, name="kamera-" + camera_id, daemon=True)
        self.svc = service
        self.cid = camera_id
        self.start_delay = start_delay
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._wake = threading.Event()
        self._restart = False
        self.proc = None
        # status
        now = self.svc.clock.time()
        self.state = "connecting"
        self.reason = None
        self.since = now
        self.connected_since = None
        self.last_data_at = None
        self.next_retry_at = None
        self.current_file = None
        self.video = None
        self.storage_problem = None
        self.storage_full = False
        self._samples = collections.deque()
        self._interruptions = collections.deque()
        self.consecutive_failures = 0
        self.consecutive_auth = 0
        self._gap_start = None
        self._last_fail_state = None

    # ------------------------------------------------------------ control
    def stop(self):
        self._stop_ev.set()
        self._wake.set()

    def restart(self):
        """'Neu verbinden': reconnect now, reset waiting times."""
        with self._lock:
            self.consecutive_failures = 0
            self.consecutive_auth = 0
            self.next_retry_at = None
            self._restart = True
        self._wake.set()

    def reset_backoff(self):
        with self._lock:
            self.consecutive_failures = 0
            self.consecutive_auth = 0
            self.next_retry_at = None
        self._wake.set()

    def wake(self):
        self._wake.set()

    def _wait(self, seconds):
        self._wake.wait(timeout=max(0.0, seconds))
        self._wake.clear()

    # ------------------------------------------------------------ status
    def _set_state(self, state, reason=None):
        with self._lock:
            if state != self.state or reason != self.reason:
                if state != self.state:
                    self.since = self.svc.clock.time()
                self.state = state
                self.reason = reason
            if state != "recording":
                self.connected_since = None
                self._samples.clear()
            if state not in ("recording", "connecting"):
                self.current_file = None

    def snapshot(self):
        now = self.svc.clock.time()
        with self._lock:
            while self._interruptions and self._interruptions[0] < now - 86400:
                self._interruptions.popleft()
            state_text, detail = describe(self.state, self.reason, now, self.connected_since,
                                          self.next_retry_at if self.state in
                                          ("retrying", "auth_failed", "unreachable", "error") else None,
                                          self.storage_problem, self.storage_full)
            storage = self.svc.storage_path()
            cur = None
            if self.current_file and storage:
                cur = os.path.relpath(self.current_file, storage)
            return {
                "state": self.state, "level": LEVELS.get(self.state, "warn"),
                "state_text": state_text, "detail": detail,
                "since": iso(self.since), "connected_since": iso(self.connected_since),
                "last_data_at": iso(self.last_data_at),
                "next_retry_at": iso(self.next_retry_at) if self.state in
                ("retrying", "auth_failed", "unreachable", "error") else None,
                "bitrate_kbps": self._bitrate(), "current_file": cur,
                "interruptions_24h": len(self._interruptions), "video": self.video,
            }

    def current_path(self):
        with self._lock:
            return self.current_file

    def bitrate_kbps(self):
        with self._lock:
            return self._bitrate()

    def _bitrate(self):
        if self.state != "recording" or len(self._samples) < 2:
            return None
        t0, b0 = self._samples[0]
        t1, b1 = self._samples[-1]
        if t1 - t0 < 5:
            return None
        return int(round((b1 - b0) * 8 / 1000.0 / (t1 - t0)))

    # ------------------------------------------------------------ main loop
    def run(self):
        if self.start_delay:
            self._wait(self.start_delay)
        while not self._stop_ev.is_set():
            try:
                if not self._step():
                    break
            except Exception:
                log.exception("Fehler im Wächter %s", self.cid)
                try:
                    self._kill_proc()
                except Exception:
                    log.exception("ffmpeg für %s nicht beendet", self.cid)
                self._wait(5)
        self._kill_proc()

    def _step(self):
        svc = self.svc
        cam = svc.camera_config(self.cid)
        if cam is None:
            return False
        if not cam["enabled"]:
            self._set_state("disabled")
            self._wait(5)
            return True
        try:
            password = svc.secrets.get(self.cid) or ""
        except SecretsError:
            self._set_state("error", "secrets")
            self._wait(30)
            return True
        if cam["username"] and not password:
            self._set_state("no_password")
            self._wait(5)
            return True
        st = svc.storage_status()
        if not st.available:
            with self._lock:
                self.storage_problem = st.problem
                self.storage_full = st.full
            self._set_state("waiting_storage")
            self._wait(2)
            return True
        now = svc.clock.time()
        with self._lock:
            nxt = self.next_retry_at
            self._restart = False
        if nxt and now < nxt:
            if self.state in ("waiting_storage", "disabled", "no_password", "connecting"):
                self._set_state("retrying", "start")
            self._wait(min(nxt - now, 2))
            return True
        if not svc.acquire_start_slot(self._stop_ev):
            return False
        self._attempt(cam, password, st.path)
        return True

    def _signature(self, cam, password, storage_path):
        return (cam["url"], cam["username"], password, cam["folder"], cam["enabled"], storage_path,
                self.svc.segment_seconds())

    def _kill_proc(self):
        proc = self.proc
        if proc is not None:
            ff.stop_process(proc)
            self.svc.pids.remove(proc.pid)
            self.proc = None

    def _attempt(self, cam, password, storage_path):
        """One ffmpeg run. RTSP cameras go through a relay owned by this attempt."""
        addr = relay_mod.upstream_address(cam["url"])
        relay = None
        if addr is not None:
            try:
                relay = relay_mod.Relay(addr[0], addr[1], label=self.cid)
            except OSError as exc:
                log.error("Vermittler für %s nicht startbar: %s", self.cid, exc)
                self._fail(("error", "relay"), False)
                return
            log.info("Kamera %s: Verbindungsversuch zu %s über 127.0.0.1:%d", self.cid,
                     relay_mod.display_address(*addr), relay.port)
        else:
            log.info("Kamera %s: Verbindungsversuch zu %s (direkt)", self.cid, cam["url"])
        try:
            self._attempt_inner(cam, password, storage_path, relay)
        finally:
            if relay is not None:
                relay.close()

    def _attempt_inner(self, cam, password, storage_path, relay):
        svc = self.svc
        clock = svc.clock
        folder = cam["folder"]
        sig = self._signature(cam, password, storage_path)
        seg = svc.segment_seconds()
        cmd = ff.build_command(cam["url"], cam["username"], password, storage_path, folder, seg,
                               relay_port=relay.port if relay is not None else None)
        pattern = ff.output_pattern(storage_path, folder)
        try:
            cleanup.ensure_day_dirs(storage_path, folder, clock.now())
        except OSError as exc:
            log.warning("Tagesordner für %s nicht anlegbar: %s", folder, exc)
        self._set_state("connecting")
        started = clock.time()
        try:
            self.proc = ff.start_process(cmd)
        except OSError:
            self.proc = None
            self._fail(("error", "no_ffmpeg"), False)
            return
        del cmd  # holds the password
        svc.pids.add(self.proc.pid, pattern)
        best = [None]
        reader = threading.Thread(target=self._read_stderr, args=(self.proc, best),
                                  name="stderr-" + self.cid, daemon=True)
        reader.start()

        known = {}                 # path -> size of files written in this attempt
        last_progress = time.monotonic()
        last_total = 0
        last_daydirs = time.monotonic()
        recording = False
        outcome = None             # None = intentional stop, else "exit" / "stall"
        probed = False
        prev_current = None
        while True:
            if self._stop_ev.is_set():
                break
            with self._lock:
                restart = self._restart
                self._restart = False
            if restart:
                break
            cam2 = svc.camera_config(self.cid)
            try:
                pw2 = svc.secrets.get(self.cid) or ""
            except SecretsError:
                pw2 = None
            st = svc.storage_status()
            if cam2 is None or pw2 is None or not st.available or \
                    self._signature(cam2, pw2, st.path) != sig:
                break
            mono = time.monotonic()
            if mono - last_daydirs >= DAY_DIR_INTERVAL:
                last_daydirs = mono
                try:
                    cleanup.ensure_day_dirs(storage_path, folder, clock.now())
                except OSError as exc:
                    log.warning("Tagesordner für %s nicht anlegbar: %s", folder, exc)
            if self.proc.poll() is not None:
                outcome = "exit"
                break
            current = self._observe(storage_path, folder, started, known)
            total = sum(known.values())
            now = clock.time()
            if total > last_total:
                last_progress = mono
                last_total = total
                if total > HEADER_BYTES:
                    with self._lock:
                        self.last_data_at = now
                    if not recording:
                        recording = True
                        self._on_recording(now)
            with self._lock:
                self.current_file = current
                if recording:
                    self._samples.append((mono, total))
                    while self._samples and self._samples[0][0] < mono - BITRATE_WINDOW:
                        self._samples.popleft()
                    if self.connected_since and now - self.connected_since >= STABLE_RESET_SECONDS:
                        self.consecutive_failures = 0
            if current != prev_current:
                if prev_current is not None and recording and not probed:
                    probed = True
                    self._probe_async(prev_current)
                prev_current = current
            if mono - last_progress > STALL_SECONDS:
                outcome = "stall"
                break
            self._wake.wait(POLL)
            self._wake.clear()

        was_recording = recording
        self._kill_proc()
        reader.join(timeout=5)
        if outcome is None:
            # intentional stop (settings changed, storage gone, restart, shutdown)
            if was_recording:
                with self._lock:
                    self._gap_start = self.last_data_at
            self._set_state("connecting")
            return
        relay_info = None
        if relay is not None:
            relay.wait_settled(3.0)  # ffmpeg may give up while the upstream connect still runs
            relay_info = relay.summary()
        cls, retry_reason = combine_classification(best[0], relay_info)
        self._fail(cls, was_recording, stall=(outcome == "stall"), retry_reason=retry_reason,
                   camera_closed=bool(relay_info and relay_info.get("upstream_closed")))

    def _observe(self, storage_path, folder, started, known):
        """Update sizes of this attempt's files; return the file being written."""
        base = os.path.join(storage_path, folder)
        today = datetime.date.fromtimestamp(self.svc.clock.time())
        days = [(today + datetime.timedelta(days=d)).isoformat() for d in (-1, 0, 1)]
        newest, newest_m = None, None
        for day in days:
            d = os.path.join(base, day)
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for name in names:
                if not cleanup.FILE_RE.match(name):
                    continue
                p = os.path.join(d, name)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if p not in known and st.st_mtime < started - 2:
                    continue
                known[p] = st.st_size
                key = (st.st_mtime, name)
                if newest_m is None or key > newest_m:
                    newest, newest_m = p, key
        return newest

    def _probe_async(self, path):
        def work():
            info = ff.probe_video(path)
            if info:
                with self._lock:
                    self.video = info
        threading.Thread(target=work, name="ffprobe-" + self.cid, daemon=True).start()

    def _read_stderr(self, proc, best):
        budget, window_start = 30, time.monotonic()
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = self.svc.redactor.clean(raw.decode("utf-8", errors="replace").rstrip())
                if not line:
                    continue
                best[0] = ff.better(best[0], ff.classify_line(line))
                if time.monotonic() - window_start > 600:
                    budget, window_start = 30, time.monotonic()
                if budget > 0:
                    budget -= 1
                    log.info("ffmpeg[%s]: %s", self.cid, line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    # ------------------------------------------------------------ transitions
    def _on_recording(self, now):
        name = self._camera_name()
        with self._lock:
            gap = self._gap_start
            self._gap_start = None
            self.consecutive_auth = 0
            self.next_retry_at = None
            self._last_fail_state = None
        self._set_state("recording")
        with self._lock:
            self.connected_since = now
        if gap:
            self.svc.events.add("info", "{}: wieder verbunden, Aufnahme läuft (Lücke: {})".format(
                name, fmt_duration(now - gap)), self.cid)
        else:
            self.svc.events.add("info", "{}: verbunden, Aufnahme läuft".format(name), self.cid)

    def _camera_name(self):
        cam = self.svc.camera_config(self.cid)
        return cam["name"] if cam else self.cid

    def _fail(self, cls, was_recording, stall=False, retry_reason=None, camera_closed=False):
        now = self.svc.clock.time()
        name = self._camera_name()
        is_auth = cls is not None and cls[0] == ff.AUTH
        with self._lock:
            self.consecutive_failures += 1
            if is_auth:
                self.consecutive_auth += 1
            delay = retry_delay(is_auth, self.consecutive_failures, self.consecutive_auth)
            self.next_retry_at = now + delay
            if was_recording:
                self._interruptions.append(now)
                self._gap_start = self.last_data_at
            prev_fail = self._last_fail_state
        if is_auth:
            state, reason = "auth_failed", cls[1]
        elif was_recording or cls is None:
            if stall:
                reason = "stall"
            elif cls:
                reason = cls[1]
            elif was_recording:
                reason = "drop"
            else:
                reason = retry_reason or "start"
            state = "retrying"
        else:
            state, reason = ("unreachable" if cls[0] == ff.UNREACHABLE else "error"), cls[1]
        self._set_state(state, reason)
        with self._lock:
            self._last_fail_state = (state, reason)
        at = _at(now + delay, now)
        if was_recording:
            why = "keine Bilddaten mehr" if stall else (
                "die Kamera hat die Verbindung beendet" if camera_closed else "Verbindung abgebrochen")
            self.svc.events.add("warn", "{}: {} – neuer Versuch um {}".format(name, why, at), self.cid)
        if is_auth:
            self.svc.events.add("error", "{}: Anmeldung abgelehnt – nächster Versuch um {}".format(name, at),
                                self.cid)
        elif not was_recording and (state, reason) != prev_fail:
            title, _ = describe(state, reason, now)
            self.svc.events.add("error" if state != "retrying" else "warn",
                                "{}: {}".format(name, title), self.cid)
