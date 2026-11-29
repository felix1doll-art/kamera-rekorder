"""Event log: ring buffer (500) + logs/ereignisse.jsonl (rotated at 5 MB, 1 predecessor)."""

import collections
import json
import logging
import os
import threading

from .util import Clock, iso

log = logging.getLogger("rekorder.events")

RING_SIZE = 500
ROTATE_BYTES = 5 * 1024 * 1024
LEVELS = ("info", "warn", "error")


class EventLog:
    def __init__(self, path, redactor, clock=None, rotate_bytes=ROTATE_BYTES):
        self.path = path
        self.redactor = redactor
        self.clock = clock or Clock()
        self.rotate_bytes = rotate_bytes
        self._lock = threading.Lock()
        self._ring = collections.deque(maxlen=RING_SIZE)
        self._load_previous()

    def _load_previous(self):
        lines = []
        for p in (self.path + ".1", self.path):
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    lines.extend(fh.readlines()[-RING_SIZE:])
            except OSError:
                pass
        for line in lines[-RING_SIZE:]:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and "text" in ev:
                self._ring.append(ev)

    def add(self, level, text, camera_id=None):
        if level not in LEVELS:
            level = "info"
        text = self.redactor.clean(str(text))
        ev = {"at": iso(self.clock.time()), "level": level, "camera_id": camera_id, "text": text}
        with self._lock:
            self._ring.append(ev)
            try:
                self._append(ev)
            except OSError as exc:
                log.warning("Ereignis konnte nicht gespeichert werden: %s", exc)
        getattr(log, "warning" if level != "info" else "info")("[%s] %s", camera_id or "-", text)
        return ev

    def _append(self, ev):
        try:
            if os.path.getsize(self.path) >= self.rotate_bytes:
                os.replace(self.path, self.path + ".1")
        except FileNotFoundError:
            pass
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

    def latest(self, limit=100):
        with self._lock:
            items = list(self._ring)
        items.reverse()
        return items[:max(0, limit)]
