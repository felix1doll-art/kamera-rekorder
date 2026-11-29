"""Entry point: ``python3 -m rekorder`` (cwd = app/)."""

import logging
import logging.handlers
import os
import signal
import sys
import threading

from . import VERSION, redact
from .config import default_home


class RedactFilter(logging.Filter):
    """Last line of defence: no password reaches a log handler."""

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg = redact.GLOBAL.clean(msg)
        record.args = None
        if record.exc_info:
            import traceback
            record.exc_text = redact.GLOBAL.clean("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        return True


def setup_logging(home):
    logs = os.path.join(home, "logs")
    os.makedirs(logs, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(os.path.join(logs, "rekorder.log"), maxBytes=2 * 1024 * 1024,
                                              backupCount=4, encoding="utf-8")  # 5 files x 2 MB
    fh.setFormatter(fmt)
    fh.addFilter(RedactFilter())
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(fmt)
    sh.addFilter(RedactFilter())
    root.addHandler(sh)


def main():
    home = os.path.realpath(default_home())
    os.makedirs(home, exist_ok=True)
    setup_logging(home)
    log = logging.getLogger("rekorder")
    from .server import make_server
    from .service import Service

    service = Service(home)
    try:
        httpd = make_server(service)
    except OSError as exc:
        log.error("Web-Oberfläche konnte nicht gestartet werden: %s", exc)
        return 2
    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, on_signal)
    service.start()
    t = threading.Thread(target=httpd.serve_forever, name="http", daemon=True)
    t.start()
    host, port = httpd.server_address[:2]
    log.info("Kamera-Rekorder %s läuft: http://localhost:%d (Daten: %s)", VERSION, port, home)
    sys.stderr.write("Kamera-Rekorder {} läuft: http://localhost:{}\n".format(VERSION, port))
    sys.stderr.flush()
    while not stop.wait(1.0):
        pass
    log.info("Beende …")
    httpd.shutdown()
    httpd.server_close()
    service.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
