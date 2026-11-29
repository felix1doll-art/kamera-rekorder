"""The recording service: config, workers, storage checks, cleanup, status."""

import logging
import os
import subprocess
import threading
import time

from . import VERSION
from . import cleanup as cleanup_mod
from . import config as config_mod
from . import doorbird
from . import redact
from . import storage as storage_mod
from . import benachrichtigung
from .camera import CameraWorker
from .config import ValidationError
from .events import EventLog
from .ffmpeg import PidRegistry
from .secrets import SecretsError, make_store
from .util import Clock, fmt_gb_setting, iso

log = logging.getLogger("rekorder.service")

STORAGE_CHECK_INTERVAL = 5      # spec: <= 10 s
CLEANUP_INTERVAL = 60
START_SPACING = 2.0             # spec: >= 2 s between camera starts
NO_SPACE_WARN_INTERVAL = 3600


FALLBACK_MAIL_DELAY = 90         # so lange im Ausweichbetrieb, bevor eine Mail kommt
PRIMARY_PROBE_INTERVAL = 60      # externe Platte: Zugriffsprobe höchstens so oft wiederholen


class StorageStatus:
    def __init__(self, path, available, problem, full, is_external, volume_name, total, free):
        self.fallback = False            # True = Ausweichbetrieb (intern statt gewähltem Speicherort)
        self.primary_path = None
        self.primary_problem = None
        self.path = path
        self.available = available
        self.problem = problem
        self.full = full
        self.is_external = is_external
        self.volume_name = volume_name
        self.total = total
        self.free = free


def retention_text(r):
    days = r["max_age_days"]
    age = "nach {} {}".format(days, "Tag" if days == 1 else "Tagen")
    free = "weniger als {} GB frei sind".format(fmt_gb_setting(r["min_free_gb"]))
    total = "mehr als {} GB belegt sind".format(fmt_gb_setting(r["max_total_gb"]))
    if r["max_age_enabled"]:
        cond = (total + " oder " + free) if r["max_total_enabled"] else free
        return "Aufnahmen werden {} gelöscht – früher, wenn {}.".format(age, cond)
    cond = (total + " oder " + free) if r["max_total_enabled"] else free
    return "Aufnahmen werden aufbewahrt, bis {} – dann werden die ältesten gelöscht.".format(cond)


