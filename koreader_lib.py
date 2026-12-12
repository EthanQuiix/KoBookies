#!/usr/bin/env python3
"""
KOReader client over SSH - the device side of the library.

KOReader has an SSH server built in (Network -> SSH server), so a reader on the
same WiFi can be browsed and written to without a cable. It is dropbear on port
2222, the user is root, and OpenSSH's sftp-server is installed alongside it -
so transfers go over SFTP. `scp` is frequently *not* installed on these
devices, which is why it is never used here.

Three ways to log in, all supported, because KOReader offers all three:
  * a password (root/root out of the box on some builds)
  * an ECDSA/RSA key, with the public half in KOReader's settings/SSH/authorized_keys
  * nothing at all, if "Login without password (DANGEROUS)" is ticked

Shaped deliberately like dropbox_lib.Dropbox: same method names, same return
shapes, so webapp.py can treat the two collections alike and the page can browse
either with one explorer.
"""

from __future__ import annotations

import re
import socket
import stat
from pathlib import Path
from typing import Any, Callable

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

# KOReader's own defaults, so a first connection usually needs only the IP
DEFAULT_PORT = 2222
DEFAULT_USER = "root"
DEFAULT_ROOT = "/mnt/us/books"

TIMEOUT = 20
CHUNK = 256 * 1024

# what counts as a book. KOReader keeps reading progress in "<Book>.sdr" folders
# full of .lua files, plus thumbnail caches - counting any of that would report
# dozens of differences that are not books at all
BOOK_EXTS = {
    "epub", "pdf", "mobi", "azw", "azw3", "kfx", "djvu", "djv", "cbz", "cbr",
    "fb2", "zip", "txt", "rtf", "doc", "docx", "chm", "html", "htm", "md",
}
SKIP_DIRS = {".sdr", ".kobo", ".adobe-digital-editions", "system", ".git"}


def local_name(remote_path: str) -> str:
    """
    The last part of a remote path, safe to use as a file name on this machine.

    Remote names come from another system with other rules: a backslash is an
    ordinary character on the reader or in Dropbox, but a folder separator on
    Windows, so "..\\..\\x.epub" would otherwise land outside the folder.
    """
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", remote_path.rsplit("/", 1)[-1])
    name = name.strip(" .")
    return name or "book"


class KOReaderError(RuntimeError):
    """Anything that went wrong, phrased for a person rather than a log."""


# --------------------------------------------------------------------------- #
# KOReader's reading progress
#
# Every book you have opened gets a "<Book>.sdr" folder beside it holding
# metadata.<ext>.lua - a plain Lua table with how far through you are, how many
# pages there are, and a summary block saying whether you finished it. That is
# the whole source of reading status; there is no database to consult.
# --------------------------------------------------------------------------- #

_LUA_TOKEN = re.compile(r"""
    (?P<space>\s+|--\[\[.*?\]\]|--[^\n]*)   # whitespace and comments
  | (?P<string>"(?:\\.|[^"\\])*")
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)
  | (?P<word>[A-Za-z_]\w*)
  | (?P<punct>[{}\[\]=,;])
""", re.X | re.S)

_LUA_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "'": "'"}


