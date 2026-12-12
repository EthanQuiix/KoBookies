"""
Secrets at rest, and secrets in anything printed.

Every secret the app keeps - the Anna's Archive key, the Gemini key, the
Dropbox app key and token, the reader's SSH password - is written to
config.json encrypted with Windows DPAPI, tied to your Windows account on this
computer. Another account, another machine, or anyone who copies the file gets
bytes they cannot use. Nothing has to be typed to unlock it: Windows does that
when you sign in.

The other half is keeping secrets out of everything that gets shown or written
down - error messages, the downloads panel, app.log. Every secret this module
sees is remembered, and redact() blanks it (and anything shaped like
`key=...` in a URL) wherever it turns up.

Away from Windows there is no DPAPI, and storing secrets readably is exactly
what this module exists to prevent - so there they are kept for the session
only and left out of config.json.
"""

from __future__ import annotations

import base64
import copy
import io
import re
import sys
import threading
from collections.abc import Callable
from typing import Any

PREFIX = "dpapi:v1:"
MASK = "***"
# not a secret: it only ties these blobs to this app, so another program
# running as you cannot simply ask DPAPI to open them without knowing it
_ENTROPY = b"KoBookies config secrets v1"
# what secrets were tied to before the rename: still opened, then re-encrypted
# with _ENTROPY the next time config.json is written (see legacy_opened)
_LEGACY_ENTROPY = (b"Shelfwright config secrets v1",)
_MIN_REDACT = 6          # shorter values would blank ordinary words in a log

# where secrets live in config.json ("kindle" is the old name of "koreader")
SECRET_FIELDS: tuple[tuple[str, ...], ...] = (
    ("key",),
    ("ai", "api_key"),
    ("dropbox", "app_key"),
    ("dropbox", "refresh_token"),
    ("dropbox", "access_token"),
    ("koreader", "password"),
    ("kindle", "password"),
)

