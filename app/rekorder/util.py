"""Small helpers: clock, time formatting, German number formatting, atomic writes."""

import datetime
import json
import os
import tempfile
import time


class Clock:
    """Wall clock. Tests replace it with a FakeClock (same interface)."""

    def time(self):
        return time.time()

    def now(self):
        return datetime.datetime.fromtimestamp(self.time()).astimezone()


class FakeClock(Clock):
    def __init__(self, t):
        self.t = float(t)

    def time(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def iso(ts):
    """Epoch seconds -> ISO 8601 local time with offset, or None."""
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def iso_dt(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.isoformat(timespec="seconds")


def hhmm(ts):
    """Epoch -> '15:07' local time."""
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M")


def de_number(value, decimals=1):
    """1.8 -> '1,8' (German decimal comma)."""
    text = "{:.{}f}".format(value, decimals)
    return text.replace(".", ",")


def fmt_bytes(n):
    """Bytes -> '1,8 GB' / '350 MB' (decimal units, German comma)."""
    n = float(n or 0)
    if n >= 1e9:
        return de_number(n / 1e9, 1) + " GB"
    if n >= 1e6:
        return de_number(n / 1e6, 0) + " MB"
    if n >= 1e3:
        return de_number(n / 1e3, 0) + " kB"
    return "{} Bytes".format(int(n))


def fmt_duration(seconds):
    """Seconds -> '2 Std. 10 Min.' / '3 Min. 5 Sek.' / '12 Sek.'."""
    seconds = int(max(0, round(seconds)))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return "{} {} {} Std.".format(days, "Tag" if days == 1 else "Tage", hours)
    if hours:
        return "{} Std. {} Min.".format(hours, minutes)
    if minutes:
        return "{} Min. {} Sek.".format(minutes, secs)
    return "{} Sek.".format(secs)


def fmt_gb_setting(value):
    """Setting value (int/float GB) -> '10' or '2,5'."""
    if float(value).is_integer():
        return str(int(value))
    return de_number(value, 1)


def atomic_write_bytes(path, data, mode=0o644):
    """Write file atomically (tmp file in same dir + os.replace)."""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj, mode=0o644):
    data = json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    atomic_write_bytes(path, data, mode)
