"""Per-attempt TCP relay: 127.0.0.1:<ephemeral> <-> camera host:port.

Why: macOS Local Network privacy evaluates a process by its app identity. The
ffmpeg child has none (no bundle ID), so its LAN connections fail with
"No route to host" and the user cannot allow it anywhere. The Python process is
a real app bundle (Python.app) that macOS can list under
Systemeinstellungen > Datenschutz & Sicherheit > Lokales Netzwerk. So the
Python service opens the LAN connection and ffmpeg only talks to 127.0.0.1.

The relay is a dumb byte pump (no RTSP parsing). It records the outcome of the
most recent upstream connect so the camera worker can tell "camera
unreachable" apart from what ffmpeg prints about the closed local socket.
"""

import errno
import logging
import socket
import threading
import time

log = logging.getLogger("rekorder.relay")

CONNECT_TIMEOUT = 15.0
BUFSIZE = 64 * 1024
ACCEPT_POLL = 0.2

DEFAULT_PORTS = {"rtsp": 554, "rtsps": 322}

_NO_ROUTE = {errno.EHOSTUNREACH, getattr(errno, "EHOSTDOWN", -1)}
_NETWORK = {errno.ENETUNREACH, getattr(errno, "ENETDOWN", -1)}


def classify_error(exc):
    """Upstream connect exception -> reason (see camera._UNREACHABLE_WHY)."""
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, socket.timeout) or getattr(exc, "errno", None) == errno.ETIMEDOUT:
        return "timeout"
    if isinstance(exc, ConnectionRefusedError) or getattr(exc, "errno", None) == errno.ECONNREFUSED:
        return "refused"
    code = getattr(exc, "errno", None)
    if code in _NO_ROUTE:
        return "no_route"
    if code in _NETWORK:
        return "network"
    return "connect_failed"


def _default_connect(address, timeout):
    return socket.create_connection(address, timeout=timeout)


def _tune(sock, keepalive):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    if keepalive:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # macOS: TCP_KEEPALIVE = idle seconds before probes (Linux: TCP_KEEPIDLE)
            idle = getattr(socket, "TCP_KEEPALIVE", None) or getattr(socket, "TCP_KEEPIDLE", None)
            if idle is not None:
                sock.setsockopt(socket.IPPROTO_TCP, idle, 30)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass


class Relay:
    def __init__(self, host, port, connect_timeout=CONNECT_TIMEOUT, connect=None, label=""):
        self.host = host
        self.port_upstream = int(port)
        self.connect_timeout = connect_timeout
        self._connect = connect or _default_connect
        self.label = label
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._socks = set()
        self._threads = []
        # outcome of the most recent upstream connection
        self._failure = None          # reason string or None
        self._pending = 0             # connects in progress
        self._established = 0
        self._upstream_closed = False  # camera closed an established connection
        self._upstream_bytes = 0      # bytes received from camera on the latest connection
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(ACCEPT_POLL)
        self.port = self._listener.getsockname()[1]
        t = threading.Thread(target=self._accept_loop, name="relay-accept-%s" % label, daemon=True)
        self._threads.append(t)
        t.start()

    # ------------------------------------------------------------ public
    def summary(self):
        with self._lock:
            return {"failure": self._failure, "pending": self._pending, "established": self._established,
                    "upstream_closed": self._upstream_closed, "upstream_bytes": self._upstream_bytes}

    def wait_settled(self, timeout):
        """Wait until no upstream connect is in progress (or timeout)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self._pending == 0:
                    return True
            time.sleep(0.05)
        return False

    def close(self, join_timeout=1.0):
        self._closed.set()
        try:
            self._listener.close()
        except OSError:
            pass
        with self._lock:
            socks = list(self._socks)
            self._socks.clear()
            threads = list(self._threads)
        for s in socks:
            self._kill(s)
        deadline = time.monotonic() + join_timeout
        for t in threads:
            if t is threading.current_thread():
                continue
            t.join(max(0.0, deadline - time.monotonic()))
        # threads still blocked (e.g. in a connect) are daemons and exit on their own

    # ------------------------------------------------------------ internals
    @staticmethod
    def _kill(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)  # wakes a thread blocked in recv()
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _track(self, sock):
        with self._lock:
            if self._closed.is_set():
                return False
            self._socks.add(sock)
            return True

    def _spawn(self, target, *args):
        t = threading.Thread(target=target, args=args, name="relay-%s" % self.label, daemon=True)
        with self._lock:
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
        t.start()

    def _accept_loop(self):
        while not self._closed.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.settimeout(None)
            if not self._track(client):
                self._kill(client)
                break
            self._spawn(self._handle, client)

    def _handle(self, client):
        with self._lock:
            self._pending += 1
        upstream = None
        try:
            upstream = self._connect((self.host, self.port_upstream), self.connect_timeout)
        except Exception as exc:  # noqa: BLE001 - every failure is classified
            reason = classify_error(exc)
            with self._lock:
                self._pending -= 1
                self._failure = reason
            if not self._closed.is_set():
                log.info("Vermittler %s: Verbindung zu %s:%d fehlgeschlagen (%s: %s)", self.label,
                         self.host, self.port_upstream, reason, getattr(exc, "strerror", None) or exc)
            self._kill(client)
            return
        with self._lock:
            self._pending -= 1
            self._failure = None
            self._established += 1
            self._upstream_closed = False
            self._upstream_bytes = 0
        if not self._track(upstream):
            self._kill(upstream)
            self._kill(client)
            return
        upstream.settimeout(None)
        _tune(upstream, keepalive=True)
        _tune(client, keepalive=False)
        conn = {"done": False}  # set by whichever direction ends first
        self._spawn(self._pump, client, upstream, False, conn)
        self._pump(upstream, client, True, conn)

    def _pump(self, src, dst, from_upstream, conn):
        # Which side ended the connection: the side whose recv() saw EOF/error,
        # or the side our sendall() to it failed on.
        ended_by_upstream = False
        try:
            while True:
                try:
                    data = src.recv(BUFSIZE)
                except OSError:
                    ended_by_upstream = from_upstream
                    break
                if not data:
                    ended_by_upstream = from_upstream
                    break
                if from_upstream:
                    with self._lock:
                        self._upstream_bytes += len(data)
                try:
                    dst.sendall(data)
                except OSError:
                    ended_by_upstream = not from_upstream
                    break
        finally:
            with self._lock:
                first = not conn["done"]
                conn["done"] = True
                # counts only for the direction that noticed first, and not when we close
                if ended_by_upstream and first and not self._closed.is_set():
                    self._upstream_closed = True
            # closing either side closes the other
            for s in (src, dst):
                with self._lock:
                    self._socks.discard(s)
                self._kill(s)


def upstream_address(url):
    """(host, port) a relay must connect to for an rtsp/rtsps URL, else None."""
    import urllib.parse
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS or not parts.hostname:
        return None
    return parts.hostname, parts.port or DEFAULT_PORTS[scheme]


def display_address(host, port):
    return ("[%s]:%d" if ":" in host else "%s:%d") % (host, port)
