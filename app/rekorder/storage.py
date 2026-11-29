"""Storage location: availability rules (spec 5.2), marker file, path validation, volumes."""

import json
import os
import subprocess
import sys

from .config import ValidationError
from .util import atomic_write_bytes, iso

MARKER = ".kamera-rekorder"
MIN_FREE_BYTES = 1 * 1000 ** 3  # below this (after cleanup) recording pauses ("Speicher voll")

SYSTEM_DIRS = ("/System", "/Library", "/private", "/usr", "/bin", "/sbin", "/etc", "/var",
               "/Applications", "/tmp", "/cores", "/dev", "/opt")


def user_home():
    return os.path.realpath(os.path.expanduser("~"))


def path_depth(path):
    return len([p for p in os.path.normpath(path).split("/") if p])


def volume_root(path):
    """'/Volumes/Name/a/b' -> '/Volumes/Name', else None."""
    parts = os.path.normpath(path).split("/")
    if len(parts) >= 3 and parts[0] == "" and parts[1] == "Volumes" and parts[2]:
        return "/Volumes/" + parts[2]
    return None


def is_system_path(path):
    norm = os.path.normpath(path)
    for d in SYSTEM_DIRS:
        if norm == d or norm.startswith(d + "/"):
            return True
    return False


def has_symlink_component(path):
    """True if ``path`` (absolute, existing or not) runs through a symlink."""
    norm = os.path.normpath(path)
    current = "/"
    for part in [p for p in norm.split("/") if p]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            return True
        if not os.path.exists(current):
            break
    return False


def marker_path(storage_path):
    return os.path.join(storage_path, MARKER)


def write_marker(storage_path, now_ts):
    data = json.dumps({"app": "Kamera-Rekorder", "created_at": iso(now_ts)}, ensure_ascii=False)
    atomic_write_bytes(marker_path(storage_path), data.encode("utf-8") + b"\n")


def has_marker(storage_path):
    p = marker_path(storage_path)
    return os.path.isfile(p) and not os.path.islink(p)


