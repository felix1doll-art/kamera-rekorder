"""Retention / cleanup (spec 5.3).

This is the only code in the project that deletes files. It is written to
refuse rather than guess:

* never runs without the marker file, on '/', on the user's home directory,
  on paths less than 2 levels deep, on system folders, or on a storage path
  that runs through a symlink;
* candidates are only regular files (lstat, symlinks are never followed)
  exactly at <storage>/<folder>/<YYYY-MM-DD>/<HH-MM-SS>.mp4 with a valid date;
* files currently written by ffmpeg and files modified in the last 90 s are
  never touched;
* every candidate is re-checked immediately before os.unlink.

Free space is an injectable function; after each deletion the expected free
space is *estimated* (+ file size) instead of re-measured, so a file system
that frees space late (APFS snapshots) cannot trigger a deletion cascade
within one run.
"""

import datetime
import logging
import os
import re
import stat

from . import storage as storage_mod
from .util import fmt_bytes, fmt_gb_setting

log = logging.getLogger("rekorder.cleanup")

DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
FILE_RE = re.compile(r"^(\d{2})-(\d{2})-(\d{2})\.mp4$")
RECENT_SECONDS = 90
GB = 1000 ** 3


class Recording:
    __slots__ = ("path", "folder", "day", "name", "start_ts", "size", "mtime")

    def __init__(self, path, folder, day, name, start_ts, size, mtime):
        self.path = path
        self.folder = folder
        self.day = day
        self.name = name
        self.start_ts = start_ts
        self.size = size
        self.mtime = mtime

    def __repr__(self):
        return "Recording(%s/%s/%s)" % (self.folder, self.day, self.name)


def parse_start(day, name):
    """Local start time (epoch) from 'YYYY-MM-DD' and 'HH-MM-SS.mp4', or None."""
    d = DAY_RE.match(day)
    f = FILE_RE.match(name)
    if not d or not f:
        return None
    try:
        dt = datetime.datetime(int(d.group(1)), int(d.group(2)), int(d.group(3)),
                               int(f.group(1)), int(f.group(2)), int(f.group(3)))
    except ValueError:
        return None
    return dt.timestamp()


def safety_problem(storage_path, home=None):
    """None if cleanup may run on ``storage_path``, else a German reason."""
    home = home or storage_mod.user_home()
    if not isinstance(storage_path, str) or not os.path.isabs(storage_path):
        return "Speicherort ist kein vollständiger Pfad"
    norm = os.path.normpath(storage_path)
    if norm == "/":
        return "Speicherort ist „/“"
    if norm in (os.path.normpath(home), os.path.realpath(home)):
        return "Speicherort ist das Benutzerverzeichnis"
    if storage_mod.path_depth(norm) < 2:
        return "Speicherort liegt weniger als 2 Ordnerebenen tief"
    if storage_mod.is_system_path(norm):
        return "Speicherort ist ein Systemordner"
    if storage_mod.has_symlink_component(norm):
        return "Speicherort enthält einen symbolischen Link"
    if not os.path.isdir(norm):
        return "Speicherort existiert nicht"
    if not storage_mod.has_marker(norm):
        return "Markierungsdatei fehlt"
    return None


def _is_real_dir(entry):
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def scan(storage_path):
    """All recordings matching the strict layout. Never follows symlinks."""
    recs = []
    try:
        top = list(os.scandir(storage_path))
    except OSError as exc:
        log.warning("Speicherort nicht lesbar: %s", exc)
        return recs
    for cam in top:
        if cam.name.startswith(".") or not _is_real_dir(cam):
            continue
        try:
            days = list(os.scandir(cam.path))
        except OSError:
            continue
        for day in days:
            if not DAY_RE.match(day.name) or not _is_real_dir(day):
                continue
            try:
                files = list(os.scandir(day.path))
            except OSError:
                continue
            for f in files:
                if not FILE_RE.match(f.name):
                    continue
                try:
                    st = f.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                start = parse_start(day.name, f.name)
                if start is None:
                    continue
                recs.append(Recording(os.path.join(storage_path, cam.name, day.name, f.name),
                                      cam.name, day.name, f.name, start, st.st_size, st.st_mtime))
    recs.sort(key=lambda r: (r.start_ts, r.folder, r.path))
    return recs


class CleanupResult:
    def __init__(self):
        self.at = None
        self.refused = None          # German reason if cleanup did not run
        self.deleted_files = 0
        self.freed_bytes = 0
        self.reasons = []
        self.text = "Nichts zu löschen"
        self.no_deletable_left = False   # rule 3 wanted more but nothing deletable
        self.total_bytes = 0
        self.total_files = 0
        self.oldest_ts = None
        self.newest_ts = None
        self.folder_bytes = {}
        self.deleted_paths = []
        self.free_bytes_after = None

    def as_status(self, iso):
        return {"at": iso(self.at), "deleted_files": self.deleted_files,
                "freed_bytes": self.freed_bytes, "text": self.text}