# secret-looking values in URLs, headers and the like, whatever their value
_PATTERNS = [
    (re.compile(r"([?&;](?:key|api_key|apikey|access_token|refresh_token|token|"
                r"password|secret|code_verifier)=)[^&\s'\"<>]+", re.I), r"\1" + MASK),
    (re.compile(r"(\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1" + MASK),
    (re.compile(r"(x-goog-api-key['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+", re.I), r"\1" + MASK),
]

_known: set[str] = set()
_known_lock = threading.Lock()
# fields found encrypted but unreadable here (another account or computer)
unreadable: set[str] = set()
# set when a secret was opened with a legacy entropy, so it gets rewritten
legacy_opened: set[str] = set()


class SecretError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# DPAPI
# --------------------------------------------------------------------------- #

def available() -> bool:
    return sys.platform == "win32"


def _dpapi(data: bytes, protect: bool, entropy: bytes = _ENTROPY) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> tuple[Blob, Any]:
        buf = ctypes.create_string_buffer(raw, len(raw))
        return Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                   ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    src, _keep1 = blob(data)
    ent, _keep2 = blob(entropy)
    out = Blob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None,
              CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        raise SecretError(f"DPAPI refused (error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


# swappable for tests and for platforms without DPAPI
protect_bytes: Callable[[bytes], bytes] = lambda raw: _dpapi(raw, True)
unprotect_bytes: Callable[[bytes], bytes] = lambda raw: _dpapi(raw, False)
legacy_unprotect_bytes: list[Callable[[bytes], bytes]] = [
    (lambda raw, e=e: _dpapi(raw, False, e)) for e in _LEGACY_ENTROPY]


def is_protected(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def protect(value: str) -> str:
    remember(value)
    return PREFIX + base64.b64encode(protect_bytes(value.encode("utf-8"))).decode("ascii")


def unprotect(value: str) -> str:
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
    except Exception as exc:
        raise SecretError("cannot be decrypted with this Windows account") from exc
    for attempt, opener in enumerate([unprotect_bytes, *legacy_unprotect_bytes]):
        try:
            plain = opener(raw).decode("utf-8")
        except Exception:
            continue
        if attempt:
            legacy_opened.add(value[:24])
        remember(plain)
        return plain
    raise SecretError("cannot be decrypted with this Windows account")


# --------------------------------------------------------------------------- #
# config.json
# --------------------------------------------------------------------------- #

def _walk(cfg: dict[str, Any], path: tuple[str, ...]) -> tuple[dict | None, str]:
    node: Any = cfg
    for part in path[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
    return (node if isinstance(node, dict) else None), path[-1]


def has_plaintext(cfg: dict[str, Any]) -> bool:
    """Does this config, as read from disk, still hold any secret readably?"""
    for path in SECRET_FIELDS:
        node, leaf = _walk(cfg, path)
        if node is not None and isinstance(node.get(leaf), str) and node[leaf] \
                and not is_protected(node[leaf]):
            return True
    return False


def decrypt_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """The config as the app uses it: secrets readable, in memory only."""
    out = copy.deepcopy(cfg)
    for path in SECRET_FIELDS:
        node, leaf = _walk(out, path)
        if node is None or not isinstance(node.get(leaf), str) or not node[leaf]:
            continue
        if is_protected(node[leaf]):
            try:
                node[leaf] = unprotect(node[leaf])
            except SecretError:
                # copied from another account or computer: unusable here, so it
                # is treated as never set and the person is asked to re-enter it
                del node[leaf]
                unreadable.add(".".join(path))
        else:
            remember(node[leaf])        # a pre-encryption config; migrated on save
    return out


def encrypt_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """The config as written to disk: every secret encrypted, or left out."""
    out = copy.deepcopy(cfg)
    for path in SECRET_FIELDS:
        node, leaf = _walk(out, path)
        if node is None or leaf not in node:
            continue
        value = node[leaf]
        if not isinstance(value, str) or not value or is_protected(value):
            continue
        if not available():
            del node[leaf]                # never write a readable secret
            continue
        node[leaf] = protect(value)
    return out


# --------------------------------------------------------------------------- #
# keeping secrets out of what is shown and logged
# --------------------------------------------------------------------------- #

def remember(value: str) -> None:
    """Note a secret, so redact() blanks it wherever it appears."""
    if isinstance(value, str) and len(value) >= _MIN_REDACT:
        with _known_lock:
            _known.add(value)


def redact(text: Any) -> str:
    text = "" if text is None else str(text)
    with _known_lock:
        known = sorted(_known, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, MASK)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_known(text: str) -> str:
    """Only exact secrets - for responses, where URL-shaped data is legitimate."""
    with _known_lock:
        known = sorted(_known, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, MASK)
    return text


class RedactingStream(io.TextIOBase):
    """Wraps stdout/stderr (and so app.log) so secrets never reach them."""

    def __init__(self, inner: Any):
        self._inner = inner

    def write(self, s: str | bytes) -> int:
        # some writers (click, behind Flask's start-up banner) hand over bytes
        # when the stream has no binary buffer - which this one deliberately
        # lacks, since a raw buffer would be a way around the redaction
        text = s.decode(self.encoding or "utf-8", "replace") if isinstance(s, bytes) else s
        self._inner.write(redact(text))
        return len(s)

    def flush(self) -> None:
        try:
            self._inner.flush()
        except (AttributeError, ValueError, OSError):
            pass

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        try:
            return self._inner.isatty()
        except (AttributeError, ValueError):
            return False

    @property
    def encoding(self) -> str:                         # type: ignore[override]
        return getattr(self._inner, "encoding", "utf-8")

    def fileno(self) -> int:
        return self._inner.fileno()

    def reconfigure(self, **kwargs: Any) -> None:
        reconfigure = getattr(self._inner, "reconfigure", None)
        if reconfigure:
            reconfigure(**kwargs)