def disk_usage(path):
    """(total_bytes, free_bytes) or (None, None)."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None, None
    return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize


def free_bytes(path):
    return disk_usage(path)[1]


class StorageState:
    def __init__(self, path, available, problem, is_external, volume_name):
        self.path = path
        self.available = available
        self.problem = problem
        self.is_external = is_external
        self.volume_name = volume_name

    def __repr__(self):
        return "StorageState(available=%r, problem=%r)" % (self.available, self.problem)


def internal_volume_name(volumes_dir="/Volumes"):
    """Name of the system volume (the /Volumes entry that links to '/')."""
    try:
        for name in sorted(os.listdir(volumes_dir)):
            p = os.path.join(volumes_dir, name)
            if os.path.islink(p) and os.path.realpath(p) == "/":
                return name
    except OSError:
        pass
    return "Interner Speicher"


def check_storage(path, ismount=os.path.ismount, access=os.access, internal_name=None):
    """Apply the availability rules of spec 5.2 (except the free-space rule).

    ``ismount`` and ``access`` are injectable for tests.
    """
    root = volume_root(path) if isinstance(path, str) else None
    is_external = root is not None
    vol_name = root.split("/")[2] if root else (internal_name or internal_volume_name())

    def bad(problem):
        return StorageState(path, False, problem, is_external, vol_name)

    if not isinstance(path, str) or not os.path.isabs(path):
        return bad("Der Speicherort ist kein vollständiger Pfad.")
    if root is not None and not ismount(root):
        return bad("Die Festplatte „{}“ ist nicht angeschlossen.".format(vol_name))
    if not os.path.isdir(path):
        return bad("Der Ordner {} existiert nicht.".format(path))
    if not access(path, os.W_OK | os.X_OK):
        return bad("In den Ordner {} kann nicht geschrieben werden.".format(path))
    if not has_marker(path):
        return bad("Im Speicherort fehlt die Markierungsdatei „{}“. Bitte den Speicherort "
                   "unter „Speicherort ändern“ neu auswählen.".format(MARKER))
    return StorageState(path, True, None, is_external, vol_name)


def validate_new_storage_path(path, home=None, ismount=os.path.ismount):
    """Checks for PUT /api/storage. Returns the normalized real path or raises."""
    home = home or user_home()
    if not isinstance(path, str) or not path.strip():
        raise ValidationError("Bitte einen Ordner angeben.", "path")
    path = path.strip()
    if not os.path.isabs(path):
        raise ValidationError("Bitte einen vollständigen Pfad angeben (beginnt mit /).", "path")
    if "\x00" in path or any(ord(c) < 32 for c in path):
        raise ValidationError("Der Pfad enthält ungültige Zeichen.", "path")
    norm = os.path.normpath(path)
    for candidate in (norm, os.path.realpath(norm)):
        if candidate == "/":
            raise ValidationError("Der oberste Ordner „/“ kann nicht verwendet werden.", "path")
        if candidate in (home, os.path.realpath(home)):
            raise ValidationError("Das Benutzerverzeichnis selbst kann nicht verwendet werden – "
                                  "bitte einen Unterordner wählen.", "path")
        if is_system_path(candidate):
            raise ValidationError("Systemordner können nicht als Speicherort verwendet werden.", "path")
        if path_depth(candidate) < 2:
            raise ValidationError("Bitte einen Unterordner wählen, nicht {}.".format(candidate), "path")
    root = volume_root(norm)
    if root is not None:
        if os.path.islink(root) or not ismount(root):
            raise ValidationError("Die Festplatte „{}“ ist nicht angeschlossen.".format(root.split("/")[2]), "path")
        if norm == root:
            raise ValidationError("Bitte einen Ordner auf der Festplatte wählen, nicht die ganze "
                                  "Festplatte (z. B. {}/KameraRekorder).".format(root), "path")
    return os.path.realpath(norm)


def prepare_storage(path, now_ts):
    """Create the folder if needed and write the marker. Raises ValidationError."""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        raise ValidationError("Der Ordner konnte nicht angelegt werden.", "path")
    if not os.path.isdir(path) or not os.access(path, os.W_OK | os.X_OK):
        raise ValidationError("In diesen Ordner kann nicht geschrieben werden.", "path")
    try:
        if not has_marker(path):
            write_marker(path, now_ts)
        probe = os.path.join(path, ".schreibtest")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.unlink(probe)
    except OSError:
        raise ValidationError("In diesen Ordner kann nicht geschrieben werden.", "path")


def list_locations(home_storage, current_path, volumes_dir="/Volumes", ismount=os.path.ismount):
    """Suggestions for GET /api/volumes."""
    out = []
    internal = internal_volume_name(volumes_dir)
    total, free = disk_usage(home_storage if os.path.exists(home_storage) else os.path.dirname(home_storage))
    out.append({"label": "Interner Speicher (Standard)", "path": home_storage, "volume_name": internal,
                "is_external": False, "total_bytes": total, "free_bytes": free,
                "is_current": os.path.normpath(current_path) == os.path.normpath(home_storage)})
    try:
        names = sorted(os.listdir(volumes_dir))
    except OSError:
        names = []
    for name in names:
        vol = os.path.join(volumes_dir, name)
        if name.startswith(".") or os.path.islink(vol) or not ismount(vol):
            continue
        if os.path.realpath(vol) == "/":
            continue
        suggestion = os.path.join(vol, "KameraRekorder")
        total, free = disk_usage(vol)
        out.append({"label": "Festplatte „{}“".format(name), "path": suggestion, "volume_name": name,
                    "is_external": True, "total_bytes": total, "free_bytes": free,
                    "is_current": os.path.normpath(current_path) == os.path.normpath(suggestion)})
    if not any(loc["is_current"] for loc in out):
        root = volume_root(current_path)
        total, free = disk_usage(current_path)
        out.append({"label": "Aktueller Speicherort", "path": current_path,
                    "volume_name": root.split("/")[2] if root else internal,
                    "is_external": root is not None, "total_bytes": total, "free_bytes": free,
                    "is_current": True})
    return out


_PROBE = """
import os, sys
p = sys.argv[1]
os.listdir(p)
t = os.path.join(p, '.zugriffstest')
with open(t, 'wb') as fh:
    fh.write(b'ok')
os.unlink(t)
"""


def probe_access(path, timeout=10):
    """Lesen + Schreiben im Unterprozess mit Zeitlimit. True = ok, False = verweigert/Fehler,
    None = hängt (macOS wartet auf die Freigabe „Wechseldatenträger“; ohne sie blockiert schon
    os.listdir im LaunchAgent). Schützt den Dienst vor dem Hängen."""
    try:
        r = subprocess.run([sys.executable, "-I", "-c", _PROBE, path], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    except OSError:
        return False
    return r.returncode == 0