class Cleaner:
    """Runs one cleanup pass. All side effects are injectable for tests."""

    def __init__(self, free_fn=storage_mod.free_bytes, unlink=os.unlink, home=None):
        self.free_fn = free_fn
        self.unlink = unlink
        self.home = home

    # -- per-file guard, called right before unlink
    def _still_safe(self, storage_path, rec, now_ts, current):
        expected = os.path.join(storage_path, rec.folder, rec.day, rec.name)
        if rec.path != expected or os.path.normpath(rec.path) in current:
            return False
        if rec.folder.startswith(".") or "/" in rec.folder or rec.folder in ("..", "."):
            return False
        if not DAY_RE.match(rec.day) or not FILE_RE.match(rec.name):
            return False
        try:
            for d in (os.path.join(storage_path, rec.folder), os.path.join(storage_path, rec.folder, rec.day)):
                if not stat.S_ISDIR(os.lstat(d).st_mode):
                    return False
            st = os.lstat(rec.path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        if now_ts - st.st_mtime < RECENT_SECONDS:
            return False
        return True

    def run(self, storage_path, retention, now_ts, current_files=()):
        res = CleanupResult()
        res.at = now_ts
        problem = safety_problem(storage_path, self.home)
        if problem:
            res.refused = problem
            res.text = "Nicht aufgeräumt: " + problem
            return res
        storage_path = os.path.normpath(storage_path)
        current = {os.path.normpath(p) for p in current_files if p}
        recs = scan(storage_path)
        total = sum(r.size for r in recs)

        def protected(r):
            return os.path.normpath(r.path) in current or (now_ts - r.mtime) < RECENT_SECONDS

        deletable = [r for r in recs if not protected(r)]
        deleted = []
        deleted_ids = set()

        def delete(r):
            if id(r) in deleted_ids:
                return False
            deleted_ids.add(id(r))  # never try the same file twice
            if not self._still_safe(storage_path, r, now_ts, current):
                return False
            try:
                self.unlink(r.path)
            except OSError as exc:
                log.warning("Löschen fehlgeschlagen (%s): %s", r.path, exc)
                return False
            deleted.append(r)
            return True

        reasons = []
        # Rule 1: max age
        if retention.get("max_age_enabled"):
            days = int(retention["max_age_days"])
            cutoff = now_ts - days * 86400
            n = 0
            for r in deletable:
                if r.start_ts < cutoff and delete(r):
                    n += 1
            if n:
                reasons.append("älter als {} {}".format(days, "Tag" if days == 1 else "Tage"))
        # Rule 2: max total size
        if retention.get("max_total_enabled"):
            limit = float(retention["max_total_gb"]) * GB
            remaining = total - sum(r.size for r in deleted)
            n = 0
            for r in deletable:
                if remaining <= limit:
                    break
                if delete(r):
                    remaining -= r.size
                    n += 1
            if n:
                reasons.append("mehr als {} GB belegt".format(fmt_gb_setting(retention["max_total_gb"])))
        # Rule 3: always keep min_free_gb free
        need = float(retention["min_free_gb"]) * GB
        free = self.free_fn(storage_path)
        if free is not None:
            n = 0
            for r in deletable:
                if free >= need:
                    break
                if delete(r):
                    free += r.size
                    n += 1
            if free < need:
                res.no_deletable_left = True
            if n:
                reasons.append("weniger als {} GB frei".format(fmt_gb_setting(retention["min_free_gb"])))
            res.free_bytes_after = free
        else:
            log.warning("Freier Speicherplatz konnte nicht ermittelt werden.")

        self._remove_empty_days(storage_path, now_ts)

        res.deleted_files = len(deleted)
        res.freed_bytes = sum(r.size for r in deleted)
        res.deleted_paths = [r.path for r in deleted]
        res.reasons = reasons
        if deleted:
            res.text = "{} {} gelöscht ({}): {}".format(
                len(deleted), "Aufnahme" if len(deleted) == 1 else "Aufnahmen",
                fmt_bytes(res.freed_bytes), ", ".join(reasons))
        gone = {id(r) for r in deleted}
        left = [r for r in recs if id(r) not in gone]
        res.total_bytes = sum(r.size for r in left)
        res.total_files = len(left)
        if left:
            res.oldest_ts = left[0].start_ts
            res.newest_ts = max(r.start_ts for r in left)
        for r in left:
            res.folder_bytes[r.folder] = res.folder_bytes.get(r.folder, 0) + r.size
        return res

    def _remove_empty_days(self, storage_path, now_ts):
        today = datetime.date.fromtimestamp(now_ts)
        keep = {today.isoformat(), (today + datetime.timedelta(days=1)).isoformat()}
        try:
            cams = [e for e in os.scandir(storage_path) if not e.name.startswith(".") and _is_real_dir(e)]
        except OSError:
            return
        for cam in cams:
            try:
                days = [e for e in os.scandir(cam.path) if DAY_RE.match(e.name) and _is_real_dir(e)]
            except OSError:
                continue
            for day in days:
                if day.name in keep:
                    continue
                try:
                    entries = os.listdir(day.path)
                    if entries == [".DS_Store"]:
                        ds = os.path.join(day.path, ".DS_Store")
                        if stat.S_ISREG(os.lstat(ds).st_mode):
                            os.unlink(ds)
                            entries = []
                    if not entries:
                        os.rmdir(day.path)
                except OSError:
                    pass


def ensure_day_dirs(storage_path, folder, now_dt):
    """Create today's and tomorrow's day folder (segment muxer does not mkdir)."""
    created = []
    base = os.path.join(storage_path, folder)
    for delta in (0, 1):
        day = (now_dt.date() + datetime.timedelta(days=delta)).isoformat()
        p = os.path.join(base, day)
        if not os.path.isdir(p):
            os.makedirs(p, exist_ok=True)
            created.append(p)
    return created