class Service:
    def __init__(self, home, clock=None, secret_store=None, free_fn=None, ismount=os.path.ismount,
                 opener=None, volumes_dir="/Volumes", mailer=None):
        os.makedirs(home, exist_ok=True)
        self.home = os.path.realpath(home)
        self.logs_dir = os.path.join(self.home, "logs")
        os.makedirs(self.logs_dir, exist_ok=True)
        self.clock = clock or Clock()
        self.redactor = redact.GLOBAL
        self.config = config_mod.ConfigStore(self.home)
        self.events = EventLog(os.path.join(self.logs_dir, "ereignisse.jsonl"), self.redactor, self.clock)
        self.secrets = secret_store or make_store(self.home, self.redactor)
        self.pids = PidRegistry(os.path.join(self.logs_dir, "ffmpeg.pids"))
        self.free_fn = free_fn or storage_mod.free_bytes
        self.cleaner = cleanup_mod.Cleaner(free_fn=self.free_fn)
        self.ismount = ismount
        self.volumes_dir = volumes_dir
        self.opener = opener or (lambda argv: subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                                               stdout=subprocess.DEVNULL,
                                                               stderr=subprocess.DEVNULL))
        self.started_at = self.clock.time()
        self.workers = {}
        self._workers_lock = threading.Lock()
        self._slot_lock = threading.Lock()
        self._last_slot = None
        self._cleanup_lock = threading.Lock()
        self._storage_lock = threading.RLock()
        self._cleanup_requested = threading.Event()
        self._stop = threading.Event()
        self._storage = None
        self._last_cleanup = None
        self._last_cleanup_mono = None  # monotonic() may start near 0
        self._last_no_space_warn = None
        self._last_refusal = None
        self._house = None
        # Ausweichbetrieb (storage.fallback_internal)
        self.fallback_path = config_mod.default_storage_path(self.home)
        self.mailer = mailer if mailer is not None else benachrichtigung.senden
        self._probe_ok_until = 0.0
        self._probe_fehler = None  # zuletzt gemerkter Fehlstatus der Probe (bis _probe_ok_until)
        self._ausweich_datei = os.path.join(self.logs_dir, "ausweichbetrieb.json")
        self._ausweich = benachrichtigung.zustand_lesen(self._ausweich_datei)
        self._mail_laeuft = False

    # ------------------------------------------------------------ accessors used by workers
    def camera_config(self, cid):
        return self.config.camera(cid)

    def segment_seconds(self):
        return self.config.get()["segment_seconds"]

    def storage_path(self):
        return os.path.normpath(self.config.get()["storage"]["path"])

    def storage_status(self):
        st = self._storage
        if st is None:
            st = self.check_storage_now()
        return st

    def acquire_start_slot(self, stop_event):
        """Block until at least START_SPACING s passed since the last ffmpeg start."""
        while not stop_event.is_set():
            with self._slot_lock:
                now = time.monotonic()
                if self._last_slot is None or now - self._last_slot >= START_SPACING:
                    self._last_slot = now
                    return True
                wait = START_SPACING - (now - self._last_slot)
            stop_event.wait(min(wait, 0.5))
        return False

    def current_files(self):
        with self._workers_lock:
            workers = list(self.workers.values())
        return [p for p in (w.current_path() for w in workers) if p]

    # ------------------------------------------------------------ lifecycle
    def start(self, run_workers=True):
        self.pids.kill_leftovers()
        cfg = self.config.get()
        default_path = config_mod.default_storage_path(self.home)
        if os.path.normpath(cfg["storage"]["path"]) == default_path or cfg["storage"].get("fallback_internal"):
            # The internal default folder is ours (and the fallback); (re)create it with its marker.
            try:
                storage_mod.prepare_storage(default_path, self.clock.time())
            except ValidationError as exc:
                log.error("Standard-Speicherort nicht anlegbar: %s", exc.message)
        self.events.add("info", "Aufnahmedienst gestartet (Version {})".format(VERSION))
        self.check_storage_now(initial=True)
        for cam in cfg["cameras"]:
            try:
                self.secrets.get(cam["id"])  # warm the cache, register for redaction
            except SecretsError as exc:
                log.error("Passwort für %s nicht lesbar: %s", cam["id"], exc)
        if run_workers:
            for i, cam in enumerate(cfg["cameras"]):
                self._start_worker(cam["id"], delay=i * START_SPACING)
        self._house = threading.Thread(target=self._housekeeping, name="housekeeping", daemon=True)
        self._house.start()

    def _start_worker(self, cid, delay=0.0):
        w = CameraWorker(self, cid, start_delay=delay)
        with self._workers_lock:
            self.workers[cid] = w
        w.start()
        return w

    def stop(self):
        self._stop.set()
        with self._workers_lock:
            workers = list(self.workers.values())
        for w in workers:
            w.stop()
        for w in workers:
            w.join(timeout=20)
        if self._house:
            self._house.join(timeout=5)
        self.events.add("info", "Aufnahmedienst beendet")

    def _housekeeping(self):
        last_check = time.monotonic()
        while not self._stop.is_set():
            try:
                mono = time.monotonic()
                if mono - last_check >= STORAGE_CHECK_INTERVAL:
                    last_check = mono
                    self.check_storage_now()
                if (self._cleanup_requested.is_set() or self._last_cleanup_mono is None or
                        mono - self._last_cleanup_mono >= CLEANUP_INTERVAL):
                    self._cleanup_requested.clear()
                    self.run_cleanup()
            except Exception:
                log.exception("Fehler in der Hintergrundprüfung")
            self._stop.wait(1.0)

    # ------------------------------------------------------------ storage
    def check_storage_now(self, initial=False):
        with self._storage_lock:
            return self._check_storage_locked()

    def _status_for(self, path):
        """Status eines Speicherorts inkl. Platz; externe Platte zuerst per Unterprozess prüfen (TCC)."""
        root = storage_mod.volume_root(path)
        if root is not None and self.ismount(root) and time.monotonic() < self._probe_ok_until \
                and self._probe_fehler is not None and self._probe_fehler.path == path:
            # Fehlschlag gilt bis zur nächsten Probe weiter – sonst springt der Status zurück
            # auf „verfügbar“, obwohl macOS das Schreiben weiter verweigert.
            f = self._probe_fehler
            return StorageStatus(f.path, False, f.problem, False, True, f.volume_name, None, None)
        if root is not None and self.ismount(root) and time.monotonic() >= self._probe_ok_until:
            ok = storage_mod.probe_access(path)
            if not ok:
                problem = ("macOS fragt nach der Erlaubnis für die Festplatte „{}“ (Datenschutz & Sicherheit › "
                           "Dateien und Ordner › Python › Wechseldatenträger).".format(root.split("/")[2])
                           if ok is None else
                           "Auf die Festplatte „{}“ kann nicht zugegriffen werden (Erlaubnis oder Ordner fehlt)."
                           .format(root.split("/")[2]))
                self._probe_ok_until = time.monotonic() + PRIMARY_PROBE_INTERVAL
                self._probe_fehler = StorageStatus(path, False, problem, False, True, root.split("/")[2], None, None)
                return StorageStatus(path, False, problem, False, True, root.split("/")[2], None, None)
            self._probe_fehler = None
            self._probe_ok_until = time.monotonic() + PRIMARY_PROBE_INTERVAL
        base = storage_mod.check_storage(path, ismount=self.ismount,
                                         internal_name=storage_mod.internal_volume_name(self.volumes_dir))
        total = free = None
        full = False
        if base.available:
            total, _ = storage_mod.disk_usage(path)
            free = self.free_fn(path)
            if free is not None and free < storage_mod.MIN_FREE_BYTES:
                # clean up first; pause only if that does not help
                if self._last_cleanup_mono is None or time.monotonic() - self._last_cleanup_mono > 10:
                    self.run_cleanup()
                    free = self.free_fn(path)
                full = free is not None and free < storage_mod.MIN_FREE_BYTES
        problem = base.problem
        if full:
            problem = "Speicher voll: weniger als 1 GB frei."
        return StorageStatus(path, base.available and not full, problem, full, base.is_external,
                             base.volume_name, total, free)

    def _check_storage_locked(self):
        path = self.storage_path()
        st = self._status_for(path)
        if (not st.available and self.config.get()["storage"].get("fallback_internal")
                and os.path.normpath(path) != os.path.normpath(self.fallback_path)):
            fb = self._status_for(self.fallback_path)
            if fb.available:
                fb.fallback = True
                fb.primary_path = path
                fb.primary_problem = st.problem
                fb.problem = "Ausweichbetrieb – es wird intern auf diesem Mac aufgenommen. " + (st.problem or "")
                st = fb
        prev = self._storage
        self._storage = st
        self._ausweich_pruefen(st)
        if prev is None or prev.available != st.available or prev.problem != st.problem or prev.path != st.path:
            if not st.available:
                if st.full:
                    self.events.add("error", "Speicher voll – Aufnahme pausiert, bis wieder mindestens 1 GB frei ist")
                else:
                    self.events.add("error", "Speicherort nicht verfügbar: " + (st.problem or ""))
            elif st.fallback and (prev is None or not prev.fallback):
                self.events.add("warn", "Ausweichbetrieb: " + (st.primary_problem or "") +
                                " – Aufnahme läuft intern weiter ({})".format(st.path))
            elif prev is not None and prev.fallback and not st.fallback:
                self.events.add("info", "Gewählter Speicherort wieder verfügbar – Aufnahme läuft dort weiter")
            elif prev is not None and not prev.available and prev.path == st.path:
                self.events.add("info", "Speicherort wieder verfügbar – Aufnahme geht weiter")
            self._wake_workers()
        return st

    def _ausweich_pruefen(self, st):
        """Benachrichtigung: nach FALLBACK_MAIL_DELAY im Ausweichbetrieb, und wenn die Platte wieder da ist."""
        now = self.clock.time()
        z = self._ausweich
        if st.fallback:
            if not z.get("seit"):
                z = self._ausweich = {"seit": now, "grund": st.primary_problem, "mail": False}
                benachrichtigung.zustand_schreiben(self._ausweich_datei, z)
            elif not z.get("mail") and now - z["seit"] >= FALLBACK_MAIL_DELAY:
                self._mail_async("weg", dict(z, grund=st.primary_problem, ziel=st.primary_path, intern=st.path))
        elif z.get("seit") and st.available:
            if z.get("mail"):
                self._mail_async("zurueck", dict(z, ziel=st.path))
            self._ausweich = {}
            benachrichtigung.zustand_schreiben(self._ausweich_datei, {})

    def _mail_async(self, art, daten):
        if self._mail_laeuft:
            return
        self._mail_laeuft = True

        def lauf():
            try:
                if art == "weg":
                    ok = self.mailer(*benachrichtigung.text_weg(daten))
                    if ok and self._ausweich.get("seit") == daten.get("seit"):
                        self._ausweich["mail"] = True
                        benachrichtigung.zustand_schreiben(self._ausweich_datei, self._ausweich)
                else:
                    self.mailer(*benachrichtigung.text_zurueck(daten, self.clock.time()))
            except Exception:
                log.exception("Mail zum Ausweichbetrieb nicht gesendet")
            finally:
                self._mail_laeuft = False
        threading.Thread(target=lauf, name="mail", daemon=True).start()

    def _wake_workers(self):
        with self._workers_lock:
            for w in self.workers.values():
                w.wake()

    # ------------------------------------------------------------ cleanup
    def run_cleanup(self):
        with self._cleanup_lock:
            cfg = self.config.get()
            path = os.path.normpath(cfg["storage"]["path"])
            st = self._storage
            fb = os.path.normpath(self.fallback_path)
            if cfg["storage"].get("fallback_internal") and path != fb:
                # Ausweichordner (intern) immer aufräumen; die externe Platte nur, wenn sie gerade nutzbar ist
                # (ohne macOS-Erlaubnis würde schon das Auflisten hängen).
                res_fb = self.cleaner.run(fb, cfg["retention"], self.clock.time(), self.current_files())
                if res_fb.deleted_files:
                    self.events.add("info", "Ausweichordner: " + res_fb.text)
                if st is None or st.fallback or not st.available:
                    self._last_cleanup = res_fb
                    self._last_cleanup_mono = time.monotonic()
                    return res_fb
            res = self.cleaner.run(path, cfg["retention"], self.clock.time(), self.current_files())
            self._last_cleanup = res
            self._last_cleanup_mono = time.monotonic()
        if res.refused:
            if res.refused != self._last_refusal:
                log.warning("Aufräumen verweigert: %s", res.refused)
                if res.refused not in ("Markierungsdatei fehlt", "Speicherort existiert nicht"):
                    # storage may still be usable for recording, but nothing gets deleted
                    self.events.add("warn", "Alte Aufnahmen werden nicht gelöscht: " + res.refused)
            self._last_refusal = res.refused
            return res
        self._last_refusal = None
        if res.deleted_files:
            self.events.add("info", res.text)
        if res.no_deletable_left:
            now = self.clock.time()
            if self._last_no_space_warn is None or now - self._last_no_space_warn >= NO_SPACE_WARN_INTERVAL:
                self._last_no_space_warn = now
                self.events.add("warn", "Auf dem Speicherort sind weniger als {} GB frei, aber es gibt keine "
                                        "alten Aufnahmen mehr, die gelöscht werden könnten.".format(
                                            fmt_gb_setting(cfg["retention"]["min_free_gb"])))
        return res

    # ------------------------------------------------------------ status
    def status(self):
        cfg = self.config.get()
        now = self.clock.time()
        st = self.storage_status()
        cl = self._last_cleanup
        cams = []
        with self._workers_lock:
            workers = dict(self.workers)
        for cam in cfg["cameras"]:
            w = workers.get(cam["id"])
            snap = w.snapshot() if w else {
                "state": "connecting", "level": "warn", "state_text": "Wird gestartet", "detail": "",
                "since": None, "connected_since": None, "last_data_at": None, "next_retry_at": None,
                "bitrate_kbps": None, "current_file": None, "interruptions_24h": 0, "video": None}
            item = {"id": cam["id"], "name": cam["name"], "folder": cam["folder"], "url": cam["url"],
                    "username": cam["username"], "enabled": cam["enabled"],
                    "has_password": self.secrets.has(cam["id"])}
            item.update(snap)
            item["recordings_bytes"] = (cl.folder_bytes.get(cam["folder"], 0) if cl and not cl.refused else None)
            cams.append(item)
        r = cfg["retention"]
        rec_bytes = cl.total_bytes if cl and not cl.refused else None
        rates = [c["bitrate_kbps"] for c in cams if c["state"] == "recording" and c["bitrate_kbps"]]
        bpd = int(sum(rates) * 1000 / 8 * 86400) if rates else None
        days = None
        if bpd and st.free is not None and rec_bytes is not None:
            usable = rec_bytes + st.free - float(r["min_free_gb"]) * cleanup_mod.GB
            if r["max_total_enabled"]:
                usable = min(usable, float(r["max_total_gb"]) * cleanup_mod.GB)
            days = round(max(0.0, usable) / bpd, 1)
        storage = {
            "path": st.path, "available": st.available, "problem": st.problem,
            "fallback": st.fallback, "primary_path": st.primary_path,
            "is_external": st.is_external, "volume_name": st.volume_name,
            "disk_total_bytes": st.total, "disk_free_bytes": st.free,
            "recordings_bytes": rec_bytes,
            "recordings_files": cl.total_files if cl and not cl.refused else None,
            "oldest_recording": iso(cl.oldest_ts) if cl and not cl.refused else None,
            "newest_recording": iso(cl.newest_ts) if cl and not cl.refused else None,
            "bytes_per_day_estimate": bpd,
            "days_capacity_estimate": days,
        }
        return {
            "version": VERSION, "now": iso(now), "uptime_seconds": int(now - self.started_at),
            "overall": self._overall(st, cams),
            "storage": storage, "retention": r, "retention_text": retention_text(r),
            "last_cleanup": cl.as_status(iso) if cl else None,
            "cameras": cams,
        }

    def _overall(self, st, cams):
        if not st.available:
            if st.full:
                return {"level": "error", "text": "Speicher voll – die Aufnahme ist angehalten"}
            return {"level": "error", "text": "Speicherort nicht verfügbar – es wird nicht aufgenommen"}
        enabled = [c for c in cams if c["enabled"]]
        for level in ("error", "warn"):
            bad = [c for c in enabled if c["level"] == level]
            if bad:
                text = "{}: {}".format(bad[0]["name"], bad[0]["state_text"])
                problems = len([c for c in enabled if c["level"] in ("error", "warn")])
                if problems > 1:
                    text += " (insgesamt {} Kameras mit Problemen)".format(problems)
                return {"level": level, "text": text}
        # Nothing is being recorded in these two cases, so do not show a green "all fine".
        if not cams:
            return {"level": "warn", "text": "Noch keine Kamera eingerichtet – es wird nichts aufgenommen"}
        if not enabled:
            return {"level": "warn", "text": "Keine Kamera eingeschaltet – es wird nichts aufgenommen"}
        off = len(cams) - len(enabled)
        if len(enabled) == 1:
            text = "Die Kamera nimmt auf" if not off else "1 Kamera nimmt auf"
        else:
            text = "Alle {} Kameras nehmen auf".format(len(enabled)) if not off else \
                "{} Kameras nehmen auf".format(len(enabled))
        if off:
            text += ", {} {} ausgeschaltet".format(off, "ist" if off == 1 else "sind")
        return {"level": "ok", "text": text}

    # ------------------------------------------------------------ changes (API)
    def set_retention(self, body):
        def fn(cfg):
            cfg["retention"] = config_mod.validate_retention(body, cfg["retention"])
            return cfg["retention"]
        r = self.config.update(fn)
        self.events.add("info", "Aufbewahrung geändert: " + retention_text(r))
        self.run_cleanup()
        self.check_storage_now()

    def set_storage(self, body):
        if not isinstance(body, dict) or set(body) - {"path"}:
            raise ValidationError("Ungültige Anfrage.")
        path = storage_mod.validate_new_storage_path(body.get("path"), ismount=self.ismount)
        storage_mod.prepare_storage(path, self.clock.time())
        old = self.storage_path()

        def fn(cfg):
            cfg["storage"]["path"] = path
        self.config.update(fn)
        if old != path:
            self.events.add("info", "Speicherort geändert: {} (bisherige Aufnahmen bleiben in {})".format(path, old))
        else:
            self.events.add("info", "Speicherort neu eingerichtet: {}".format(path))
        self.check_storage_now()
        self._wake_workers()
        self._cleanup_requested.set()

    def _camera_fields(self, body, partial):
        allowed = {"name", "url", "username", "password", "enabled"}
        if partial:
            allowed.add("clear_password")
        if not isinstance(body, dict):
            raise ValidationError("Ungültige Anfrage.")
        unknown = [k for k in body if k not in allowed]
        if unknown:
            raise ValidationError("Unbekanntes Feld: {}".format(unknown[0]), unknown[0])
        out = {}
        if "name" in body or not partial:
            out["name"] = config_mod.validate_name(body.get("name"))
        if "url" in body or not partial:
            out["url"] = config_mod.validate_url(body.get("url"))
        if "username" in body or not partial:
            out["username"] = config_mod.validate_username(body.get("username"))
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise ValidationError("Bitte Ein oder Aus wählen.", "enabled")
            out["enabled"] = body["enabled"]
        elif not partial:
            out["enabled"] = True
        if "password" in body:
            out["password"] = config_mod.validate_password(body.get("password"))
        if "clear_password" in body:
            if not isinstance(body["clear_password"], bool):
                raise ValidationError("Ungültige Anfrage.", "clear_password")
            out["clear_password"] = body["clear_password"]
        return out

    def add_camera(self, body):
        f = self._camera_fields(body, partial=False)
        cfg = self.config.get()
        if len(cfg["cameras"]) >= config_mod.MAX_CAMERAS:
            raise ValidationError("Es können höchstens {} Kameras eingerichtet werden.".format(
                config_mod.MAX_CAMERAS))
        cid = config_mod.new_camera_id({c["id"] for c in cfg["cameras"]})
        if f.get("password"):
            self._set_password(cid, f["password"])

        def fn(c):
            folder = config_mod.derive_folder(f["name"], [x["folder"] for x in c["cameras"]])
            c["cameras"].append({"id": cid, "name": f["name"], "folder": folder, "url": f["url"],
                                 "username": f["username"], "enabled": f["enabled"]})
        try:
            self.config.update(fn)
        except Exception:
            if f.get("password"):
                self._delete_password(cid, quiet=True)
            raise
        self.events.add("info", "Kamera „{}“ hinzugefügt".format(f["name"]), cid)
        self._start_worker(cid)  # start spacing is enforced by acquire_start_slot
        return cid

    def update_camera(self, cid, body):
        if self.config.camera(cid) is None:
            raise ValidationError("Diese Kamera gibt es nicht (mehr).", status=404)
        f = self._camera_fields(body, partial=True)
        old = self.config.camera(cid)
        if f.get("password"):
            self._set_password(cid, f["password"])
        elif f.get("clear_password"):
            self._delete_password(cid)

        def fn(c):
            for cam in c["cameras"]:
                if cam["id"] == cid:
                    for k in ("name", "url", "username", "enabled"):
                        if k in f:
                            cam[k] = f[k]
        self.config.update(fn)
        new = self.config.camera(cid)
        connection_changed = (old["url"] != new["url"] or old["username"] != new["username"] or
                              old["enabled"] != new["enabled"] or bool(f.get("password")) or
                              bool(f.get("clear_password")))
        self.events.add("info", "Einstellungen der Kamera „{}“ geändert".format(new["name"]), cid)
        with self._workers_lock:
            w = self.workers.get(cid)
        if w and connection_changed:
            w.restart()

    def delete_camera(self, cid):
        cam = self.config.camera(cid)
        if cam is None:
            raise ValidationError("Diese Kamera gibt es nicht (mehr).", status=404)

        def fn(c):
            c["cameras"] = [x for x in c["cameras"] if x["id"] != cid]
        self.config.update(fn)
        with self._workers_lock:
            w = self.workers.pop(cid, None)
        if w:
            w.stop()
            w.join(timeout=20)
        self._delete_password(cid, quiet=True)
        self.events.add("info", "Kamera „{}“ entfernt (Aufnahmen bleiben erhalten)".format(cam["name"]), cid)

    def restart_camera(self, cid):
        if self.config.camera(cid) is None:
            raise ValidationError("Diese Kamera gibt es nicht (mehr).", status=404)
        with self._workers_lock:
            w = self.workers.get(cid)
        if w is None or not w.is_alive():
            w = self._start_worker(cid)
        w.restart()
        self.events.add("info", "Kamera „{}“: neu verbinden angefordert".format(self.config.camera(cid)["name"]),
                        cid)

    def camera_info(self, cid):
        """Model/firmware of a DoorBird station via its LAN API (on request only)."""
        cam = self.config.camera(cid)
        if cam is None:
            raise ValidationError("Diese Kamera gibt es nicht (mehr).", status=404)
        password = self.secrets.get(cid)
        if not password:
            raise ValidationError("Für diese Kamera ist kein Passwort hinterlegt.", status=409)
        try:
            return doorbird.fetch_info(cam["url"], cam.get("username"), password)
        except doorbird.DeviceInfoError as exc:
            raise ValidationError(exc.message, status=exc.status)

    def request_cleanup(self):
        self.run_cleanup()
        self.check_storage_now()

    def open_folder(self, body):
        if not isinstance(body, dict) or set(body) - {"camera_id"}:
            raise ValidationError("Ungültige Anfrage.")
        st = self.storage_status()
        root = os.path.realpath(st.path)
        if not storage_mod.check_storage(st.path, ismount=self.ismount).available:
            raise ValidationError("Der Speicherort ist gerade nicht verfügbar.", status=409)
        target = root
        cid = body.get("camera_id")
        if cid is not None:
            cam = self.config.camera(cid) if isinstance(cid, str) else None
            if cam is None:
                raise ValidationError("Diese Kamera gibt es nicht (mehr).", "camera_id", status=404)
            candidate = os.path.join(root, cam["folder"])
            if os.path.isdir(candidate):
                target = candidate
        real = os.path.realpath(target)
        if real != root and not real.startswith(root + os.sep):
            raise ValidationError("Dieser Ordner liegt nicht im Speicherort.", status=400)
        self.opener(["/usr/bin/open", real])
        return real

    # ------------------------------------------------------------ passwords
    def _set_password(self, cid, password):
        try:
            self.secrets.set(cid, password)
        except SecretsError as exc:
            raise ValidationError(str(exc), "password", status=500)

    def _delete_password(self, cid, quiet=False):
        try:
            self.secrets.delete(cid)
        except SecretsError as exc:
            if not quiet:
                raise ValidationError(str(exc), "password", status=500)
            log.warning("Passwort für %s nicht entfernt: %s", cid, exc)

    def volumes(self):
        return {"locations": storage_mod.list_locations(config_mod.default_storage_path(self.home),
                                                        self.storage_path(), self.volumes_dir, self.ismount)}
