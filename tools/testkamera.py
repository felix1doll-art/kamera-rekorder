#!/usr/bin/python3
"""Künstliche Videoquelle für Tests des Kamera-Rekorders.

Liefert ein endloses Testbild (H.264 in MPEG-TS) über TCP auf 127.0.0.1.
Jeder ffmpeg-Lauf nimmt genau einen Client an; die Schleife startet ihn neu,
damit sich der Rekorder wieder verbinden kann.

    /usr/bin/python3 tools/testkamera.py --port 19554
    -> im Rekorder als Adresse  tcp://127.0.0.1:19554  eintragen
       (dafür muss KR_ALLOW_TEST_URLS=1 gesetzt sein)

Beenden mit Strg+C oder SIGTERM (beendet auch den ffmpeg-Kindprozess).
"""

import argparse
import os
import signal
import subprocess
import sys
import time


def build_command(ffmpeg, port, size, rate, gop):
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-re",
            "-f", "lavfi", "-i", "testsrc2=size={}:rate={}".format(size, rate),
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", str(gop),
            "-f", "mpegts", "tcp://127.0.0.1:{}?listen=1".format(port)]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=19554)
    ap.add_argument("--size", default="640x360")
    ap.add_argument("--rate", type=int, default=12)
    ap.add_argument("--gop", type=int, default=24)
    ap.add_argument("--ffmpeg", default=os.environ.get("KR_FFMPEG") or "/opt/homebrew/bin/ffmpeg")
    args = ap.parse_args(argv)

    state = {"stop": False, "child": None}

    def on_signal(signum, frame):
        state["stop"] = True
        child = state["child"]
        if child is not None and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    cmd = build_command(args.ffmpeg, args.port, args.size, args.rate, args.gop)
    sys.stderr.write("testkamera: tcp://127.0.0.1:{}\n".format(args.port))
    sys.stderr.flush()
    while not state["stop"]:
        child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        state["child"] = child
        while child.poll() is None:
            try:
                child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        state["child"] = None
        if not state["stop"]:
            time.sleep(0.3)
    child = state["child"]
    if child is not None and child.poll() is None:
        child.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
