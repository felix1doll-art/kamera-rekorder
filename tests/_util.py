"""Shared test helpers. Importing this puts app/ on sys.path."""

import os
import shutil
import socket
import sys
import tempfile

PROJECT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
APP = os.path.join(PROJECT, "app")
if APP not in sys.path:
    sys.path.insert(0, APP)

# Temp dirs live inside the project (path with spaces, no symlinks such as
# /var -> /private/var, which the storage rules would reject on purpose).
TMP_BASE = os.path.join(PROJECT, ".testtmp")


def make_tempdir(prefix="t-"):
    os.makedirs(TMP_BASE, exist_ok=True)
    return os.path.realpath(tempfile.mkdtemp(prefix=prefix, dir=TMP_BASE))


def remove_tempdir(path):
    shutil.rmtree(path, ignore_errors=True)
    try:
        os.rmdir(TMP_BASE)  # only succeeds when empty
    except OSError:
        pass


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


FFMPEG = os.environ.get("KR_FFMPEG") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = os.environ.get("KR_FFPROBE") or "/opt/homebrew/bin/ffprobe"


def have_ffmpeg():
    return os.access(FFMPEG, os.X_OK) and os.access(FFPROBE, os.X_OK)