def parse_lua(text: str) -> Any:
    """
    Read the subset of Lua that KOReader writes: nested tables of scalars.

    Not a Lua interpreter and not trying to be - these files are pure data. An
    unfamiliar construct makes it give up and return None rather than guess,
    because a wrong reading position is worse than an absent one.
    """
    tokens: list[tuple[str, str]] = []
    at = 0
    while at < len(text):
        m = _LUA_TOKEN.match(text, at)
        if not m:
            return None                       # something we do not understand
        at = m.end()
        kind = m.lastgroup
        if kind != "space":
            tokens.append((kind, m.group()))

    pos = 0

    def unquote(raw: str) -> str:
        out, i = [], 1
        while i < len(raw) - 1:
            ch = raw[i]
            if ch == "\\" and i + 1 < len(raw) - 1:
                nxt = raw[i + 1]
                if nxt.isdigit():             # Lua's decimal escapes, e.g. \195
                    digits = ""
                    while len(digits) < 3 and raw[i + 1 + len(digits)].isdigit():
                        digits += raw[i + 1 + len(digits)]
                    out.append(chr(int(digits)))
                    i += 1 + len(digits)
                    continue
                out.append(_LUA_ESCAPES.get(nxt, nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        text = "".join(out)
        # KOReader writes UTF-8 bytes as decimal escapes, so accented titles
        # come back as separate characters unless they are put back together
        try:
            return text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text

    def value() -> Any:
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError("ran out")
        kind, raw = tokens[pos]
        if raw == "{":
            return table()
        pos += 1
        if kind == "string":
            return unquote(raw)
        if kind == "number":
            return float(raw) if ("." in raw or "e" in raw.lower()) else int(raw)
        if raw == "true":
            return True
        if raw == "false":
            return False
        if raw == "nil":
            return None
        raise ValueError(f"unexpected {raw!r}")

    def table() -> dict[Any, Any] | list[Any]:
        nonlocal pos
        pos += 1                                            # past "{"
        out: dict[Any, Any] = {}
        seq: list[Any] = []
        while pos < len(tokens) and tokens[pos][1] != "}":
            if tokens[pos][1] == "[":
                pos += 1
                key = value()
                if tokens[pos][1] != "]":
                    raise ValueError("expected ]")
                pos += 1
                if tokens[pos][1] != "=":
                    raise ValueError("expected =")
                pos += 1
                out[key] = value()
            elif (tokens[pos][0] == "word" and pos + 1 < len(tokens)
                  and tokens[pos + 1][1] == "="):
                key = tokens[pos][1]
                pos += 2
                out[key] = value()
            else:
                seq.append(value())
            if pos < len(tokens) and tokens[pos][1] in (",", ";"):
                pos += 1
        if pos >= len(tokens):
            raise ValueError("unterminated table")
        pos += 1                                            # past "}"
        return out if out or not seq else seq

    try:
        if tokens and tokens[0][1] == "return":
            pos = 1
        return value()
    except (ValueError, IndexError):
        return None


def _today() -> str:
    """The date KOReader stamps a status change with."""
    import datetime
    return datetime.date.today().isoformat()


def _lua_num(value: float) -> str:
    """Write a number back the way KOReader writes them."""
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _block(text: str, key: str) -> tuple[int, int] | None:
    """Find the `["key"] = { ... }` table in `text`, returning the brace span."""
    m = re.search(r'\["' + re.escape(key) + r'"\]\s*=\s*\{', text)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return m.end(), i
        i += 1
    return None


def edit_lua(text: str, percent: float, status: str, when: str) -> str:
    """
    Change only the reading position and status, leaving the file otherwise
    byte-for-byte identical.

    KOReader keeps your bookmarks, highlights, dictionary lookups and per-book
    settings in this same file. Parsing it and writing it back out would mean
    every one of those surviving a round trip through code that was written to
    read four fields - so nothing is rewritten, only the two values are
    replaced in place, and anything unrecognised is left exactly where it was.
    """
    # -- percent_finished --------------------------------------------------- #
    hit = re.search(r'(\["percent_finished"\]\s*=\s*)([-\d.eE+]+)', text)
    if hit:
        text = text[:hit.start(2)] + _lua_num(percent) + text[hit.end(2):]
    else:
        text = _insert_top(text, f'["percent_finished"] = {_lua_num(percent)},')

    # -- summary.status and summary.modified -------------------------------- #
    span = _block(text, "summary")
    if span is None:
        return _insert_top(
            text,
            '["summary"] = {\n        ["modified"] = "%s",\n'
            '        ["status"] = "%s",\n    },' % (when, status))

    start, end = span
    inner = text[start:end]
    for field, value in (("status", status), ("modified", when)):
        m = re.search(r'(\["' + field + r'"\]\s*=\s*")([^"]*)(")', inner)
        if m:
            inner = inner[:m.start(2)] + value + inner[m.end(2):]
        else:
            inner = f'\n        ["{field}"] = "{value}",' + inner
    return text[:start] + inner + text[end:]


def _insert_top(text: str, line: str) -> str:
    """Add an entry at the start of the outermost table."""
    m = re.search(r"\{", text)
    if not m:
        return "return {\n    " + line + "\n}"
    return text[:m.end()] + "\n    " + line + text[m.end():]


def new_lua(percent: float, status: str, when: str) -> str:
    """A sidecar for a book KOReader has never opened."""
    return (
        "-- we can read Lua syntax here!\nreturn {\n"
        f'    ["percent_finished"] = {_lua_num(percent)},\n'
        '    ["summary"] = {\n'
        f'        ["modified"] = "{when}",\n'
        f'        ["status"] = "{status}",\n'
        "    },\n}\n"
    )


def status_from(meta: dict[str, Any] | None) -> dict[str, Any]:
    """
    Turn one book's metadata into {status, percent, pages, page}.

    KOReader's own summary is believed first: it is what you told it, and a book
    can be finished at 97% or set aside at 4%. Only when there is no summary
    does the percentage decide.
    """
    blank = {"status": "unread", "percent": 0.0, "pages": 0, "page": 0,
             "modified": ""}
    if not isinstance(meta, dict):
        return blank

    percent = meta.get("percent_finished")
    percent = float(percent) if isinstance(percent, (int, float)) else 0.0
    percent = max(0.0, min(1.0, percent))
    pages = meta.get("doc_pages") if isinstance(meta.get("doc_pages"), int) else 0
    page = meta.get("last_page") if isinstance(meta.get("last_page"), int) else 0

    summary = meta.get("summary")
    said = (summary or {}).get("status") if isinstance(summary, dict) else None
    said = (said or "").strip().lower()
    # when the status was last set - the nearest thing KOReader keeps to a
    # "finished on" date. It has no notion of when you started.
    when = (summary or {}).get("modified") if isinstance(summary, dict) else ""
    when = when.strip()[:10] if isinstance(when, str) else ""

    if said == "complete":
        status = "finished"
    elif said == "abandoned":
        status = "abandoned"
    elif percent >= 0.995:
        status = "finished"          # read to the end without marking it
    elif percent > 0:
        status = "reading"
    else:
        status = "unread"
    return {"status": status, "percent": percent, "pages": pages, "page": page,
            "modified": when}


def is_book(name: str) -> bool:
    if name.startswith("."):
        return False
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext in BOOK_EXTS


def _skip_dir(name: str) -> bool:
    return name.startswith(".") or name.lower() in SKIP_DIRS or name.endswith(".sdr")


def fingerprint(key: Any) -> str:
    """A stable, readable id for the device's host key."""
    import base64
    import hashlib
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


IDENTITY_CHANGED = (
    "This device's SSH identity has changed since last time. That is "
    "normal after a factory reset or reinstalling KOReader - but it also "
    "looks the same as another machine answering on that address. Clear "
    "the saved reader settings and connect again if you are expecting it."
)


class PinnedHostKey:
    """
    paramiko host-key policy that checks the pinned fingerprint *before* login.

    paramiko consults the policy once the key exchange is done and before any
    authentication, so refusing here means a machine impersonating the reader
    never receives the password. Checking after connect() - as this used to -
    noticed the impostor only once it already had it.

    With nothing pinned yet the first key is trusted (as before) and recorded
    in `seen`, for the caller to pin.
    """

    def __init__(self, known: str = ""):
        self.known = known or ""
        self.seen = ""

    def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
        self.seen = fingerprint(key)
        if self.known and not _same_fingerprint(self.known, self.seen):
            raise KOReaderError(IDENTITY_CHANGED)


def _same_fingerprint(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode(), b.encode())


class KOReader:
    """
    One KOReader device. Paths are relative to the books folder: '/Author/Book.epub'.

    Nothing here deletes unless you call delete(); the sync is additive by design.
    """

    def __init__(self, host: str, port: int = DEFAULT_PORT, user: str = DEFAULT_USER,
                 password: str = "", key_path: str = "", root: str = DEFAULT_ROOT,
                 known_fingerprint: str = "", client: Any = None):
        self.host = (host or "").strip()
        self.port = int(port or DEFAULT_PORT)
        self.user = (user or DEFAULT_USER).strip()
        self.password = password or ""
        self.key_path = (key_path or "").strip()
        self.root = "/" + (root or DEFAULT_ROOT).strip().strip("/")
        self.known_fingerprint = known_fingerprint or ""
        self.seen_fingerprint = ""
        self._client = client            # injectable, for tests
        self._sftp = None

    # -- plumbing ---------------------------------------------------------- #

    def _connect(self) -> Any:
        if self._client is not None:
            return self._client
        if paramiko is None:                                  # pragma: no cover
            raise KOReaderError("The SSH library is missing from this build.")
        if not self.host:
            raise KOReaderError("No reader address set. Add its IP in Settings.")

        client = paramiko.SSHClient()
        policy = PinnedHostKey(self.known_fingerprint)
        client.set_missing_host_key_policy(policy)
        kwargs: dict[str, Any] = {
            "hostname": self.host, "port": self.port, "username": self.user,
            "timeout": TIMEOUT, "banner_timeout": TIMEOUT, "auth_timeout": TIMEOUT,
            "allow_agent": False, "look_for_keys": False,
        }
        if self.key_path:
            if not Path(self.key_path).is_file():
                raise KOReaderError(f"No key file at {self.key_path}.")
            kwargs["key_filename"] = self.key_path
            if self.password:
                kwargs["passphrase"] = self.password
        else:
            # KOReader's "login without password" accepts any password, so an
            # empty one still has to be offered rather than skipped
            kwargs["password"] = self.password
            kwargs["look_for_keys"] = False
        try:
            client.connect(**kwargs)
        except KOReaderError:
            client.close()
            raise
        except Exception as exc:
            client.close()
            raise KOReaderError(self._why(exc)) from exc

        self.seen_fingerprint = policy.seen
        self._check_fingerprint(client)        # belt and braces; see PinnedHostKey
        self._client = client
        return client

    def _check_fingerprint(self, client: Any) -> None:
        """
        Pin the device's host key.

        A reader on your own WiFi is not a hostile network, so the first
        connection is trusted - but a key that changes afterwards means either a
        factory reset or something pretending to be the device, and quietly
        going along with it would defeat the point of noticing at all.
        """
        try:
            key = client.get_transport().get_remote_server_key()
        except Exception:                                     # pragma: no cover
            return
        self.seen_fingerprint = fingerprint(key)
        if self.known_fingerprint and not _same_fingerprint(self.known_fingerprint,
                                                             self.seen_fingerprint):
            client.close()
            raise KOReaderError(IDENTITY_CHANGED)

    def _why(self, exc: Exception) -> str:
        """Turn a paramiko/socket failure into something worth reading."""
        name = type(exc).__name__
        text = str(exc)
        if "AuthenticationException" in name or "Authentication failed" in text:
            return ("The reader refused that login. In KOReader, Network -> SSH server "
                    "shows which it wants: a password, a key in "
                    "settings/SSH/authorized_keys, or 'Login without password'.")
        if "BadHostKey" in name:
            return "The device's SSH identity did not match the one saved."
        if isinstance(exc, socket.timeout) or "timed out" in text.lower():
            return (f"No answer from {self.host}:{self.port}. The reader sleeps and "
                    f"drops WiFi - wake it, open KOReader, and try again.")
        if isinstance(exc, (ConnectionRefusedError,)) or "refused" in text.lower():
            return (f"{self.host} refused the connection on port {self.port}. Turn the "
                    f"SSH server on in KOReader under Network, and check the port it "
                    f"shows.")
        if "getaddrinfo" in text or "not known" in text or "No such host" in text:
            return f"Could not find “{self.host}” on the network. Check the address."
        if "unreachable" in text.lower() or isinstance(exc, OSError):
            return (f"Could not reach {self.host}. It is usually a different WiFi "
                    f"network, or the reader being asleep.")
        return f"Could not connect to the reader: {text[:160]}"

    def sftp(self) -> Any:
        if self._sftp is None:
            try:
                self._sftp = self._connect().open_sftp()
            except KOReaderError:
                raise
            except Exception as exc:
                raise KOReaderError(
                    "The reader answered but would not open a file transfer channel. "
                    "KOReader normally ships the SFTP server; if this keeps happening, "
                    f"say so and it can fall back to a plain shell copy. ({exc})"
                ) from exc
        return self._sftp

    def close(self) -> None:
        for obj in (self._sftp, self._client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._sftp = self._client = None

    # -- reading ----------------------------------------------------------- #

    def account_name(self) -> str:
        """Cheap call that proves the connection works, and names the device."""
        sftp = self.sftp()
        try:
            sftp.stat(self.root)
        except IOError:
            raise KOReaderError(
                f"Connected, but there is no folder “{self.root}” on the device. "
                f"Create it, or point Settings at the folder your books are in."
            ) from None
        return f"{self.user}@{self.host} · {self.root}"

    def list_all(self, path: str = "") -> list[dict[str, Any]]:
        """
        Every book and folder under the books folder, walked recursively.

        Returns the same shape read_library() produces for Dropbox - path, name,
        parent, size - so the page can browse either with one explorer and the
        two can be compared without translating between them.
        """
        sftp = self.sftp()
        out: list[dict[str, Any]] = []

        def walk(rel: str) -> None:
            here = self.root + rel
            try:
                entries = sftp.listdir_attr(here)
            except IOError:
                return                       # vanished mid-walk, or not readable
            for entry in entries:
                name = entry.filename
                child = f"{rel}/{name}"
                if stat.S_ISDIR(entry.st_mode):
                    if _skip_dir(name):
                        continue
                    out.append({"path": child, "name": name, "parent": rel,
                                "kind": "folder"})
                    walk(child)
                elif is_book(name):
                    out.append({"path": child, "name": name, "parent": rel,
                                "size": entry.st_size or 0, "kind": "file"})

        walk(path.rstrip("/"))
        return out

    def progress(self, books: list[dict[str, Any]],
                 on_progress: Callable[[int, int], None] | None = None
                 ) -> dict[str, dict[str, Any]]:
        """
        Reading status for each book, keyed by its path.

        Only books with a "<Book>.sdr" folder are read: that folder appears the
        first time you open a book, so its absence already means "never
        started" and costs no round trip to establish. On a shelf where most
        books have been opened this is still one small read each, which is why
        the caller caches the result rather than asking every time.
        """
        sftp = self.sftp()
        out: dict[str, dict[str, Any]] = {}
        for n, book in enumerate(books):
            path = book["path"]
            side = self.root + path.rsplit(".", 1)[0] + ".sdr"
            try:
                names = sftp.listdir(side)
            except IOError:
                out[path] = status_from(None)          # never opened
                continue
            lua = next((f for f in names if f.endswith(".lua")), "")
            meta = None
            if lua:
                try:
                    with sftp.open(f"{side}/{lua}", "rb") as fh:
                        meta = parse_lua(fh.read().decode("utf-8", "replace"))
                except (IOError, OSError, UnicodeError):
                    meta = None
            out[path] = status_from(meta)
            if on_progress:
                on_progress(n + 1, len(books))
        return out

    def set_status(self, path: str, status: str, percent: float,
                   when: str = "") -> dict[str, Any]:
        """
        Change how far through a book KOReader thinks you are.

        The sidecar is edited in place and read back before it is committed: if
        the result will not parse, or does not say what was asked for, the
        original file is left alone. Getting this wrong would not just lose a
        reading position - the same file holds every highlight and bookmark for
        that book.
        """
        if status == "unread":
            raise KOReaderError(
                "Use reset_book() to put a book back to unstarted - clearing the "
                "status is not enough, because the reading position stays behind "
                "and KOReader goes on calling the book started.")
        if status not in ("reading", "finished", "abandoned"):
            raise KOReaderError(f"Unknown reading status “{status}”.")
        percent = max(0.0, min(1.0, float(percent)))
        # our four words, KOReader's three: it has no "unread", so a book put
        # back to the start is simply one you are reading from page one
        ko = {"finished": "complete", "abandoned": "abandoned",
              "reading": "reading", "unread": ""}[status]
        when = when or _today()

        sftp = self.sftp()
        side = self.root + path.rsplit(".", 1)[0] + ".sdr"
        try:
            names = sftp.listdir(side)
        except IOError:
            names = []
            try:
                sftp.mkdir(side)
            except IOError as exc:
                raise KOReaderError(
                    f"Could not create the reading-progress folder for “{path}”: {exc}"
                ) from exc

        lua = next((f for f in names if f.endswith(".lua")), "")
        if lua:
            target = f"{side}/{lua}"
            try:
                with sftp.open(target, "rb") as fh:
                    original = fh.read().decode("utf-8", "replace")
            except IOError as exc:
                raise KOReaderError(f"Could not read the progress file: {exc}") from exc
            updated = edit_lua(original, percent, ko, when)
        else:
            ext = path.rsplit(".", 1)[-1].lower() if "." in path else "epub"
            target = f"{side}/metadata.{ext}.lua"
            original, updated = "", new_lua(percent, ko, when)

        # read it back before committing: a mangled edit must not reach the device
        check = parse_lua(updated)
        if not isinstance(check, dict):
            raise KOReaderError(
                "The edit would have produced a file KOReader could not read, so "
                "nothing was changed. Please report this book's name.")
        got = status_from(check)
        if got["status"] != status or abs(got["percent"] - percent) > 0.01:
            raise KOReaderError(
                f"The edit did not take (it came back as “{got['status']}”), so "
                f"nothing was changed.")

        tmp = target + ".part"
        try:
            with sftp.open(tmp, "wb") as fh:
                fh.write(updated.encode("utf-8"))
            try:
                sftp.remove(target)
            except IOError:
                pass
            sftp.rename(tmp, target)
        except Exception as exc:
            try:
                sftp.remove(tmp)
            except Exception:
                pass
            raise KOReaderError(f"Could not save the progress for “{path}”: {exc}") from exc
        return got

    def reset_book(self, path: str) -> dict[str, Any]:
        """
        Put a book back to never-started, the way KOReader's own Reset does.

        Blanking the status is not enough: the reading position lives on in
        `last_xpointer`, and KOReader keeps calling the book started. Its own
        Reset removes the whole `<Book>.sdr` folder, so that is what happens
        here - which means the bookmarks, highlights and per-book settings in
        that folder go too. There is no half-measure that KOReader honours.
        """
        sftp = self.sftp()
        side = self.root + path.rsplit(".", 1)[0] + ".sdr"
        try:
            sftp.stat(side)
        except IOError:
            return status_from(None)          # nothing recorded; already unstarted
        self._remove_tree(side)
        try:
            sftp.stat(side)
        except IOError:
            return status_from(None)
        raise KOReaderError(f"Could not clear the reading record for “{path}”.")

    def free_space(self) -> int:
        """Bytes free where the books live, or 0 if the device will not say."""
        try:
            st = self.sftp().statvfs(self.root)
            return int(st.f_bavail) * int(st.f_frsize)
        except Exception:
            return 0

    # -- moving files ------------------------------------------------------ #

    def download(self, path: str, out_dir: Path,
                 on_progress: Callable[[int, int], None] | None = None) -> Path:
        """Copy a book off the device, returning where it landed."""
        sftp = self.sftp()
        remote = self.root + "/" + path.lstrip("/")
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / local_name(path)
        stem, suffix, n = dest.stem, dest.suffix, 2
        while dest.exists():                       # never replace a book we have
            dest = out_dir / f"{stem} ({n}){suffix}"
            n += 1

        tmp = dest.parent / (dest.name + ".part")
        try:
            total = sftp.stat(remote).st_size or 0
            done = 0
            with sftp.open(remote, "rb") as src, tmp.open("wb") as fh:
                src.prefetch(total) if hasattr(src, "prefetch") else None
                while True:
                    block = src.read(CHUNK)
                    if not block:
                        break
                    fh.write(block)
                    done += len(block)
                    if on_progress:
                        on_progress(done, total or done)
        except KOReaderError:
            raise
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            raise KOReaderError(f"Could not read “{path}” off the reader: {exc}") from exc
        tmp.replace(dest)
        return dest

    def ensure_folder(self, path: str) -> None:
        """Create a folder and its parents, treating 'already there' as success."""
        sftp = self.sftp()
        here = self.root
        for part in [p for p in path.split("/") if p]:
            here += "/" + part
            try:
                sftp.mkdir(here)
            except IOError:
                pass                        # already exists, or we cannot say why yet

    def upload(self, local: Path, dest: str,
               on_progress: Callable[[int, int], None] | None = None) -> str:
        """
        Copy a book onto the device, returning the path it landed at.

        Written to a ".part" name and renamed at the end: a reader drops WiFi the
        moment it sleeps, and a half-written file that looks like a real book is
        worse than no file at all.
        """
        sftp = self.sftp()
        dest = "/" + dest.lstrip("/")
        parent = dest.rsplit("/", 1)[0]
        if parent:
            self.ensure_folder(parent)

        remote = self.root + dest
        part = remote + ".part"
        size = local.stat().st_size
        sent = 0
        try:
            with local.open("rb") as src, sftp.open(part, "wb") as fh:
                fh.set_pipelined(True) if hasattr(fh, "set_pipelined") else None
                while True:
                    block = src.read(CHUNK)
                    if not block:
                        break
                    fh.write(block)
                    sent += len(block)
                    if on_progress:
                        on_progress(sent, size)
            try:
                sftp.remove(remote)         # a stale target would block the rename
            except IOError:
                pass
            sftp.rename(part, remote)
        except Exception as exc:
            try:
                sftp.remove(part)
            except Exception:
                pass
            raise KOReaderError(f"Could not write “{dest}” to the reader: {exc}") from exc
        return dest

    def delete(self, path: str) -> None:
        """
        Remove a book, and the reading-progress folder KOReader keeps beside it.

        Leaving "<Book>.sdr" behind would fill the device with orphaned progress
        for books that are gone. Only ever called from the explicit ✕ button -
        syncing never deletes anything.
        """
        sftp = self.sftp()
        remote = self.root + "/" + path.lstrip("/")
        try:
            sftp.remove(remote)
        except IOError as exc:
            raise KOReaderError(f"Could not delete “{path}”: {exc}") from exc
        self._remove_tree(remote.rsplit(".", 1)[0] + ".sdr")

    def delete_folder(self, path: str) -> None:
        """
        Remove a folder and everything inside it, sidecars included.

        Only ever reached from the explicit ✕ on a folder, which asks first and
        says how many books are about to go. Syncing never deletes anything.
        """
        remote = self.root + "/" + path.strip("/")
        sftp = self.sftp()
        try:
            sftp.stat(remote)
        except IOError as exc:
            raise KOReaderError(f"No such folder “{path}”") from exc
        self._remove_tree(remote)
        try:
            sftp.stat(remote)
        except IOError:
            return                                   # gone, as asked
        raise KOReaderError(f"Could not remove “{path}” - something is still in it")

    def move(self, path: str, dest: str) -> str:
        """
        Move a book or folder on the device, returning where it ended up.

        KOReader's reading position lives in a "<Book>.sdr" folder beside the
        book, so it has to travel with it - a moved book that loses its place is
        worse than one that never had it. A name already in use gets a numbered
        suffix rather than either file being lost.
        """
        sftp = self.sftp()
        src = self.root + "/" + path.lstrip("/")
        dest = "/" + dest.lstrip("/")
        parent = dest.rsplit("/", 1)[0]
        if parent:
            self.ensure_folder(parent)

        stem, dot, ext = dest.rpartition(".")
        n = 2
        while True:
            try:
                sftp.stat(self.root + dest)
            except IOError:
                break                                  # free; use it
            dest = f"{stem} ({n}){dot}{ext}" if dot else f"{dest} ({n})"
            n += 1

        try:
            sftp.rename(src, self.root + dest)
        except IOError as exc:
            raise KOReaderError(f"Could not move “{path}”: {exc}") from exc

        # take the reading position with it, if there is one
        side_from = src.rsplit(".", 1)[0] + ".sdr"
        side_to = (self.root + dest).rsplit(".", 1)[0] + ".sdr"
        try:
            sftp.stat(side_from)
            sftp.rename(side_from, side_to)
        except IOError:
            pass
        return dest

    def _remove_tree(self, remote: str) -> None:
        """Delete a folder and everything in it, quietly."""
        sftp = self.sftp()
        try:
            entries = sftp.listdir_attr(remote)
        except IOError:
            return                                   # no sidecar; nothing to do
        for entry in entries:
            child = f"{remote}/{entry.filename}"
            if stat.S_ISDIR(entry.st_mode):
                self._remove_tree(child)
            else:
                try:
                    sftp.remove(child)
                except IOError:
                    pass
        try:
            sftp.rmdir(remote)
        except IOError:
            pass

    def prune_empty_parents(self, path: str) -> list[str]:
        """
        Drop the folders a deleted book left empty - its own, and only while they
        hold nothing else. Mirrors what the Dropbox library does.
        """
        sftp = self.sftp()
        gone: list[str] = []
        parts = [p for p in path.split("/") if p][:-1]
        while parts:
            rel = "/" + "/".join(parts)
            try:
                if sftp.listdir(self.root + rel):
                    break                            # still has something in it
                sftp.rmdir(self.root + rel)
                gone.append(rel)
            except IOError:
                break
            parts.pop()
        return gone
