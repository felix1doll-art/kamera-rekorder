"""Credential URL building and redaction of secrets from any text we store.

Every line that comes out of ffmpeg, every event text and every log record is
passed through ``Redactor.clean`` before it is stored anywhere.
"""

import re
import threading
import urllib.parse

# scheme://userinfo@  -> scheme://***@   (userinfo may or may not contain ':')
_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/@]*@")

MASK = "***"


def quote_userinfo(value):
    """URL-encode a username/password for the userinfo part (RFC 3986)."""
    return urllib.parse.quote(value, safe="")


def build_credential_url(url, username, password):
    """Insert URL-encoded credentials into ``url`` (which has none itself).

    Returns ``url`` unchanged when no username is given.
    """
    if not username:
        return url
    parts = urllib.parse.urlsplit(url)
    userinfo = quote_userinfo(username)
    if password:
        userinfo += ":" + quote_userinfo(password)
    netloc = userinfo + "@" + parts.netloc
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def variants(secret):
    """All spellings of a secret that could show up in output."""
    out = set()
    if not secret:
        return out
    out.add(secret)
    out.add(urllib.parse.quote(secret, safe=""))
    out.add(urllib.parse.quote(secret))
    out.add(urllib.parse.quote_plus(secret))
    out.add(urllib.parse.quote(secret, safe="").lower())  # lower-case percent escapes
    try:
        out.add(secret.encode("utf-8").decode("latin-1"))  # mojibake rendering
    except Exception:
        pass
    return {v for v in out if v}


def redact_text(text, secrets=()):
    if not text:
        return text
    spellings = set()
    for s in secrets:
        spellings |= variants(s)
    # longest first so that a short secret contained in a longer one does not
    # leave parts of the longer one behind
    for s in sorted(spellings, key=len, reverse=True):
        if s in text:
            text = text.replace(s, MASK)
    return _USERINFO_RE.sub(lambda m: m.group(1) + MASK + "@", text)


class Redactor:
    """Thread-safe registry of all currently known passwords."""

    def __init__(self):
        self._lock = threading.Lock()
        self._secrets = {}
        # Old values stay masked for the lifetime of the process: a dying
        # ffmpeg may still print a URL containing the previous password.
        self._retired = []

    def _retire(self, key):
        old = self._secrets.pop(key, None)
        if old and old not in self._retired:
            self._retired.append(old)
            del self._retired[:-50]

    def set_secret(self, key, value):
        with self._lock:
            if self._secrets.get(key) != value:
                self._retire(key)
            if value:
                self._secrets[key] = value

    def forget(self, key):
        with self._lock:
            self._retire(key)

    def clean(self, text):
        with self._lock:
            secrets = list(self._secrets.values()) + list(self._retired)
        return redact_text(text, secrets)


# Process wide instance used by the logging filter and the event log.
GLOBAL = Redactor()
