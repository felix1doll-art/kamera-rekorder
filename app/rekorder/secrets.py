"""Password storage: macOS Keychain (default) or a JSON file (tests only).

Selected via environment variable ``KR_SECRETS`` (``keychain`` | ``file``).
Passwords are cached in memory; nothing in here ever logs a password.
"""

import binascii
import json
import os
import re
import subprocess
import threading

from .util import atomic_write_json

SECURITY = "/usr/bin/security"
DEFAULT_SERVICE = "KameraRekorder"
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_NOT_FOUND_RC = 44


class SecretsError(Exception):
    """Raised with a German, password-free message."""


def _check_token(value, what):
    if not _SAFE_TOKEN.match(value or ""):
        raise SecretsError("Ungültiger {} für den Schlüsselbund.".format(what))


def parse_security_g_output(stderr_text):
    """Parse the ``password:`` line printed by ``find-generic-password -g``.

    Formats seen on macOS:
      password: "plain ascii"
      password: 0x61622022635C24C3A4  "ab "c\\134$\\303\\244"
      password:            (empty)
    The 0x form is unambiguous hex of the raw bytes. ``-w`` is not used
    because its hex output cannot be told apart from a password like 'deadbeef'.
    """
    for line in stderr_text.splitlines():
        if not line.startswith("password:"):
            continue
        rest = line[len("password:"):].strip()
        if not rest:
            return ""
        m = re.match(r"^0x([0-9A-Fa-f]*)", rest)
        if m:
            return binascii.unhexlify(m.group(1)).decode("utf-8", errors="replace")
        if rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
            return rest[1:-1]
        return rest
    raise SecretsError("Antwort des Schlüsselbunds nicht verstanden.")


class KeychainBackend:
    name = "keychain"

    def __init__(self, service=None, security=SECURITY, timeout=15):
        self.service = service or os.environ.get("KR_KEYCHAIN_SERVICE") or DEFAULT_SERVICE
        _check_token(self.service, "Dienstname")
        self.security = security
        self.timeout = timeout

    def get(self, account):
        _check_token(account, "Kontoname")
        try:
            proc = subprocess.run(
                [self.security, "find-generic-password", "-a", account, "-s", self.service, "-g"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired):
            raise SecretsError("Der Schlüsselbund konnte nicht gelesen werden.")
        if proc.returncode == _NOT_FOUND_RC:
            return None
        if proc.returncode != 0:
            raise SecretsError("Der Schlüsselbund konnte nicht gelesen werden (Code {}).".format(proc.returncode))
        return parse_security_g_output(proc.stderr.decode("utf-8", errors="replace"))

    def set(self, account, password):
        _check_token(account, "Kontoname")
        hexpw = binascii.hexlify(password.encode("utf-8")).decode("ascii")
        # The command goes through stdin of `security -i`, so the password (even
        # hex encoded) never shows up in the process list.
        command = "add-generic-password -U -a {} -s {} -X {}\n".format(account, self.service, hexpw)
        try:
            proc = subprocess.run([self.security, "-i"], input=command.encode("ascii"),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired):
            raise SecretsError("Das Passwort konnte nicht im Schlüsselbund gespeichert werden.")
        # `security -i` returns 0 even if the inner command failed; check output.
        out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        if proc.returncode != 0 or "error" in out.lower() or "security:" in out.lower():
            raise SecretsError("Das Passwort konnte nicht im Schlüsselbund gespeichert werden.")
        if self.get(account) != password:
            raise SecretsError("Das Passwort wurde im Schlüsselbund nicht korrekt gespeichert.")

    def delete(self, account):
        _check_token(account, "Kontoname")
        try:
            proc = subprocess.run(
                [self.security, "delete-generic-password", "-a", account, "-s", self.service],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired):
            raise SecretsError("Das Passwort konnte nicht aus dem Schlüsselbund entfernt werden.")
        if proc.returncode not in (0, _NOT_FOUND_RC):
            raise SecretsError("Das Passwort konnte nicht aus dem Schlüsselbund entfernt werden.")


class FileBackend:
    """``<HOME>/secrets.json`` with mode 0600. Only meant for tests."""
    name = "file"

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise SecretsError("Die Passwortdatei ist nicht lesbar.")

    def get(self, account):
        with self._lock:
            value = self._load().get(account)
            return value if isinstance(value, str) else None

    def set(self, account, password):
        with self._lock:
            data = self._load()
            data[account] = password
            atomic_write_json(self.path, data, mode=0o600)

    def delete(self, account):
        with self._lock:
            data = self._load()
            if account in data:
                del data[account]
                atomic_write_json(self.path, data, mode=0o600)


class SecretStore:
    """Caching facade; also registers every known password with the redactor."""

    def __init__(self, backend, redactor=None):
        self.backend = backend
        self.redactor = redactor
        self._cache = {}
        self._lock = threading.Lock()

    def _register(self, account, value):
        if self.redactor is not None:
            self.redactor.set_secret(account, value)

    def get(self, account):
        with self._lock:
            if account in self._cache:
                return self._cache[account]
        value = self.backend.get(account)
        with self._lock:
            self._cache[account] = value
        self._register(account, value)
        return value

    def has(self, account):
        try:
            return bool(self.get(account))
        except SecretsError:
            return False

    def set(self, account, password):
        self._register(account, password)  # mask before anything can print it
        self.backend.set(account, password)
        with self._lock:
            self._cache[account] = password

    def delete(self, account):
        self.backend.delete(account)
        with self._lock:
            self._cache[account] = None
        if self.redactor is not None:
            self.redactor.forget(account)


def make_store(home, redactor=None):
    kind = (os.environ.get("KR_SECRETS") or "keychain").strip().lower()
    if kind == "file":
        backend = FileBackend(os.path.join(home, "secrets.json"))
    elif kind == "keychain":
        backend = KeychainBackend()
    else:
        raise SystemExit("KR_SECRETS muss 'keychain' oder 'file' sein.")
    return SecretStore(backend, redactor)
