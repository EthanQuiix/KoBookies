#!/usr/bin/env python3
"""
Local interface for KoBookies.

    python webapp.py              native app window
    python webapp.py --browser    the same UI in your web browser

A search box, result cards, and a downloads panel with live progress, served on
http://127.0.0.1:8765 (localhost only). By default that page is shown in a real
app window rather than a browser tab - see desktop_lib.py - but it is the same
server either way. All the actual work is done by the functions in
annas_downloader.py; this is just a front end for them.
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any

try:
    from flask import Flask, jsonify, render_template, request
except ImportError:  # pragma: no cover
    sys.exit("Missing dependencies. Run:  python -m pip install -r requirements.txt")

import annas_downloader as core
import calibre_lib
import desktop_lib
import dropbox_lib
import goodreads_lib
import kobo_lib
import koreader_lib
import local_guard
import secret_store
import share_lib
import update_check
from version import __version__
import slow_lib


def template_dir() -> str:
    """Templates ship inside the .exe, where PyInstaller unpacks them to _MEIPASS."""
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        return str(Path(bundled) / "templates")
    return str(Path(__file__).resolve().parent / "templates")


app = Flask(__name__, template_folder=template_dir())

# Who may talk to the server: see local_guard. The token is new every launch and
# only ever reaches the app's own page, inside the HTML it serves; the hosts are
# narrowed to the real port once main() has picked one.
_guard: dict[str, Any] = {
    "token": secrets.token_urlsafe(32),
    "hosts": local_guard.allowed_hosts("127.0.0.1", 8765),
}


# One line per request (every cover looked at, every poll) is a record of what
# was browsed and nothing anyone needs: only real errors get through.
logging.getLogger("werkzeug").setLevel(logging.ERROR)


@app.before_request
def refuse_foreign_requests():
    why = local_guard.check_request(request.method, request.headers,
                                    _guard["hosts"], _guard["token"])
    if why:
        return jsonify({"error": f"refused: {why}"}), 403
    if core.SOURCE_CLOSED and request.path in SOURCE_ROUTES:
        return jsonify({"error": core.CLOSED_NOTICE, "source_closed": True}), 410
    return None


# What needed Anna's Archive. Refused outright while it is closed (see
# core.SOURCE_CLOSED), before any of it gets near a session or a browser.
SOURCE_ROUTES = frozenset({"/api/search", "/api/download", "/api/queue/start",
                           "/api/batch", "/api/jobs/retry", "/api/quota"})


@app.after_request
def harden_response(reply):
    # last line of defence: no secret ever goes back to the page, whatever
    # route or error message it slipped into
    if reply.mimetype == "application/json" and not reply.direct_passthrough:
        text = reply.get_data(as_text=True)
        clean = secret_store.redact_known(text)
        if clean != text:
            reply.set_data(clean)
    reply.headers.setdefault("X-Content-Type-Options", "nosniff")
    reply.headers.setdefault("X-Frame-Options", "DENY")
    reply.headers.setdefault("Referrer-Policy", "no-referrer")
    reply.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    return reply

TIMEOUT = 60

# A type or language filter: nothing, one value, or several. The page sends
# these as arrays now that each filter takes more than one choice.
Filter = str | Iterable[str] | None

_state: dict[str, Any] = {
    "domain": "",
    "key": "",
    "out_dir": "downloads",
    "session": None,
    "logged_in": False,
    "login_error": "",
    "quota": None,
    "ai": None,          # {"enabled": bool, "api_key": str, "model": str}
    "show_tutorial": False,
    "dropbox": None,        # {"app_key": ..., "refresh_token": ...}
    "dest": "computer",     # computer | library | both
    "dev": False,           # write stand-in files instead of really downloading
    "koreader": None,         # {host, port, user, password, key_path, root, fingerprint}
    "fast_enabled": True,   # spend fast credits when there are any
    "goodreads": None,      # {abandoned_shelf}
    "calibre": None,        # {enabled, calibredb, library, auto_add, tag}
    "diag_log": False,      # keep app.log - off unless asked for, to report a bug
    "kobo": None,           # {auto, folder, kepub, kepubify} - Kobo over USB
    "update_check": False,  # ask GitHub for a newer version at launch - opt-in
    "update": None,         # the last answer, see update_check.check
}
_dbx: dropbox_lib.Dropbox | None = None
_kor: koreader_lib.KOReader | None = None
_verifier = ""
_library: dict[str, Any] = {"books": [], "folders": [], "keys": {},
                            "read_at": 0.0, "error": ""}
_koreader_index: dict[str, Any] = {"books": [], "folders": [], "keys": {},
                                 "read_at": 0.0, "error": ""}
_sync: dict[str, Any] = {"running": False, "note": "", "items": [], "at": 0}
_gr_sync: dict[str, Any] = {"running": False, "note": "", "items": [], "at": 0}
_results: dict[str, core.Result] = {}
_cover_walled: set[str] = set()      # hosts that gave us the wall, not an image
_jobs: dict[str, dict[str, Any]] = {}
_queue: list[str] = []
_queue_running = False
_queue_note = ""                     # why the queue stopped, if it did
_job_ids = itertools.count(1)
_lock = threading.Lock()
# a slow download drives a real browser window, so only one runs at a time:
# two windows fighting over the screen is unusable
_slow_turn = threading.Semaphore(1)
QUEUE_PATH = core.APP_DIR / "queue.json"
QUEUE_LIMIT = 15       # books the queue will hold at once
COVER_MAX_BYTES = 4 * 1024 * 1024   # a cover is tens of KB; this is generous
# Cover hosts that answer a plain request with a "checking your browser" page
# rather than the picture. The image is really there; the door is simply shut to
# anything that cannot run their JavaScript, and it is shut with a 404, so every
# card fell back to its placeholder. The identical path off the mirror comes
# back as an ordinary JPEG, so that is where a refused cover is asked for next.
COVER_MIRRORS = {"covers.z-lib.sk": ["covers.z-library.sk"]}
# the browser profile slow downloads reuse, so the clearance cookie the site
# hands out survives between books and you are asked far less often
SLOW_PROFILE = core.APP_DIR / "browser-profile"
# Goodreads gets a profile of its own: signing in there has nothing to do with
# the archive, and one going wrong should not cost the other its cookies
GOODREADS_PROFILE = core.APP_DIR / "goodreads-profile"
# which Goodreads book each of ours is, and what was last written for it
GOODREADS_MAP = core.APP_DIR / "goodreads.json"
LOG_PATH = core.APP_DIR / "app.log"
# where print() and logging go in a windowed build: nowhere, unless the
# diagnostic log has been switched on (see set_log_sink)
_log: dict[str, Any] = {"on": False, "sink": None}


def abs_out_dir(value: str) -> str:
    """A relative download folder means "next to the app", not "next to wherever
    this was launched from" - there is no useful working directory on a double-click."""
    path = Path(value)
    return str(path if path.is_absolute() else core.APP_DIR / path)


def save_queue() -> None:
    """Keep the queue on disk. The fast-download allowance refills over hours,
    so a list built today is often finished tomorrow - losing it on exit would
    make the queue nearly pointless."""
    try:
        with _lock:
            items = [asdict(_results[m]) for m in _queue if m in _results]
        QUEUE_PATH.write_text(json.dumps(items, indent=1), encoding="utf-8")
    except (OSError, TypeError):
        pass                          # a queue we cannot save is not fatal


def load_queue() -> None:
    if not QUEUE_PATH.is_file():
        return
    try:
        items = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for item in items:
        try:
            result = core.Result(**item)
        except TypeError:
            continue                  # saved by an older build; skip it
        _results[result.md5] = result
        if result.md5 not in _queue:
            _queue.append(result.md5)


def persist_config() -> None:
    """Settings are always written to config.json - there is no reason to make
    someone re-type their key every time they open the app."""
    cfg = core.load_config()
    cfg.update({"domain": _state["domain"], "key": _state["key"],
                "out_dir": _state["out_dir"]})
    if _state["ai"] is not None:
        cfg["ai"] = _state["ai"]
    if _state["dropbox"] is not None:
        cfg["dropbox"] = _state["dropbox"]
    cfg["dest"] = _state["dest"]
    cfg["dev"] = _state["dev"]
    cfg["fast_enabled"] = _state["fast_enabled"]
    if _state["koreader"] is not None:
        cfg["koreader"] = _state["koreader"]
    cfg.pop("kindle", None)          # the same settings under their older name
    if _state["goodreads"] is not None:
        cfg["goodreads"] = _state["goodreads"]
    if _state["calibre"] is not None:
        cfg["calibre"] = _state["calibre"]
    cfg["diag_log"] = bool(_state["diag_log"])
    if _state["kobo"] is not None:
        cfg["kobo"] = _state["kobo"]
    cfg["update_check"] = bool(_state["update_check"])
    core.save_config(cfg)


def ask_directory(initial: str) -> str:
    """Show the OS folder chooser. Called in a child process (see pick_folder)."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return ""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askdirectory(
        initialdir=initial or None, title="Choose the download folder", mustexist=False
    )
    root.destroy()
    return chosen or ""


def ask_files(initial: str) -> str:
    """Show the OS file chooser, one path per line. Child process, as above."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return ""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilenames(
        initialdir=initial or None, title="Choose books to add",
        filetypes=[("Books", "*.epub *.pdf *.mobi *.azw3 *.azw *.djvu *.cbz *.cbr "
                            "*.fb2 *.txt"), ("All files", "*.*")],
    )
    root.destroy()
    return "\n".join(chosen or ())


def _picker(*args: str) -> str:
    """
    Run one of the OS choosers in a child process and return what it printed.

    The fallback for when there is no app window to hang a native dialog off -
    browser mode, or a pywebview that declined. Tk has to own the thread it runs
    on and Flask handles requests on worker threads, so the dialog goes in a
    child process, which is also the only way this works from a frozen .exe,
    where re-running sys.executable is how you get a fresh interpreter.
    """
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd.append(os.path.abspath(__file__))
    cmd += list(args)

    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: no console flash
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=600, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def pick_folder(initial: str) -> str:
    if desktop_lib.window() is not None:
        try:
            return desktop_lib.pick_folder(initial)
        except Exception:
            pass                       # fall through to the child-process chooser
    return _picker("--pick-folder", "--initial", initial or "")


def pick_files(initial: str) -> list[str]:
    if desktop_lib.window() is not None:
        try:
            return desktop_lib.pick_files(initial)
        except Exception:
            pass
    out = _picker("--pick-files", "--initial", initial or "")
    return [line for line in out.splitlines() if line.strip()]


def bootstrap_state(args: argparse.Namespace) -> None:
    cfg = core.load_config()
    domain = args.domain or os.environ.get("AA_DOMAIN") or cfg.get("domain") or core.DEFAULT_DOMAIN
    _state["domain"] = core.re.sub(r"^https?://", "", domain).rstrip("/")
    _state["key"] = args.key or os.environ.get("AA_KEY") or cfg.get("key") or ""
    _state["out_dir"] = abs_out_dir(
        args.out or cfg.get("out_dir") or str(core.default_download_dir()))
    _state["ai"] = cfg.get("ai")
    _state["dropbox"] = cfg.get("dropbox")
    _state["dest"] = cfg.get("dest") or "computer"
    _state["dev"] = bool(cfg.get("dev"))
    _state["fast_enabled"] = cfg.get("fast_enabled", True) is not False
    # "kindle" is what this section was called before the feature was named after
    # the software rather than one of the devices it runs on. Anyone upgrading
    # still has that key, and losing it would silently forget their reader.
    _state["koreader"] = cfg.get("koreader") or cfg.get("kindle")
    _state["goodreads"] = cfg.get("goodreads")
    _state["calibre"] = cfg.get("calibre")
    _state["diag_log"] = bool(cfg.get("diag_log"))
    _state["kobo"] = cfg.get("kobo")
    _state["update_check"] = bool(cfg.get("update_check"))
    # no config file yet means nobody has ever set this up - walk them through it.
    # The walkthrough is about the account and the first search, neither of
    # which exists while the archive is closed.
    _state["show_tutorial"] = (not core.CONFIG_PATH.is_file()
                               and not cfg.get("tutorial_seen")
                               and not core.SOURCE_CLOSED)
    load_queue()


def blocked(exc: Exception) -> bool:
    """Is this the anti-bot wall rather than a real failure?"""
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", 0) in (403, 503)


def search_url(query: str, ext: Filter = None, lang: Filter = None,
               content: str | None = None, sort: str | None = None) -> str:
    """The same address core.search asks for, so the browser can fetch it too."""
    from urllib.parse import urlencode
    # ext and lang go in as repeated parameters rather than comma-joined: that
    # is how the site's own filter checkboxes ask for "EPUB or PDF"
    return (f"https://{_state['domain']}/search?"
            + urlencode(core.search_params(query, ext=ext, lang=lang,
                                           content=content, sort=sort)))


def search_html(session, query: str, ext: Filter = None, lang: Filter = None,
                content: str | None = None, sort: str | None = None) -> str:
    """
    Search results as HTML, however they can be got.

    Normally a plain request, which is fast. When the site's wall turns that
    away - DDoS-Guard answers an ordinary client 403 no matter how polite it is -
    the same page is fetched through the browser instead, which it does allow.
    Borrowing the browser's cookie was tried and is not dependable: the clearance
    is tied to more than the cookie, so it works once and then stops.
    """
    try:
        return core.search(session, _state["domain"], query, ext=ext, lang=lang,
                           content=content, sort=sort, timeout=TIMEOUT)
    except core.requests.RequestException as exc:
        if not blocked(exc) or slow_lib.available():
            raise
        # One browser at a time. A browser profile can only be opened once, so
        # the batch's parallel searches all trying at once locked each other out
        # and most of them came back empty - which looked exactly like "no match
        # for that title" rather than the collision it was.
        with _slow_turn:
            return slow_lib.page_html(search_url(query, ext, lang, content, sort),
                                      SLOW_PROFILE)


def friendly_error(exc: Exception) -> str:
    """Turn a urllib3 wall of text into one line that says what to actually do."""
    if isinstance(exc, core.SourceClosed):
        return core.CLOSED_NOTICE
    text = str(exc)
    domain = _state["domain"]
    if "NameResolutionError" in text or "getaddrinfo failed" in text:
        return (f"could not resolve “{domain}” - the domain name does not exist "
                f"or is blocked by your DNS. Check the domain in Settings.")
    if "SSLError" in type(exc).__name__ or "SSLError" in text or "CERTIFICATE" in text:
        return (f"TLS error for “{domain}” - the certificate does not match. "
                f"Do not enter your key on a site that fails this check.")
    if "ConnectTimeout" in type(exc).__name__ or "timed out" in text:
        return f"timed out connecting to “{domain}”."
    if "ConnectionError" in type(exc).__name__:
        return f"could not connect to “{domain}”."
    return text.split("(Caused by")[0].strip()[:200] or "request failed"


def ensure_session(force_login: bool = False) -> core.requests.Session:
    """One requests.Session for the process, logged in lazily."""
    with _lock:
        if _state["session"] is None:
            _state["session"] = core.make_session()
            force_login = True
        session = _state["session"]

    if force_login and _state["key"] and not core.SOURCE_CLOSED:
        try:
            _state["logged_in"] = core.login(
                session, _state["domain"], _state["key"], TIMEOUT
            )
            _state["login_error"] = "" if _state["logged_in"] else "key rejected"
            if _state["logged_in"]:
                refresh_quota(session)
        except core.requests.RequestException as exc:
            _state["logged_in"] = False
            _state["login_error"] = friendly_error(exc)
    return session


def refresh_quota(session: core.requests.Session | None = None) -> None:
    """Read the live quota off the account page. Best effort - a failure just
    leaves the previous figure rather than blanking the header."""
    try:
        quota = core.account_quota(
            session or _state["session"], _state["domain"], TIMEOUT)
    except (core.requests.RequestException, AttributeError):
        return
    if quota is not None:
        _state["quota"] = quota


def dbx() -> dropbox_lib.Dropbox | None:
    """The Dropbox client, or None when it has not been connected."""
    global _dbx
    conf = _state["dropbox"] or {}
    if not (conf.get("app_key") and conf.get("refresh_token")):
        return None
    if _dbx is None or _dbx.refresh_token != conf["refresh_token"]:
        _dbx = dropbox_lib.Dropbox(conf["app_key"], conf["refresh_token"])
    return _dbx


def fast_left() -> int | None:
    """Fast downloads remaining, or None when we have not been told."""
    left = (_state["quota"] or {}).get("left")
    return left if isinstance(left, int) else None


def download_mode() -> tuple[str, str]:
    """
    Which way the next download goes, and why - ("fast"|"slow", reason).

    The rules, in order:
      * no account, or no key            -> slow; there is nothing to spend
      * fast downloads switched off      -> slow, because you asked
      * no fast downloads left           -> slow, so the queue keeps moving
      * otherwise                        -> fast
    """
    if not _state["key"] or not _state["logged_in"]:
        return "slow", "not signed in"
    if not _state["fast_enabled"]:
        return "slow", "fast downloads are switched off"
    left = fast_left()
    if left is not None and left <= 0:
        return "slow", "no fast downloads left"
    return "fast", ""


def koreader() -> koreader_lib.KOReader | None:
    """The KOReader client, or None when no device has been set up."""
    global _kor
    conf = _state["koreader"] or {}
    if not conf.get("host"):
        return None
    same = _kor is not None and (
        _kor.host, _kor.port, _kor.user, _kor.password, _kor.key_path, _kor.root
    ) == (conf.get("host"), int(conf.get("port") or koreader_lib.DEFAULT_PORT),
          conf.get("user") or koreader_lib.DEFAULT_USER, conf.get("password") or "",
          conf.get("key_path") or "", "/" + (conf.get("root") or
          koreader_lib.DEFAULT_ROOT).strip("/"))
    if not same:
        if _kor is not None:
            _kor.close()
        _kor = koreader_lib.KOReader(
            host=conf.get("host", ""), port=conf.get("port") or koreader_lib.DEFAULT_PORT,
            user=conf.get("user") or koreader_lib.DEFAULT_USER,
            password=conf.get("password") or "", key_path=conf.get("key_path") or "",
            root=conf.get("root") or koreader_lib.DEFAULT_ROOT,
            known_fingerprint=conf.get("fingerprint") or "")
    return _kor


def remember_fingerprint(client: koreader_lib.KOReader) -> None:
    """Pin the device's SSH identity the first time we see it."""
    conf = dict(_state["koreader"] or {})
    if client.seen_fingerprint and not conf.get("fingerprint"):
        conf["fingerprint"] = client.seen_fingerprint
        _state["koreader"] = conf
        persist_config()


def read_koreader(force: bool = False) -> dict[str, Any]:
    """The device's book list, cached the same way the library index is."""
    client = koreader()
    if client is None:
        _koreader_index.update(books=[], folders=[], keys={}, error="")
        return _koreader_index
    if _koreader_index["books"] and not force and \
            time.time() - _koreader_index["read_at"] < 300:
        return _koreader_index
    try:
        entries = client.list_all()
        remember_fingerprint(client)
    except koreader_lib.KOReaderError as exc:
        _koreader_index["error"] = str(exc)
        return _koreader_index

    books = [e for e in entries if e.get("kind") == "file"]
    folders = [{"path": e["path"], "name": e["name"], "parent": e["parent"]}
               for e in entries if e.get("kind") == "folder"]

    # how far through each book you are, read from KOReader's own sidecars. A
    # device that will not answer for one book should not cost you the listing,
    # so this is best effort: no progress just means no badges.
    try:
        states = client.progress(books)
    except koreader_lib.KOReaderError:
        states = {}
    for book in books:
        book.update(states.get(book["path"], {"status": "unread", "percent": 0.0,
                                              "pages": 0, "page": 0}))

    books.sort(key=lambda b: (b["parent"].lower(), b["name"].lower()))
    folders.sort(key=lambda f: f["path"].lower())
    _koreader_index.update(books=books, folders=folders, error="", read_at=time.time(),
                         keys={library_key(b["name"]): b["path"] for b in books})
    return _koreader_index


def library_key(name: str) -> str:
    """Same loose matching the local duplicate check uses."""
    return core._match_key(Path(name).stem)


def read_library(force: bool = False) -> dict[str, Any]:
    """
    The library index, cached.

    Listing every file on each search would be slow and rude to the API, so it
    is read once and refreshed after anything changes it.
    """
    client = dbx()
    if client is None:
        _library.update(books=[], folders=[], keys={}, error="")
        return _library
    if _library["books"] and not force and time.time() - _library["read_at"] < 300:
        return _library

    try:
        entries = client.list_all()
    except dropbox_lib.DropboxError as exc:
        _library["error"] = str(exc)
        return _library

    books, folders = [], []
    for e in entries:
        path = e.get("path_display") or e.get("path_lower") or ""
        parts = [p for p in path.split("/") if p]
        if e.get(".tag") == "folder":
            # kept even when empty, so browsing shows the same tree Dropbox does
            folders.append({"path": path, "name": parts[-1] if parts else path,
                            "parent": "/" + "/".join(parts[:-1]) if len(parts) > 1 else ""})
            continue
        if e.get(".tag") != "file":
            continue
        books.append({
            "path": path,
            "name": parts[-1] if parts else path,
            "parent": "/" + "/".join(parts[:-1]) if len(parts) > 1 else "",
            "author": parts[0] if len(parts) > 1 else "",
            "series": parts[1] if len(parts) > 2 else "",
            "size": e.get("size") or 0,
        })
    books.sort(key=lambda b: (b["author"].lower(), b["series"].lower(), b["name"].lower()))
    folders.sort(key=lambda f: f["path"].lower())
    _library.update(books=books, folders=folders, error="", read_at=time.time(),
                    keys={library_key(b["name"]): b["path"] for b in books})
    return _library


def remember_in_library(path: str, size: int) -> None:
    """
    Fold a freshly uploaded book into the cached index straight away.

    The index is only re-read every few minutes, so without this a book you just
    sent up would not appear in the Library tab, would not be badged on the
    results, and - worse during a queue run - would not be recognised as already
    there. Adding it locally costs nothing and matches what Dropbox now holds.
    """
    if not path:
        return
    parts = [p for p in path.split("/") if p]
    parent = "/" + "/".join(parts[:-1]) if len(parts) > 1 else ""
    with _lock:
        if any(b["path"] == path for b in _library["books"]):
            return
        here = ""
        for folder in parts[:-1]:                    # /Author, then /Author/Series
            here += "/" + folder
            if not any(f["path"] == here for f in _library["folders"]):
                _library["folders"].append({
                    "path": here, "name": folder,
                    "parent": here.rsplit("/", 1)[0] if here.count("/") > 1 else ""})
        _library["books"].append({
            "path": path, "name": parts[-1], "parent": parent,
            "author": parts[0] if len(parts) > 1 else "",
            "series": parts[1] if len(parts) > 2 else "",
            "size": size,
        })
        # .get, not [] - there are two differently shaped indexes in this process
        # now, and a sort is no place to discover that one of them is missing a key
        _library["books"].sort(
            key=lambda b: (b.get("author", "").lower(), b.get("series", "").lower(),
                           b.get("name", "").lower()))
        _library["folders"].sort(key=lambda f: f["path"].lower())
        _library["keys"][library_key(parts[-1])] = path


def in_library(r: core.Result) -> str:
    """The library path of a matching book, or ''."""
    lib = _library["keys"]
    if not lib:
        return ""
    _, filename = core.library_path(r)
    meta = r.ai_meta or {}
    title = (meta.get("title") or " ".join(r.title.split())).strip()
    index = (meta.get("series_index") or "").strip()
    candidates = {
        library_key(filename),
        core._match_key(r.nice_name or ""),
        core._match_key(Path(core.target_name(r, {})).stem),
        # books uploaded before the filename carried the author and series are
        # still up there under the short name; without these they would look
        # missing and be uploaded a second time
        core._match_key(title),
        core._match_key(f"{index} - {title}") if index else "",
    }
    for key in candidates:
        if key and key in lib:
            return lib[key]
    return ""


def with_have(r: core.Result) -> dict[str, Any]:
    """A result plus whether a matching file is already in the download folder."""
    data = asdict(r)
    found = core.existing_file(r, Path(_state["out_dir"]))
    data["have"] = str(found) if found else ""
    data["in_library"] = in_library(r)
    return data


def queue_payload_full() -> dict[str, Any]:
    left = fast_left()
    return {
        "queue": queue_payload(),
        "running": _queue_running,
        "note": _queue_note,
        "short_by": (max(len(_queue) - left, 0) if isinstance(left, int) else 0),
    }


def status_payload() -> dict[str, Any]:
    return {
        "domain": _state["domain"],
        "has_key": bool(_state["key"]),
        "logged_in": _state["logged_in"],
        "login_error": _state["login_error"],
        "out_dir": str(Path(_state["out_dir"]).resolve()),
        "quota": _state["quota"],
        "ai_enabled": bool((_state["ai"] or {}).get("enabled")),
        "ai_has_key": bool((_state["ai"] or {}).get("api_key")),
        "show_tutorial": _state["show_tutorial"],
        "dest": _state["dest"],
        "dev": _state["dev"],
        "fast_enabled": _state["fast_enabled"],
        "slow_ready": not slow_lib.available(),
        "slow_why": slow_lib.available(),
        "mode": download_mode()[0],
        "mode_why": download_mode()[1],
        # the password is deliberately never sent back to the page
        "koreader_set": bool((_state["koreader"] or {}).get("host")),
        "koreader_host": (_state["koreader"] or {}).get("host") or "",
        "koreader_port": (_state["koreader"] or {}).get("port") or koreader_lib.DEFAULT_PORT,
        "koreader_user": (_state["koreader"] or {}).get("user") or koreader_lib.DEFAULT_USER,
        "koreader_key": (_state["koreader"] or {}).get("key_path") or "",
        "koreader_root": (_state["koreader"] or {}).get("root") or koreader_lib.DEFAULT_ROOT,
        "koreader_count": len(_koreader_index["books"]),
        "koreader_error": _koreader_index["error"],
        # secrets saved encrypted by another Windows account or computer (a
        # config.json brought across): unusable here, so they must be re-entered
        "secrets_unreadable": sorted(secret_store.unreadable),
        "diag_log": bool(_state["diag_log"]),
        "log_kept": LOG_PATH.is_file(),
        "log_path": str(LOG_PATH),
        "frozen": bool(getattr(sys, "frozen", False)),
        "version": __version__,
        "source_closed": core.SOURCE_CLOSED,
        "source_notice": core.CLOSED_NOTICE if core.SOURCE_CLOSED else "",
        "update_check": bool(_state["update_check"]),
        "update": _state["update"],
        "dropbox_connected": dbx() is not None,
        "dropbox_account": (_state["dropbox"] or {}).get("account", ""),
        "library_count": len(_library["books"]),
        "library_error": _library["error"],
        # "Set up" and "working" are different things, and the difference decides
        # what to offer: somewhere never configured needs taking to Settings,
        # while something configured that will not answer needs retrying or
        # fixing. Conflating them sends people to a form that is already filled in.
        "library_set": bool((_state["dropbox"] or {}).get("refresh_token")),
        "library_ok": dbx() is not None and not _library["error"],
        "koreader_ok": bool((_state["koreader"] or {}).get("host"))
                     and not _koreader_index["error"],
        **calibre_status(),
        **kobo_status(),
    }


def kobo_conf() -> dict[str, Any]:
    conf = dict(_state["kobo"] or {})
    conf.setdefault("auto", False)
    conf.setdefault("folder", kobo_lib.DEFAULT_FOLDER)
    conf.setdefault("kepub", False)
    conf.setdefault("kepubify", "")
    return conf


def kobo_status() -> dict[str, Any]:
    conf = kobo_conf()
    return {"kobo_auto": bool(conf["auto"]), "kobo_folder": conf["folder"],
            "kobo_kepub": bool(conf["kepub"]), "kobo_kepubify": conf["kepubify"]}


def kobo_send(path: Path, result: core.Result | None) -> str:
    """Copy one book to the plugged-in Kobo; a line for the downloads panel."""
    kobos = kobo_lib.find_kobos()
    if not kobos:
        raise kobo_lib.KoboError("No Kobo plugged in - connect it by USB and try again.")
    if len(kobos) > 1:
        raise kobo_lib.KoboError("More than one Kobo is plugged in - keep just one.")
    conf = kobo_conf()
    kepubify = ""
    if conf["kepub"]:
        kepubify = kobo_lib.find_kepubify(conf["kepubify"])
        if not kepubify:
            raise kobo_lib.KoboError("KEPUB is on but kepubify was not found - "
                                     "set it in Settings, or turn KEPUB off.")
    folders = core.library_path(result)[0] if result is not None else []
    status, _where = kobo_lib.send(path, kobos[0], folders, conf["folder"], kepubify)
    return ("already on the Kobo" if status == "already there"
            else "sent to the Kobo - eject it to see the book")


def send_to_kobo(job: dict[str, Any], result: core.Result, path: Path) -> None:
    """After a download, when automatic sending is on. Never fails the download."""
    if not kobo_conf()["auto"] or _state["dev"] or not path.is_file():
        return
    job["note"] = "sending to the Kobo"
    try:
        job["kobo"] = kobo_send(path, result)
    except kobo_lib.KoboError as exc:
        job["kobo"] = f"not sent to the Kobo: {exc}"
    finally:
        job["note"] = ""


def calibre_status() -> dict[str, Any]:
    conf = _state["calibre"] or {}
    return {
        "calibre_enabled": bool(conf.get("enabled")),
        "calibre_cmd": conf.get("calibredb") or "",
        "calibre_library": conf.get("library") or "",
        "calibre_auto_add": conf.get("auto_add") or "",
        "calibre_tag": conf.get("tag", calibre_lib.DEFAULT_TAG),
    }


def calibre_fields(result: core.Result) -> dict[str, str]:
    """What Calibre is told about a book: the AI pass's answer when there is one."""
    ai = result.ai_meta or {}
    lang = (result.languages[0] if result.languages else "").split("-")[0]
    return {
        "title": (ai.get("title") or " ".join(result.title.split())).strip(),
        "author": (ai.get("author") or core.normalize_author(result.author)).strip(),
        "series": (ai.get("series") or "").strip(),
        "series_index": (ai.get("series_index") or "").strip(),
        "language": lang,
    }


def send_to_calibre(job: dict[str, Any], result: core.Result, path: Path) -> None:
    """
    Add a finished download to Calibre, when that is switched on.

    Never fails the download: the book is already safely on disk, so a Calibre
    problem is reported on the job and the rest carries on.
    """
    conf = _state["calibre"] or {}
    if not conf.get("enabled") or _state["dev"] or not path.is_file():
        return
    job["note"] = "adding to Calibre"
    try:
        added = calibre_lib.add_book(
            calibre_lib.find_calibredb(conf.get("calibredb") or ""),
            conf.get("library") or "", path, calibre_fields(result),
            tag=conf.get("tag", calibre_lib.DEFAULT_TAG),
            auto_add=conf.get("auto_add") or "")
        job["calibre"] = added.detail
    except calibre_lib.CalibreError as exc:
        job["calibre"] = f"not added to Calibre: {exc}"
        app.logger.warning("Calibre add failed for %s: %s", result.md5[:8], exc)
    finally:
        job["note"] = ""


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

@app.get("/")
def index():
    return render_template("index.html", status=status_payload(),
                           token=_guard["token"])


@app.get("/api/status")
def api_status():
    return jsonify(status_payload())


@app.post("/api/quota")
def api_quota():
    """Re-read the live quota from the account page."""
    refresh_quota(ensure_session())
    return jsonify(status_payload())


@app.post("/api/settings")
def api_settings():
    data = request.get_json(silent=True) or {}
    domain = (data.get("domain") or "").strip()
    key = (data.get("key") or "").strip()
    out_dir = (data.get("out_dir") or "").strip()

    if domain:
        _state["domain"] = core.re.sub(r"^https?://", "", domain).rstrip("/")
    if key:
        _state["key"] = key
    if out_dir:
        _state["out_dir"] = abs_out_dir(out_dir)

    if "ai_enabled" in data or (data.get("ai_key") or "").strip():
        ai = dict(_state["ai"] or {})
        ai["enabled"] = bool(data.get("ai_enabled"))
        if (data.get("ai_key") or "").strip():
            ai["api_key"] = data["ai_key"].strip()
        ai.setdefault("model", "gemini-flash-latest")
        _state["ai"] = ai

    with _lock:
        _state["session"] = None  # new credentials, new session
    ensure_session(force_login=True)
    persist_config()

    return jsonify(status_payload())


@app.get("/api/ai/check")
def api_ai_check():
    """Is the AI naming pass importable and configured? Used by the UI and to
    verify the frozen build actually bundled title_ai."""
    try:
        import title_ai
        available = True
        detail = f"module ok, default model {title_ai.DEFAULT_MODEL}"
    except ImportError as exc:
        available, detail = False, f"not bundled: {exc}"
    cfg = {"ai": _state["ai"]} if _state["ai"] else {}
    return jsonify({
        "available": available,
        "detail": detail,
        "configured": available and __import__("title_ai").configured(cfg) if available else False,
    })


@app.post("/api/tutorial/seen")
def api_tutorial_seen():
    """Remember the walkthrough has been shown, so it only greets you once."""
    _state["show_tutorial"] = False
    cfg = core.load_config()
    cfg["tutorial_seen"] = True
    cfg.setdefault("domain", _state["domain"])
    cfg.setdefault("out_dir", _state["out_dir"])
    core.save_config(cfg)
    return jsonify(status_payload())


@app.post("/api/dropbox/start")
def api_dropbox_start():
    """Step one of connecting: hand back the URL the user approves."""
    global _verifier
    app_key = ((request.get_json(silent=True) or {}).get("app_key") or "").strip()
    if not app_key:
        return jsonify({"error": "paste your Dropbox App key first"}), 400
    url, _verifier = dropbox_lib.auth_start(app_key)
    conf = dict(_state["dropbox"] or {})
    conf["app_key"] = app_key
    _state["dropbox"] = conf
    return jsonify({"url": url})


@app.post("/api/dropbox/finish")
def api_dropbox_finish():
    """Step two: swap the pasted code for a lasting connection."""
    code = ((request.get_json(silent=True) or {}).get("code") or "").strip()
    conf = dict(_state["dropbox"] or {})
    if not code:
        return jsonify({"error": "paste the code Dropbox showed you"}), 400
    if not conf.get("app_key") or not _verifier:
        return jsonify({"error": "start the connection again"}), 400
    try:
        conf["refresh_token"] = dropbox_lib.auth_finish(
            conf["app_key"], code, _verifier)
        _state["dropbox"] = conf
        client = dbx()
        conf["account"] = client.account_name()
        _state["dropbox"] = conf
    except dropbox_lib.DropboxError as exc:
        return jsonify({"error": str(exc)}), 400
    persist_config()
    read_library(force=True)
    return jsonify(status_payload())


@app.post("/api/dropbox/disconnect")
def api_dropbox_disconnect():
    global _dbx
    _state["dropbox"] = None
    _dbx = None
    _library.update(books=[], folders=[], keys={}, read_at=0.0, error="")
    cfg = core.load_config()
    cfg.pop("dropbox", None)
    core.save_config(cfg)
    return jsonify(status_payload())


def library_payload() -> dict[str, Any]:
    return {"books": _library["books"], "folders": _library["folders"],
            "error": _library["error"], "connected": dbx() is not None}


@app.get("/api/library")
def api_library():
    read_library(force=request.args.get("refresh") == "1")
    return jsonify(library_payload())


def prune_empty_parents(client: dropbox_lib.Dropbox, path: str) -> None:
    """
    Remove the folders a deleted book left empty.

    Only its own author/series folders, and only while they hold nothing else -
    an author with one book should not leave a permanently empty folder behind,
    but nothing unrelated gets touched either.
    """
    parts = [p for p in path.split("/") if p][:-1]        # drop the filename
    while parts:
        folder = "/" + "/".join(parts)
        inside = folder.lower() + "/"
        if any(x["path"].lower().startswith(inside)
               for x in _library["books"] + _library["folders"]):
            return
        try:
            client.delete(folder)
        except dropbox_lib.DropboxError:
            return                                        # leave it; not worth failing over
        _library["folders"] = [f for f in _library["folders"] if f["path"] != folder]
        parts.pop()


@app.post("/api/library/delete")
def api_library_delete():
    path = ((request.get_json(silent=True) or {}).get("path") or "").strip()
    client = dbx()
    if client is None:
        return jsonify({"error": "Dropbox is not connected"}), 400
    if not path.startswith("/"):
        return jsonify({"error": "that is not a library path"}), 400
    try:
        client.delete(path)
    except dropbox_lib.DropboxError as exc:
        return jsonify({"error": str(exc)}), 502
    read_library(force=True)
    prune_empty_parents(client, path)
    return jsonify(library_payload())


def _new_lib_job(path: str) -> dict[str, Any]:
    name = path.rsplit("/", 1)[-1]
    job = {
        "id": str(next(_job_ids)),
        "library": path,
        "from_library": True,
        "md5": "",
        "title": Path(name).stem,
        "ext": Path(name).suffix.lstrip("."),
        "status": "downloading",
        "done": 0,
        "total": 0,
        "speed": 0.0,
        "path": "",
        "error": "",
    }
    with _lock:
        _jobs[job["id"]] = job
    return job


def _run_library_job(job: dict[str, Any], path: str) -> None:
    """Copy a book out of the library. Costs no fast-download credit."""
    try:
        client = dbx()
        if client is None:
            raise RuntimeError("Dropbox is not connected")
        started = time.monotonic()

        def progress(done: int, total: int) -> None:
            job["done"], job["total"] = done, total
            job["speed"] = done / max(time.monotonic() - started, 0.001) / 1048576

        dest = client.download(path, Path(_state["out_dir"]), progress)
        job["path"] = str(dest)
        if not job["total"]:
            job["total"] = job["done"]
        job["status"] = "done"
    except Exception as exc:                      # shown in the UI, not swallowed
        job["status"] = "error"
        job["error"] = str(exc)


@app.post("/api/library/download")
def api_library_download():
    path = ((request.get_json(silent=True) or {}).get("path") or "").strip()
    if dbx() is None:
        return jsonify({"error": "Dropbox is not connected"}), 400
    if path not in {b["path"] for b in _library["books"]}:
        return jsonify({"error": "that book is not in the library - refresh and retry"}), 404
    job = _new_lib_job(path)
    threading.Thread(target=_run_library_job, args=(job, path), daemon=True).start()
    return jsonify({"job": dict(job)})


# --------------------------------------------------------------------------- #
# managing either collection: new folder, add books, move
#
# The two sides expose the same four calls - ensure_folder, upload, move,
# delete - so everything below is written once against whichever client the
# route names, rather than twice with the words changed.
# --------------------------------------------------------------------------- #

def clean_segment(name: str) -> str:
    """
    A folder name a person typed, made safe to use as one.

    Emptiness is decided before sanitize() sees it: that function substitutes
    "download" for an empty name, which is the right answer for a file with no
    usable title and quite the wrong one here - a blank box would silently
    create a folder called "download".
    """
    cleaned = " ".join((name or "").split()).strip("/. ")
    return core.sanitize(cleaned, 100) if cleaned else ""


def side(which: str):
    """(client, index, refresh, payload) for "library" or "koreader"."""
    if which == "koreader":
        return koreader(), _koreader_index, read_koreader, koreader_payload
    return dbx(), _library, read_library, library_payload


def side_error(which: str) -> str:
    return ("No reader set up yet - add it in Settings" if which == "koreader"
            else "Dropbox is not connected")


def do_mkdir(which: str):
    data = request.get_json(silent=True) or {}
    parent = (data.get("parent") or "").rstrip("/")
    name = clean_segment(data.get("name") or "")
    client, index, refresh, payload = side(which)
    if client is None:
        return jsonify({"error": side_error(which)}), 400
    if not name:
        return jsonify({"error": "Give the folder a name"}), 400
    path = f"{parent}/{name}"
    if any(f["path"].lower() == path.lower() for f in index["folders"]):
        return jsonify({"error": f"There is already a folder called “{name}” here"}), 409
    try:
        client.ensure_folder(path)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502
    refresh(force=True)
    return jsonify(payload())


def do_move(which: str):
    data = request.get_json(silent=True) or {}
    path = (data.get("path") or "").strip()
    to = (data.get("to") or "").rstrip("/")
    client, index, refresh, payload = side(which)
    if client is None:
        return jsonify({"error": side_error(which)}), 400
    known = {b["path"] for b in index["books"]} | {f["path"] for f in index["folders"]}
    if path not in known:
        return jsonify({"error": "that is not there any more - refresh and retry"}), 404
    if to and not any(f["path"] == to for f in index["folders"]):
        return jsonify({"error": "no such folder"}), 404

    name = path.rsplit("/", 1)[-1]
    dest = f"{to}/{name}"
    if dest == path:
        return jsonify(payload())                    # already where you asked for
    if path.rstrip("/") and (to + "/").startswith(path.rstrip("/") + "/"):
        # a folder cannot be moved inside itself; the server would either error
        # obscurely or, worse, lose the subtree
        return jsonify({"error": "A folder cannot be moved inside itself"}), 400
    try:
        client.move(path, dest)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502
    refresh(force=True)
    return jsonify(payload())


def do_add(which: str):
    """
    Add books from this computer.

    The OS file chooser is used rather than a browser upload box: the server can
    then read the files straight off disk instead of having them pushed through
    the browser first, which for a 300 MB scan is the difference between one
    copy and two.
    """
    data = request.get_json(silent=True) or {}
    parent = (data.get("parent") or "").rstrip("/")
    client, index, refresh, payload = side(which)
    if client is None:
        return jsonify({"error": side_error(which)}), 400

    chosen = pick_files(_state["out_dir"])
    if not chosen:
        return jsonify({**payload(), "added": 0, "cancelled": True})

    job = _new_lib_job(f"{parent}/…")
    job.update(title=f"{len(chosen)} file{'' if len(chosen) == 1 else 's'}",
               status="uploading", ext="")
    threading.Thread(target=_run_add_job, args=(job, which, parent, chosen),
                     daemon=True).start()
    return jsonify({**payload(), "added": len(chosen), "job": dict(job)})


def _run_add_job(job: dict[str, Any], which: str, parent: str,
                 chosen: list[str]) -> None:
    client, index, refresh, _ = side(which)
    total = sum(Path(f).stat().st_size for f in chosen if Path(f).is_file())
    base = 0
    done_files, failed = 0, []
    try:
        for name in chosen:
            local = Path(name)
            if not local.is_file():
                continue
            job["title"] = local.name

            def up(sent: int, of: int, base=base) -> None:
                job["done"], job["total"] = base + sent, total or of

            try:
                landed = client.upload(local, f"{parent}/{local.name}", up)
                if which == "library":
                    remember_in_library(landed, local.stat().st_size)
                done_files += 1
            except Exception as exc:
                failed.append(f"{local.name}: {exc}")
            base += local.stat().st_size
        job["done"] = job["total"] = total or 1
        job["title"] = f"{done_files} added"
        job["status"] = "error" if failed and not done_files else "done"
        job["error"] = "; ".join(failed)[:300]
        job["library" if which == "library" else "koreader"] = parent or "/"
    except Exception as exc:
        job["status"] = "error"
        job["error"] = str(exc)
    finally:
        refresh(force=True)


@app.post("/api/library/mkdir")
def api_library_mkdir():
    return do_mkdir("library")


@app.post("/api/library/move")
def api_library_move():
    return do_move("library")


@app.post("/api/library/add")
def api_library_add():
    return do_add("library")


@app.post("/api/koreader/mkdir")
def api_koreader_mkdir():
    return do_mkdir("koreader")


@app.post("/api/koreader/move")
def api_koreader_move():
    return do_move("koreader")


@app.post("/api/koreader/add")
def api_koreader_add():
    return do_add("koreader")


# --------------------------------------------------------------------------- #
# KOReader over SSH
# --------------------------------------------------------------------------- #

def koreader_payload() -> dict[str, Any]:
    return {"books": _koreader_index["books"], "folders": _koreader_index["folders"],
            "error": _koreader_index["error"], "connected": koreader() is not None,
            "root": (_state["koreader"] or {}).get("root") or koreader_lib.DEFAULT_ROOT}


@app.post("/api/koreader/settings")
def api_koreader_settings():
    """Save the device details and prove they work in one step."""
    global _kor
    data = request.get_json(silent=True) or {}
    host = (data.get("host") or "").strip()
    conf = dict(_state["koreader"] or {})
    if host and host != conf.get("host"):
        conf.pop("fingerprint", None)      # a different address is a different device
    conf.update({
        "host": host,
        "port": int(data.get("port") or koreader_lib.DEFAULT_PORT),
        "user": (data.get("user") or koreader_lib.DEFAULT_USER).strip(),
        "key_path": (data.get("key_path") or "").strip(),
        "root": "/" + (data.get("root") or koreader_lib.DEFAULT_ROOT).strip().strip("/"),
    })
    if data.get("password") is not None and data.get("password") != "":
        conf["password"] = data["password"]
    conf.setdefault("password", "")
    _state["koreader"] = conf if host else None
    _kor = None
    persist_config()
    _koreader_index.update(books=[], folders=[], keys={}, read_at=0.0, error="")

    if not host:
        return jsonify({**status_payload(), "koreader_name": ""})
    client = koreader()
    try:
        name = client.account_name()
        remember_fingerprint(client)
    except koreader_lib.KOReaderError as exc:
        return jsonify({"error": str(exc)}), 502
    read_koreader(force=True)
    return jsonify({**status_payload(), "koreader_name": name,
                    "koreader_free": client.free_space()})


@app.post("/api/koreader/forget")
def api_koreader_forget():
    global _kor
    if _kor is not None:
        _kor.close()
    _kor = None
    _state["koreader"] = None
    _koreader_index.update(books=[], folders=[], keys={}, read_at=0.0, error="")
    cfg = core.load_config()
    cfg.pop("koreader", None)
    core.save_config(cfg)
    return jsonify(status_payload())


@app.get("/api/koreader/list")
def api_koreader_list():
    read_koreader(force=request.args.get("refresh") == "1")
    return jsonify(koreader_payload())


@app.post("/api/koreader/download")
def api_koreader_download():
    """One book, device -> this computer. Shows up in the Downloads panel."""
    path = ((request.get_json(silent=True) or {}).get("path") or "").strip()
    client = koreader()
    if client is None:
        return jsonify({"error": "No reader set up yet - add it in Settings"}), 400
    if path not in {b["path"] for b in _koreader_index["books"]}:
        return jsonify({"error": "that book is not on your reader - refresh and retry"}), 404
    job = _new_lib_job(path)
    job["source"] = "koreader"
    threading.Thread(target=_run_koreader_job, args=(job, path), daemon=True).start()
    return jsonify({"job": dict(job)})


def _run_koreader_job(job: dict[str, Any], path: str) -> None:
    """Copy a book off the device. Costs nothing but time."""
    try:
        client = koreader()
        if client is None:
            raise RuntimeError("No reader set up")
        started = time.monotonic()

        def progress(done: int, total: int) -> None:
            job["done"], job["total"] = done, total
            job["speed"] = done / max(time.monotonic() - started, 0.001) / 1048576

        dest = client.download(path, Path(_state["out_dir"]), progress)
        job["path"] = str(dest)
        if not job["total"]:
            job["total"] = job["done"]
        job["status"] = "done"
    except Exception as exc:
        job["status"] = "error"
        job["error"] = str(exc)


@app.post("/api/koreader/delete")
def api_koreader_delete():
    """
    Remove one book from the device, its reading progress, and any folder that
    leaves empty. The only thing in this feature that deletes - sync never does.
    """
    path = ((request.get_json(silent=True) or {}).get("path") or "").strip()
    client = koreader()
    if client is None:
        return jsonify({"error": "No reader set up yet - add it in Settings"}), 400

    with _lock:
        is_book = path in {b["path"] for b in _koreader_index["books"]}
        is_folder = path in {f["path"] for f in _koreader_index["folders"]}
    if not is_book and not is_folder:
        return jsonify({"error": "that is not on your reader - refresh and retry"}), 404

    try:
        if is_folder:
            client.delete_folder(path)     # everything inside it goes too
        else:
            client.delete(path)
        client.prune_empty_parents(path)
    except koreader_lib.KOReaderError as exc:
        return jsonify({"error": str(exc)}), 502
    read_koreader(force=True)
    return jsonify(koreader_payload())


# --------------------------------------------------------------------------- #
# comparing the two sides
# --------------------------------------------------------------------------- #

def koreader_target(book: dict[str, Any]) -> str:
    """Where a library book belongs on the device - the same folders it has here."""
    parts = [p for p in book["path"].split("/") if p]
    return "/" + "/".join(parts)


def library_target(book: dict[str, Any]) -> str:
    """Where a device book belongs in the library, read from its name and folders."""
    folders = [p for p in book["parent"].split("/") if p]
    result = core.result_from_file(book["name"], folders)
    dest, filename = core.library_path(result)
    return "/" + "/".join(dest + [filename])


def compare_sides(force: bool = False) -> dict[str, Any]:
    """
    What each side is missing.

    Matched on the loose filename key, not on the path: a book moved into a
    different folder by hand is still the same book, and a device that had files
    sitting flat before any of this existed must not have them all sent again.
    """
    lib = read_library(force=force)
    dev = read_koreader(force=force)
    if lib["error"] or dev["error"]:
        return {"error": lib["error"] or dev["error"], "to_koreader": [],
                "to_library": [], "same": 0}

    lib_keys = {library_key(b["name"]) for b in lib["books"]}
    dev_keys = {library_key(b["name"]) for b in dev["books"]}

    to_koreader = [{"path": b["path"], "name": b["name"], "size": b.get("size", 0),
                  "dest": koreader_target(b)}
                 for b in lib["books"] if library_key(b["name"]) not in dev_keys]
    to_library = [{"path": b["path"], "name": b["name"], "size": b.get("size", 0),
                   "dest": library_target(b)}
                  for b in dev["books"] if library_key(b["name"]) not in lib_keys]
    return {"error": "", "to_koreader": to_koreader, "to_library": to_library,
            "same": len(lib_keys & dev_keys)}


@app.post("/api/koreader/status")
def api_koreader_status():
    """
    Change how far through a book KOReader thinks you are.

    Writes to the device's own sidecar, so the change is what KOReader itself
    will show - not a note kept on this side that the device knows nothing about.
    """
    data = request.get_json(silent=True) or {}
    path = (data.get("path") or "").strip()
    status = (data.get("status") or "").strip()
    try:
        percent = float(data.get("percent", 0) or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "that is not a percentage"}), 400
    if percent > 1:
        percent /= 100.0                       # the page sends 0-100

    client = koreader()
    if client is None:
        return jsonify({"error": "No reader set up yet - add it in Settings"}), 400
    if path not in {b["path"] for b in _koreader_index["books"]}:
        return jsonify({"error": "that book is not on your reader - refresh and retry"}), 404
    if status == "finished":
        percent = 1.0

    try:
        # "unread" is KOReader's Reset: the whole record goes, because a status
        # on its own is ignored while the reading position is still there
        if status in ("unread", "reset"):
            got = client.reset_book(path)
        else:
            got = client.set_status(path, status, percent)
    except koreader_lib.KOReaderError as exc:
        return jsonify({"error": str(exc)}), 502

    with _lock:                                # show it at once, without re-listing
        for book in _koreader_index["books"]:
            if book["path"] == path:
                book.update(got)
    return jsonify(koreader_payload())


@app.get("/api/koreader/scan")
def api_koreader_scan():
    if dbx() is None:
        return jsonify({"error": "Connect Dropbox first - the library is one half of "
                                 "the comparison"}), 400
    if koreader() is None:
        return jsonify({"error": "No reader set up yet - add it in Settings"}), 400
    data = compare_sides(force=request.args.get("refresh") == "1")
    if data["error"]:
        return jsonify(data), 502
    return jsonify({**data, "dev": _state["dev"]})


@app.get("/api/koreader/job")
def api_koreader_job():
    with _lock:
        return jsonify({"running": _sync["running"], "note": _sync["note"],
                        "items": [dict(i) for i in _sync["items"]]})


@app.post("/api/koreader/sync")
def api_koreader_sync():
    """Move the chosen books. Never deletes - a missing file only ever means copy."""
    global _sync
    data = request.get_json(silent=True) or {}
    to_koreader = [p for p in (data.get("to_koreader") or []) if isinstance(p, str)]
    to_library = [p for p in (data.get("to_library") or []) if isinstance(p, str)]
    if _sync["running"]:
        return jsonify({"error": "a sync is already running"}), 409
    if not to_koreader and not to_library:
        return jsonify({"error": "nothing selected"}), 400
    if dbx() is None or koreader() is None:
        return jsonify({"error": "Both the library and your reader have to be set up"}), 400

    plan = compare_sides()
    want_k = {i["path"]: i for i in plan["to_koreader"] if i["path"] in set(to_koreader)}
    want_l = {i["path"]: i for i in plan["to_library"] if i["path"] in set(to_library)}
    items = [{"path": p, "name": i["name"], "dest": i["dest"], "way": "to_koreader",
              "status": "waiting", "done": 0, "total": i["size"], "error": ""}
             for p, i in want_k.items()]
    items += [{"path": p, "name": i["name"], "dest": i["dest"], "way": "to_library",
               "status": "waiting", "done": 0, "total": i["size"], "error": ""}
              for p, i in want_l.items()]
    if not items:
        return jsonify({"error": "those books are already on both sides"}), 400

    with _lock:
        _sync.update(running=True, note="", items=items)
    threading.Thread(target=_run_sync, daemon=True).start()
    return jsonify({"running": True, "items": [dict(i) for i in items]})


def _run_sync() -> None:
    """
    Carry the plan out, one book at a time, through a scratch folder.

    Sync traffic has no business in the user's Downloads, so transfers stage in
    a temp folder that is cleaned up as it goes.
    """
    import shutil
    import tempfile
    staging = Path(tempfile.mkdtemp(prefix="aa-sync-"))
    moved = 0
    try:
        for item in _sync["items"]:
            if _state["dev"]:
                item.update(status="skipped", error="developer mode - nothing moved")
                continue
            try:
                item["status"] = "copying"
                if item["way"] == "to_koreader":
                    _push_to_koreader(item, staging)
                else:
                    _pull_to_library(item, staging)
                item["status"] = "done"
                moved += 1
            except Exception as exc:
                item.update(status="error", error=str(exc))
        done = sum(1 for i in _sync["items"] if i["status"] == "done")
        failed = sum(1 for i in _sync["items"] if i["status"] == "error")
        _sync["note"] = (f"{done} book{'' if done == 1 else 's'} copied"
                         + (f", {failed} failed" if failed else ""))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        with _lock:
            _sync["running"] = False
        if moved:
            read_library(force=True)
            read_koreader(force=True)


def _push_to_koreader(item: dict[str, Any], staging: Path) -> None:
    """Library -> device, via a local copy."""
    client, box = koreader(), dbx()
    if client is None or box is None:
        raise RuntimeError("Both sides have to be connected")

    def down(done: int, total: int) -> None:
        item["done"], item["total"] = done // 2, max(total, 1)

    local = box.download(item["path"], staging, down)

    def up(sent: int, total: int) -> None:
        item["done"], item["total"] = total // 2 + sent // 2, max(total, 1)

    client.upload(local, item["dest"], up)
    item["done"] = item["total"]
    local.unlink(missing_ok=True)


def _pull_to_library(item: dict[str, Any], staging: Path) -> None:
    """Device -> library, via a local copy, filed by name."""
    client, box = koreader(), dbx()
    if client is None or box is None:
        raise RuntimeError("Both sides have to be connected")

    def down(done: int, total: int) -> None:
        item["done"], item["total"] = done // 2, max(total, 1)

    local = client.download(item["path"], staging, down)
    folders = item["dest"].strip("/").split("/")[:-1]
    here = ""
    for folder in folders:
        here += "/" + folder
        box.ensure_folder(here)

    def up(sent: int, total: int) -> None:
        item["done"], item["total"] = total // 2 + sent // 2, max(total, 1)

    landed = box.upload(local, item["dest"], up)
    remember_in_library(landed, local.stat().st_size if local.is_file() else 0)
    item["done"] = item["total"]
    local.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Goodreads: one book at a time, started from the book itself
# --------------------------------------------------------------------------- #

def gr_conf() -> dict[str, Any]:
    return dict(_state["goodreads"] or {})


def gr_book(path: str) -> dict[str, Any] | None:
    """One book off the reader, with its reading state and a title/author to search on."""
    with _lock:
        found = next((dict(b) for b in _koreader_index["books"]
                      if b.get("path") == path and b.get("kind") != "folder"), None)
    if not found:
        return None
    folders = [f for f in (found.get("parent") or "").strip("/").split("/") if f]
    named = core.parse_library_name(found.get("name", ""), folders)
    return {
        "path": path,
        "name": found.get("name", ""),
        "title": named.get("title") or Path(found.get("name", "")).stem,
        "author": named.get("author", ""),
        "status": found.get("status", "unread"),
        "percent": float(found.get("percent") or 0.0),
    }


def _gr_open() -> Any:
    return goodreads_lib.Goodreads(GOODREADS_PROFILE, on_status=lambda t: None)


@app.post("/api/goodreads/find")
def api_goodreads_find():
    """
    Step one: work out which Goodreads book this is, and what it needs.

    Signing in happens here if it has to - there is no separate Connect step, so
    the window simply asks and then carries on. Nothing is written.
    """
    path = ((request.get_json(silent=True) or {}).get("path") or "").strip()
    book = gr_book(path)
    if not book:
        return jsonify({"error": "that book is not on your reader - refresh and retry"}), 404
    if book["status"] not in ("reading", "finished"):
        return jsonify({"error": "only books you have started can be synced"}), 400
    if goodreads_lib.available():
        return jsonify({"error": goodreads_lib.available()}), 400

    remembered = goodreads_lib.load_map(GOODREADS_MAP)
    seen = remembered["books"].get(path) or {}
    try:
        with _slow_turn:
            with _gr_open() as gr_win:
                gr_win.ensure_signed_in()

                rows, chosen, how = [], seen.get("book_id", ""), "remembered"
                if chosen:
                    # already matched once; confirm it still is what we think
                    detail = gr_win.book_details(chosen)
                    rows = [{**detail, "score": 1.0}]
                else:
                    # your own shelf first: a book you are part-way through is
                    # nearly always already on it, and the edition there is the
                    # right one by definition. Only then pay for a search.
                    on_shelf = gr_win.find_on_shelf(book["title"], book["author"])
                    if on_shelf:
                        rows, chosen, how = [on_shelf], on_shelf["book_id"], "shelf"
                    else:
                        best, rows = gr_win.best_match(book["title"], book["author"])
                        chosen = (best or {}).get("book_id", "")
                        how = "search"

                shelf_now = rating_now = ""
                if chosen:
                    shelf_now = gr_win.current_shelf(chosen)
                    rating_now = gr_win.rating_of(chosen)
    except goodreads_lib.GoodreadsError as exc:
        return jsonify({"error": str(exc)}), 502

    plan = goodreads_lib.what_to_do(
        book["status"], book["percent"], shelf_now,
        seen.get("last_percent"), gr_conf().get("abandoned_shelf", ""))
    return jsonify({
        "book": book, "rows": rows[:6], "suggest": chosen,
        "shelf_now": shelf_now, "rating_now": rating_now or 0,
        "plan": plan, "remembered": bool(seen.get("book_id")), "how": how,
    })


@app.post("/api/goodreads/push")
def api_goodreads_push():
    """Step two: make the change you confirmed."""
    data = request.get_json(silent=True) or {}
    path = (data.get("path") or "").strip()
    book_id = (data.get("book_id") or "").strip()
    try:
        rating = int(data.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0

    book = gr_book(path)
    if not book:
        return jsonify({"error": "that book is not on your reader - refresh and retry"}), 404
    if not book_id.isdigit():
        return jsonify({"error": "pick which Goodreads book this is first"}), 400
    if goodreads_lib.available():
        return jsonify({"error": goodreads_lib.available()}), 400

    remembered = goodreads_lib.load_map(GOODREADS_MAP)
    seen = remembered["books"].get(path) or {}
    did: list[str] = []
    try:
        with _slow_turn:
            with _gr_open() as gr_win:
                gr_win.ensure_signed_in()
                shelf_now = gr_win.current_shelf(book_id)
                plan = goodreads_lib.what_to_do(
                    book["status"], book["percent"], shelf_now,
                    seen.get("last_percent"), gr_conf().get("abandoned_shelf", ""))

                if plan["shelf"]:
                    gr_win.set_shelf(book_id, plan["shelf"])
                    did.append("shelved as " + plan["shelf"])
                if plan["progress"] is not None:
                    whole = gr_win.set_progress(book_id, plan["progress"])
                    did.append(f"{whole}%")
                if rating:
                    gr_win.set_rating(book_id, rating)
                    did.append(f"rated {rating}/5")
    except goodreads_lib.GoodreadsError as exc:
        return jsonify({"error": str(exc)}), 502

    # remember the match and where we left it, so a repeat press does nothing
    entry = dict(seen)
    entry.update({"book_id": book_id, "title": book["title"],
                  "author": book["author"], "last_status": book["status"],
                  "last_percent": book["percent"]})
    if rating:
        entry["rating"] = rating
    remembered["books"][path] = entry
    goodreads_lib.save_map(GOODREADS_MAP, remembered)

    return jsonify({"did": did or ["nothing needed changing"],
                    "book_id": book_id})


def cover_tries(url: str) -> list[tuple[str, str]]:
    """
    (host, url) for every address worth trying for one cover, best first.

    A host that has already turned us away this run is tried last rather than
    dropped: the wall is not necessarily permanent, but there is no sense
    paying for the same refusal on all twenty cards of the next search first.
    """
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(url)
    hosts = [parts.netloc] + [h for h in COVER_MIRRORS.get(parts.netloc, [])
                              if h != parts.netloc]
    hosts.sort(key=lambda h: h in _cover_walled)      # stable: order is kept otherwise
    return [(h, urlunsplit(parts._replace(netloc=h))) for h in hosts]


COVER_MAX_REDIRECTS = 3
# what the proxy will hand back: raster formats only. An SVG is an image/* too,
# but it is a document that can carry script, and it is served from our origin
COVER_TYPES = ("image/jpeg", "image/jpg", "image/png", "image/gif",
               "image/webp", "image/avif")


def fetch_cover(url: str) -> tuple[bytes, str] | None:
    """
    One cover as (bytes, content type), or None if that address will not give it.

    Redirects are followed by hand so that every hop is held to the same rule as
    the first: https, and a host on the public internet - never this machine or
    the local network (see local_guard.public_https_url).
    """
    try:
        for _ in range(COVER_MAX_REDIRECTS + 1):
            if not local_guard.public_https_url(url):
                return None
            answer = core.requests.get(
                url, timeout=20, stream=True, allow_redirects=False,
                headers={"User-Agent": core.USER_AGENT,
                         "Referer": f"https://{_state['domain']}/"})
            if answer.is_redirect:
                from urllib.parse import urljoin
                url = urljoin(url, answer.headers.get("Location") or "")
                answer.close()
                continue
            break
        else:
            return None
        with answer:
            answer.raise_for_status()
            kind = (answer.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if kind not in COVER_TYPES:
                return None                # a wall page, served with a straight face
            blob = answer.raw.read(COVER_MAX_BYTES + 1, decode_content=True)
    except Exception:
        return None
    return (blob, kind) if 0 < len(blob) <= COVER_MAX_BYTES else None


@app.get("/api/cover")
def api_cover():
    """
    Fetch a cover image and hand it on from here.

    The page used to load covers straight from the archive's image host. That
    works in an ordinary browser, but the app window is WebView2, and Edge's
    tracking prevention blocks third-party image hosts before the page ever sees
    the request - so every cover fell back to its placeholder while the same URL
    fetched perfectly from Python. Serving them from 127.0.0.1 sidesteps the
    question entirely.

    Deliberately narrow, because this is a fetcher that takes a URL: https only,
    only what comes back as an image, and a size cap. The one rewrite it will do
    is swapping a walled cover host for its mirror - see COVER_MIRRORS - which
    is a move between two known names, not anywhere the URL asks to go.
    """
    url = (request.args.get("u") or "").strip()
    if not url.startswith("https://"):
        return jsonify({"error": "https image urls only"}), 400

    got = None
    for host, attempt in cover_tries(url):
        got = fetch_cover(attempt)
        if got:
            _cover_walled.discard(host)
            break
        _cover_walled.add(host)
    if got is None:
        return jsonify({"error": "could not fetch that cover"}), 502
    blob, kind = got

    reply = app.make_response(blob)
    reply.headers["Content-Type"] = kind
    # covers never change, and a book list re-renders constantly
    reply.headers["Cache-Control"] = "public, max-age=604800"
    return reply


@app.post("/api/dest")
def api_dest():
    """Where downloads should go: computer, library, or both."""
    dest = ((request.get_json(silent=True) or {}).get("dest") or "").strip()
    if dest not in ("computer", "library", "both"):
        return jsonify({"error": "unknown destination"}), 400
    if dest != "computer" and dbx() is None:
        return jsonify({"error": "connect Dropbox first, in Settings"}), 400
    _state["dest"] = dest
    persist_config()
    return jsonify(status_payload())


@app.post("/api/logout")
def api_logout():
    """
    Forget the account. Everything else is kept.

    Nothing breaks by signing out - downloads simply take the free route from
    then on, which is what the app does for anyone without a key at all. The
    domain, download folder, library and KOReader settings all stay.
    """
    _state.update(key="", session=None, logged_in=False, login_error="", quota=None)
    cfg = core.load_config()
    cfg.pop("key", None)
    core.save_config(cfg)
    return jsonify(status_payload())


@app.post("/api/fast")
def api_fast():
    """The switch: spend fast credits, or always take the slow road."""
    _state["fast_enabled"] = bool((request.get_json(silent=True) or {}).get("on"))
    persist_config()
    return jsonify(status_payload())


@app.post("/api/jobs/cancel")
def api_job_cancel():
    """Stop a download that is still going - slow ones take minutes."""
    job_id = str((request.get_json(silent=True) or {}).get("id") or "")
    with _lock:
        job = _jobs.get(job_id)
    if job is None:
        return jsonify({"error": "unknown job"}), 404
    job["cancel"] = True
    return jsonify({"job": dict(job)})


@app.post("/api/dev")
def api_dev():
    """Developer mode: stand-in files instead of real downloads."""
    _state["dev"] = bool((request.get_json(silent=True) or {}).get("on"))
    persist_config()
    return jsonify(status_payload())


@app.post("/api/privacy/log")
def api_privacy_log():
    """The diagnostic log: on to report a bug, off (and deleted) otherwise."""
    on = bool((request.get_json(silent=True) or {}).get("on"))
    _state["diag_log"] = on
    persist_config()
    set_log_sink(on)
    if not on:
        LOG_PATH.unlink(missing_ok=True)
    return jsonify(status_payload())


def run_update_check() -> None:
    """Ask GitHub once; the page picks the answer up from the status."""
    _state["update"] = update_check.check(__version__)


@app.post("/api/update/settings")
def api_update_settings():
    """The switch for checking at launch. Off by default: see update_check."""
    _state["update_check"] = bool((request.get_json(silent=True) or {}).get("on"))
    persist_config()
    return jsonify(status_payload())


@app.post("/api/update/check")
def api_update_check():
    """Check now, because it was asked for - whether or not the switch is on."""
    run_update_check()
    return jsonify(status_payload())


def _remove(path: Path) -> bool:
    """Delete a file or folder; False if something (usually Edge) still holds it."""
    import shutil
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        return False
    return not path.exists()


@app.post("/api/privacy/wipe")
def api_privacy_wipe():
    """
    Erase every trace of use the app keeps, and nothing the user chose to keep.

    Goes: the download queue and its history, the search and Goodreads matches,
    both browser profiles (the history of pages visited and the Goodreads
    sign-in), and the diagnostic log. Stays: settings and keys, the books
    themselves, and whatever is in Dropbox, Calibre or on the reader.
    """
    global _queue_note
    busy = busy_work() or ("a Goodreads sync" if _gr_sync["running"] else "")
    if busy or _queue_running:
        return jsonify({"error": f"Wait for {busy or 'the queue'} to finish first."}), 409
    # the browser profiles must not be in use: hold the one-browser-at-a-time
    # turn while they go, so nothing can open them half-deleted
    if not _slow_turn.acquire(blocking=False):
        return jsonify({"error": "The browser is busy - try again in a moment."}), 409
    try:
        with _lock:
            _queue.clear()
            _jobs.clear()
            _results.clear()
            _cover_walled.clear()
            _search.update(key="", results=[], enriched=set())
            _queue_note = ""
        left = [path.name for path in (QUEUE_PATH, GOODREADS_MAP, SLOW_PROFILE,
                                       GOODREADS_PROFILE)
                if not _remove(path)]
        if _log["on"] and keeps_files():
            # Windows will not delete a file that is open: close it (which
            # deletes it), then start an empty one, since it is still wanted
            set_log_sink(False)
            set_log_sink(True)
        elif not _remove(LOG_PATH):
            left.append(LOG_PATH.name)
    finally:
        _slow_turn.release()
    return jsonify({**status_payload(), **queue_payload_full(), "left": left})


@app.errorhandler(Exception)
def api_error(exc: Exception):
    """
    Anything unhandled on an /api route still has to come back as JSON.

    Flask's default is an HTML error page, which the page cannot parse - the
    user just sees "bad response from server", which says nothing about what
    actually went wrong.
    """
    from werkzeug.exceptions import HTTPException
    if not request.path.startswith("/api/"):
        if isinstance(exc, HTTPException):
            return exc          # a 404 is not a crash: re-raising one turns the
        raise exc               # window's favicon probe into a 500 and a page
                                # of traceback in the log
    if isinstance(exc, HTTPException):
        # werkzeug's own wording is a paragraph; a toast wants a line
        return jsonify({"error": f"{exc.code} {exc.name} - {request.path}"}), exc.code
    app.logger.exception("%s failed", request.path)
    return jsonify({"error": secret_store.redact(f"{type(exc).__name__}: {exc}")[:300]}), 500


# --------------------------------------------------------------------------- #
# WiFi share: the reader's web browser downloads the books (see share_lib)
# --------------------------------------------------------------------------- #

_share = share_lib.ShareServer()
_share_tmp: dict[str, Any] = {"dir": None}


def _share_cleanup() -> None:
    """Converted KEPUB copies live only as long as the share."""
    import shutil
    if _share_tmp["dir"]:
        shutil.rmtree(_share_tmp["dir"], ignore_errors=True)
        _share_tmp["dir"] = None


def _share_books(paths: list[Path]) -> list[share_lib.Book]:
    """The chosen files as the reader will see them, as KEPUB if that is on."""
    import tempfile
    conf = kobo_conf()
    kepubify = kobo_lib.find_kepubify(conf["kepubify"]) if conf["kepub"] else ""
    if conf["kepub"] and not kepubify:
        raise share_lib.ShareError("KEPUB is on but kepubify was not found - set it "
                                   "in Settings, or turn KEPUB off.")
    books, seen = [], set()
    for path in paths:
        if not path.is_file() or path.name in seen:
            continue
        ext = path.name.lower().rsplit(".", 1)[-1] if "." in path.name else ""
        if ext not in kobo_lib.FORMATS:
            continue
        seen.add(path.name)
        if kepubify and ext == "epub":
            if not _share_tmp["dir"]:
                _share_tmp["dir"] = tempfile.mkdtemp(prefix="share-")
            try:
                made = kobo_lib.to_kepub(kepubify, path, Path(_share_tmp["dir"]))
            except kobo_lib.KoboError as exc:
                raise share_lib.ShareError(f"{path.name}: {exc}") from exc
            books.append(share_lib.Book(made, path.name[:-len(".epub")] + ".kepub.epub"))
        else:
            books.append(share_lib.Book(path, path.name))
    return books


@app.post("/api/share/start")
def api_share_start():
    """Start sharing: this session's downloads, or files chosen now."""
    source = ((request.get_json(silent=True) or {}).get("source") or "session")
    if source == "files":
        paths = [Path(p) for p in pick_files(_state["out_dir"]) if p]
        if not paths:
            return jsonify({"cancelled": True, **_share.status()})
    else:
        with _lock:
            paths = [Path(j["path"]) for j in _jobs.values()
                     if j.get("status") == "done" and j.get("path")]
    _share.stop()
    _share_cleanup()
    try:
        books = _share_books(paths)
        if not books:
            raise share_lib.ShareError(
                "No book to share - download some first, or choose files." if
                source != "files" else "None of those files is a book a reader opens.")
        _share.start(books)
    except share_lib.ShareError as exc:
        _share_cleanup()
        return jsonify({"error": str(exc)}), 400
    return jsonify(_share.status())


@app.post("/api/share/stop")
def api_share_stop():
    _share.stop()
    _share_cleanup()
    return jsonify(_share.status())


@app.get("/api/share/status")
def api_share_status():
    status = _share.status()
    if not status["active"] and _share_tmp["dir"]:
        _share_cleanup()                 # it timed out by itself
    return jsonify(status)


@app.post("/api/kobo/detect")
def api_kobo_detect():
    """Which Kobo is plugged in, and whether kepubify can be found."""
    return jsonify({"kobos": [k.as_dict() for k in kobo_lib.find_kobos()],
                    "kepubify": kobo_lib.find_kepubify(kobo_conf()["kepubify"])})


@app.post("/api/kobo/settings")
def api_kobo_settings():
    data = request.get_json(silent=True) or {}
    folder = (data.get("folder") or "").strip().strip("/\\")
    if folder.startswith(".") or ".." in folder.replace("\\", "/").split("/"):
        return jsonify({"error": "Pick a plain folder name for the Kobo."}), 400
    kepubify = (data.get("kepubify") or "").strip()
    kepub = bool(data.get("kepub"))
    if kepub and not kobo_lib.find_kepubify(kepubify):
        return jsonify({"error": "kepubify was not found there. Download it from "
                                 "github.com/pgaskin/kepubify and point to it here."}), 400
    _state["kobo"] = {"auto": bool(data.get("auto")), "folder": folder,
                      "kepub": kepub, "kepubify": kepubify}
    persist_config()
    return jsonify(status_payload())


@app.post("/api/kobo/send")
def api_kobo_send():
    """Send a finished download to the Kobo now."""
    job_id = str((request.get_json(silent=True) or {}).get("id") or "")
    with _lock:
        job = _jobs.get(job_id)
        result = _results.get(job["md5"]) if job and job.get("md5") else None
    if job is None or job.get("status") != "done" or not job.get("path"):
        return jsonify({"error": "That download is not on this computer."}), 404
    try:
        job["kobo"] = kobo_send(Path(job["path"]), result)
    except kobo_lib.KoboError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"job": dict(job)})


@app.post("/api/kobo/send-files")
def api_kobo_send_files():
    """Choose books on this computer (native dialog) and send them to the Kobo."""
    chosen = [Path(p) for p in pick_files(_state["out_dir"]) if p]
    if not chosen:
        return jsonify({"cancelled": True})
    sent, failed = [], []
    for book in chosen:
        try:
            sent.append(f"{book.name}: {kobo_send(book, None)}")
        except kobo_lib.KoboError as exc:
            failed.append(f"{book.name}: {exc}")
            if "plugged in" in str(exc):
                break
    return jsonify({"sent": sent, "failed": failed})


@app.post("/api/calibre/detect")
def api_calibre_detect():
    """Where Calibre, its library and its auto-add folder seem to be."""
    found = calibre_lib.detect()
    if found["calibredb"]:
        try:
            found["version"] = calibre_lib.version(found["calibredb"])
        except calibre_lib.CalibreError:
            found["version"] = ""
    return jsonify(found)


@app.post("/api/calibre/settings")
def api_calibre_settings():
    """Save the Calibre settings, checking each part as it goes."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    exe = (data.get("calibredb") or "").strip()
    library = (data.get("library") or "").strip()
    auto_add = (data.get("auto_add") or "").strip()
    tag = (data.get("tag") or "").strip().replace(",", " ")[:40]

    conf = {"enabled": enabled, "calibredb": exe, "library": library,
            "auto_add": auto_add, "tag": tag}
    if enabled:
        found = calibre_lib.find_calibredb(exe)
        if not found:
            return jsonify({"error": "calibredb was not found there. It sits in "
                                     "Calibre's install folder, usually "
                                     "C:\\Program Files\\Calibre2\\calibredb.exe"}), 400
        if not calibre_lib.is_library(library):
            return jsonify({"error": "That folder is not a Calibre library - it "
                                     "should hold a file called metadata.db."}), 400
        if auto_add and not Path(auto_add).is_dir():
            return jsonify({"error": "The auto-add folder does not exist."}), 400
        try:
            ver = calibre_lib.version(found)
        except calibre_lib.CalibreError as exc:
            return jsonify({"error": str(exc)}), 400
    else:
        ver = ""
    _state["calibre"] = conf
    persist_config()
    return jsonify({**status_payload(), "calibre_version": ver})


@app.post("/api/calibre/pick")
def api_calibre_pick():
    """A folder chooser for the Calibre settings. Chooses only; Save stores it."""
    start = ((request.get_json(silent=True) or {}).get("initial") or "").strip()
    return jsonify({"path": pick_folder(start or str(Path.home()))})


@app.post("/api/browse")
def api_browse():
    """Native folder chooser, applied and saved straight away."""
    chosen = pick_folder(_state["out_dir"])
    if not chosen:
        return jsonify({"cancelled": True, **status_payload()})
    _state["out_dir"] = abs_out_dir(chosen)
    persist_config()
    return jsonify({"cancelled": False, **status_payload()})


# Every search now keeps the whole answer instead of the first five rows of it.
# The archive hands back one page of about fifty hits per search; this is the
# ceiling on that, not a target worth making extra requests to reach.
SEARCH_FETCH = 100
PER_PAGE_MAX = 100

# The last search, kept whole so turning a page does not search again. A search
# costs a round trip to the site and sometimes twenty seconds through the
# browser, so paging through what was already fetched has to be free.
_search: dict[str, Any] = {"key": "", "results": [], "enriched": set()}


def search_key(query: str, exts: list[str], langs: list[str], sort: str) -> str:
    """What makes two searches the same search, and so the same cached page set."""
    return json.dumps([query.lower(), sorted(exts), sorted(langs), sort])


@app.post("/api/search")
def api_search():
    data = request.get_json(silent=True) or {}
    query = (data.get("q") or "").strip()
    if not query:
        return jsonify({"error": "empty query"}), 400

    per_page = max(1, min(int(data.get("per_page") or 10), PER_PAGE_MAX))
    page = max(1, int(data.get("page") or 1))
    exts = core.filter_values(data.get("ext"))
    langs = core.filter_values(data.get("lang"))
    sort = (data.get("sort") or "")
    key = search_key(query, exts, langs, sort)

    with _lock:
        cached = list(_search["results"]) if _search["key"] == key else None
    # pressing Search again means "ask the site again", even for the same words;
    # only turning a page is allowed to reuse what is already here
    if data.get("refresh"):
        cached = None

    session = ensure_session()
    if cached is None:
        try:
            html = search_html(session, query, ext=exts, lang=langs,
                               content=(data.get("content") or None),
                               sort=(sort or None))
        except (core.requests.RequestException, slow_lib.SlowError) as exc:
            return jsonify({"error": f"Search failed: {friendly_error(exc)}"}), 502
        cached = core.parse_results(html)[:SEARCH_FETCH]
        with _lock:
            _search.update(key=key, results=cached, enriched=set())

    total = len(cached)
    pages = max(1, -(-total // per_page))
    page = min(page, pages)
    start = (page - 1) * per_page
    shown = cached[start:start + per_page]

    # The counters are not in the page HTML - the site fetches them one record at
    # a time - so they are filled in for the page being looked at rather than for
    # every hit found, and remembered so a page revisited is instant.
    with _lock:
        pending = [r for r in shown if r.md5 not in _search["enriched"]]
    core.enrich_counts(session, _state["domain"], pending, TIMEOUT)

    with _lock:
        _search["enriched"].update(r.md5 for r in pending)
        for r in shown:
            _results[r.md5] = r

    return jsonify({"results": [with_have(r) for r in shown],
                    "page": page, "pages": pages, "total": total,
                    "per_page": per_page})


def _new_job(result: core.Result) -> dict[str, Any]:
    job = {
        "id": str(next(_job_ids)),
        "library": "",
        "md5": result.md5,
        "title": result.title,
        "ext": result.ext,
        "status": "linking",
        "done": 0,
        "total": 0,
        "speed": 0.0,
        "path": "",
        "error": "",
        "mode": "",            # filled in once it is known: fast or slow
        "note": "",            # what a slow download is doing right now
        "needs_you": False,    # a captcha is on screen
        "why_slow": "",
        "cancel": False,
    }
    with _lock:
        _jobs[job["id"]] = job
    return job


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or {}
    md5 = (data.get("md5") or "").strip().lower()

    with _lock:
        result = _results.get(md5)
    if result is None:
        return jsonify({"error": "unknown md5 - search for it again"}), 404
    # a key is no longer required: without one the slow route is used.
    # Only refuse when neither road is open.
    if not _state["key"] and slow_lib.available():
        return jsonify({"error": slow_lib.available()}), 400

    job = _new_job(result)
    force = bool(data.get("force"))
    threading.Thread(target=_run_job, args=(job, result), kwargs={"force": force},
                     daemon=True).start()
    return jsonify({"job": dict(job)})  # snapshot; the worker mutates the original


# --------------------------------------------------------------------------- #
# queue
# --------------------------------------------------------------------------- #

def queue_payload() -> list[dict[str, Any]]:
    with _lock:
        items = []
        for md5 in _queue:
            r = _results.get(md5)
            items.append({
                "md5": md5,
                "title": r.title if r else md5,
                "ext": r.ext if r else "",
                "size": r.size if r else "",
            })
        return items


@app.post("/api/queue")
def api_queue_add():
    data = request.get_json(silent=True) or {}
    md5 = (data.get("md5") or "").strip().lower()
    with _lock:
        if md5 not in _results:
            return jsonify({"error": "unknown md5 - search for it again"}), 404
        # A cap keeps a run to something that finishes in one sitting: a slow
        # download sits out a countdown per book, and the fast allowance is a
        # day's worth. Beyond this the queue stops being a plan and becomes a
        # backlog you cannot see the end of.
        if md5 not in _queue and len(_queue) >= QUEUE_LIMIT:
            return jsonify({
                "error": f"The queue holds {QUEUE_LIMIT} books at a time. "
                         f"Download some of these first, or remove a few."}), 409
        if md5 not in _queue:
            _queue.append(md5)
    save_queue()
    return jsonify(queue_payload_full())


@app.post("/api/queue/remove")
def api_queue_remove():
    data = request.get_json(silent=True) or {}
    md5 = (data.get("md5") or "").strip().lower()
    with _lock:
        if md5 in _queue:
            _queue.remove(md5)
    save_queue()
    return jsonify(queue_payload_full())


@app.post("/api/queue/clear")
def api_queue_clear():
    with _lock:
        _queue.clear()
    save_queue()
    return jsonify(queue_payload_full())


@app.post("/api/queue/start")
def api_queue_start():
    global _queue_running, _queue_note
    with _lock:
        if _queue_running:
            return jsonify({"error": "the queue is already downloading"}), 409
        if not _queue:
            return jsonify({"error": "the queue is empty"}), 400
        if not _state["key"] and slow_lib.available():
            return jsonify({"error": slow_lib.available()}), 400
        _queue_running = True
        _queue_note = ""

    threading.Thread(target=_run_queue, daemon=True).start()
    return jsonify(queue_payload_full())


# --------------------------------------------------------------------------- #
# batch: a list of titles -> the most-downloaded match for each
# --------------------------------------------------------------------------- #

BATCH_CANDIDATES = 10   # how many hits per title to weigh before picking
BATCH_KEEP = 5          # and how many of those to keep, so you can swap the pick
BATCH_WORKERS = 3       # concurrent searches; the site does not need hammering

_batch: dict[str, Any] = {"running": False, "done": 0, "total": 0, "results": []}


def batch_payload() -> dict[str, Any]:
    with _lock:
        return {"running": _batch["running"], "done": _batch["done"],
                "total": _batch["total"],
                # placeholders for titles still being looked up are left
                # out, so the page shows each hit the moment it lands
                "results": [r for r in _batch["results"] if r]}


@app.post("/api/batch")
def api_batch():
    data = request.get_json(silent=True) or {}
    raw = data.get("names") or ""
    names: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if line and line not in names:      # keep input order, drop repeats
            names.append(line)

    if not names:
        return jsonify({"error": "give me at least one title, one per line"}), 400
    # a key is no longer required: without one the slow route is used.
    # Only refuse when neither road is open.
    if not _state["key"] and slow_lib.available():
        return jsonify({"error": slow_lib.available()}), 400
    with _lock:
        if _batch["running"]:
            return jsonify({"error": "a batch is already running"}), 409
        _batch.update(running=True, done=0, total=len(names), results=[])

    # a list has no pages - every title gets one card - so the number the page
    # sends here is how many candidates to keep per title, so the best one is
    # shown and the rest are there to swap to
    keep = max(1, min(int(data.get("alternatives") or BATCH_KEEP), 25))
    threading.Thread(
        target=_run_batch,
        args=(names, core.filter_values(data.get("ext")),
              core.filter_values(data.get("lang")), keep),
        daemon=True,
    ).start()
    return jsonify({"batch": batch_payload()})


def _run_batch(names: list[str], ext: Filter, lang: Filter,
               keep: int = BATCH_KEEP) -> None:
    """
    Search each title and keep the single most-downloaded hit.

    The hits are handed back as ordinary result records so the page can show
    them exactly like a normal search - nothing is queued or downloaded here.
    """
    session = ensure_session()

    def _publish(where: int, row: dict[str, Any]) -> dict[str, Any]:
        """Put one finished title in its place, so the page can show it now."""
        with _lock:
            _batch["results"][where] = row
        return row

    def best_for(where: int, name: str) -> dict[str, Any]:
        try:
            html = search_html(session, name, ext=ext, lang=lang)
            # weigh at least as many as we intend to keep
            rows = core.parse_results(html)[:max(BATCH_CANDIDATES, keep)]
            core.enrich_counts(session, _state["domain"], rows, TIMEOUT)
            # keep the runners-up: the most-downloaded copy is usually the right
            # one, but not always - a wrong edition or a bad scan is easier to
            # swap for the next candidate than to go and search again by hand
            ranked = sorted(rows, key=lambda r: (r.downloads or 0), reverse=True)
            ranked = ranked[:keep]
            best = ranked[0] if ranked else None
        except Exception as exc:
            best, ranked = None, []
            error = friendly_error(exc)
        else:
            error = ""

        with _lock:
            _batch["done"] += 1
        if best is None:
            return _publish(where, {"name": name, "found": False,
                                    "error": error or "no results"})

        with _lock:
            for row in ranked:            # every one has to be queueable later
                _results[row.md5] = row
        return _publish(where, {"name": name, "found": True, "result": with_have(best),
                "others": [with_have(r) for r in ranked[1:]]})

    with _lock:
        # a slot per title, filled as each is found, so order follows the list
        # you typed rather than whichever search happened to finish first
        _batch["results"] = [None] * len(names)
    try:
        with ThreadPoolExecutor(max_workers=min(BATCH_WORKERS, len(names))) as pool:
            list(pool.map(lambda pair: best_for(*pair), enumerate(names)))
    finally:
        with _lock:
            _batch["running"] = False


def _run_queue() -> None:
    """Download the queue one file at a time - the archive counts every fast
    download against a daily quota, so firing them all at once helps nobody."""
    global _queue_running
    global _queue_note
    try:
        with _lock:                        # one AI request for the whole queue,
            pending = [_results[m] for m in _queue if m in _results]
        # One request covers the whole queue, so one failure costs every name in
        # it - worth saying out loud rather than leaving you to wonder why some
        # books were filed under their series and others were not.
        why = core.apply_ai_names(pending)
        if why and "not configured" not in why and "off" not in why:
            _queue_note = f"names left as they came - {why}"
            app.logger.warning("AI naming skipped for the queue: %s", why)

        while True:
            with _lock:
                if not _queue:
                    break
                md5 = _queue[0]
                result = _results.get(md5)

            if result is None:
                with _lock:
                    _queue.remove(md5)
                continue

            left = fast_left()
            already = core.existing_file(result, Path(_state["out_dir"]))
            if isinstance(left, int) and left <= 0 and not already                     and not _state["dev"]:
                # out of credits. Slow downloads need no allowance, so the run
                # carries on that way rather than stopping - much slower, and it
                # may want a captcha solved, so it says so plainly.
                if download_mode()[0] == "slow" and not slow_lib.available():
                    _queue_note = ("No fast credits left - the rest are "
                                   "downloading the slow way.")
                else:
                    _queue_note = ("Paused - no fast downloads left. The rest stay "
                                   "queued; they refill over about 18 hours.")
                    break

            job = _new_job(result)
            _run_job(job, result)
            if job.get("stop_queue"):
                break            # left in the queue, to try again later
            with _lock:
                if md5 in _queue:
                    _queue.remove(md5)
            save_queue()
    finally:
        _queue_running = False


DEV_NOTE = """\
PLACEHOLDER - not a real book.

Written by KoBookies with developer mode switched on. Nothing
was fetched from the archive and no fast-download credit was spent.

title:  {title}
author: {author}
md5:    {md5}
"""


def _dev_file(job: dict[str, Any], result: core.Result) -> Path:
    """
    Developer mode: write a stand-in file instead of downloading a real one.

    Named exactly as the real download would be, so naming, the duplicate
    check and the library upload can all be exercised without burning credits.
    """
    out = Path(_state["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    dest = out / core.target_name(result, {})
    stem, suffix, n = dest.stem, dest.suffix, 2
    while dest.exists():                       # never silently replace a real book
        dest = out / f"{stem} ({n}){suffix}"
        n += 1

    body = DEV_NOTE.format(title=result.title, author=result.author,
                           md5=result.md5).encode("utf-8")
    body += b"\n" + b"." * (64 * 1024 - len(body) - 1)   # bulk, so progress moves
    job["status"] = "downloading"
    job["total"] = len(body)
    started = time.monotonic()
    step = len(body) // 12
    with dest.open("wb") as fh:
        for at in range(0, len(body), step):
            fh.write(body[at:at + step])
            job["done"] = min(at + step, len(body))
            job["speed"] = job["done"] / max(time.monotonic() - started, 0.001) / 1048576
            time.sleep(0.06)                   # paced so the progress bar is visible
    return dest


def _set_queue_note(text: str) -> None:
    global _queue_note
    _queue_note = text


def _slow_fetch(job: dict[str, Any], result: core.Result) -> Path:
    """
    Fetch a book through the free mirrors, in a real browser window.

    Slower by a long way, and it may want a captcha solved - but it costs no
    credit and needs no account at all.
    """
    # before the semaphore, which nothing would release if this raised later
    core.ensure_open()
    job["mode"] = "slow"
    job["status"] = "downloading"
    started = time.monotonic()

    def say(text: str) -> None:
        job["note"] = text
        if text.startswith("waiting for you"):
            job["needs_you"] = True

    def progress(done: int, total: int) -> None:
        job["done"], job["total"] = done, total
        job["speed"] = done / max(time.monotonic() - started, 0.001) / 1048576

    # one browser window at a time: two at once is unusable, and the second
    # click should say it is waiting rather than look like nothing happened
    if not _slow_turn.acquire(blocking=False):
        job["note"] = "waiting for the download before it to finish"
        _slow_turn.acquire()
    job["note"] = ""

    downloader = slow_lib.SlowDownloader(
        _state["domain"], SLOW_PROFILE,
        on_status=say, should_cancel=lambda: bool(job.get("cancel")))
    try:
        return downloader.fetch(result.md5, Path(_state["out_dir"]),
                                core.target_name(result, {}), progress)
    finally:
        _slow_turn.release()
        job["needs_you"] = False
        job["note"] = ""


def _run_job(job: dict[str, Any], result: core.Result,
             force: bool = False) -> None:
    session = None if _state["dev"] else ensure_session()
    try:
        # naming first, because it decides the filename the duplicate check
        # looks for. Done here rather than in the route so the book shows up in
        # the panel immediately instead of after the AI has answered.
        if not result.nice_name and not _state["dev"]:
            job["note"] = "tidying the name"
            why = core.apply_ai_names([result])
            job["note"] = ""
            # never costs the download, but it should not be invisible either:
            # a book that misses this keeps its raw name and is filed under the
            # author rather than its series
            if why and "not configured" not in why and "off" not in why:
                job["ai_why"] = why
                app.logger.warning("AI naming skipped for %s: %s",
                                   result.md5[:8], why)
        dest = _state["dest"]
        if not force:
            # a fast download is a scarce credit; do not spend one on a book we
            # already have wherever it was headed
            if dest in ("computer", "both"):
                found = core.existing_file(result, Path(_state["out_dir"]))
                if found and dest == "computer":
                    job.update(status="skipped", path=str(found),
                               error="already in your folder")
                    return
            if dest in ("library", "both"):
                there = in_library(result)
                if there and dest == "library":
                    job.update(status="skipped", path=there,
                               error="already in your library")
                    return
                if there and dest == "both" and core.existing_file(
                        result, Path(_state["out_dir"])):
                    job.update(status="skipped", path=there,
                               error="already in your folder and library")
                    return
        if _state["dev"]:
            path = _dev_file(job, result)
            job["path"] = str(path)
            _finish_job(job, result, path, dest, quota=False)
            return

        mode, why = download_mode()
        if mode == "slow":
            job["why_slow"] = why
            path = _slow_fetch(job, result)
            job["path"] = str(path)
            _finish_job(job, result, path, dest, quota=False)
            return

        data = core.fast_download(
            session, _state["domain"], result.md5, _state["key"], TIMEOUT
        )
        info = data.get("account_fast_download_info")
        if isinstance(info, dict) and info.get("downloads_left") is not None:
            # a snapshot from this one call; the account page is authoritative
            _state["quota"] = {
                "left": info.get("downloads_left"),
                "per_period": info.get("downloads_per_day"),
                "used": None, "hours": 18,
            }

        url = data.get("download_url")
        if not url:
            raise RuntimeError(data.get("error") or "no download_url returned")

        job["status"] = "downloading"

        def progress(done: int, total: int, speed: float) -> None:
            job["done"], job["total"], job["speed"] = done, total, speed

        path = core.download(
            session, url, result, Path(_state["out_dir"]),
            TIMEOUT, overwrite=False, on_progress=progress,
        )
        job["path"] = str(path)
        _finish_job(job, result, path, dest)
    except slow_lib.RateLimited as exc:
        # the rest of a run would only walk into the same wall, and this book
        # never got its chance - so the run stops and the list is kept intact
        job.update(status="error", error=str(exc), stop_queue=True)
        _set_queue_note(str(exc))
    except Exception as exc:  # surfaced in the UI, not swallowed
        if job.get("cancel"):
            job.update(status="skipped", error="cancelled")
        else:
            job.update(status="error", error=str(exc))


def _finish_job(job: dict[str, Any], result: core.Result, path: Path,
                dest: str, quota: bool = True) -> None:
    """Upload to the library if that is where it was headed, then close the job."""
    # before the library upload, which may delete the local copy afterwards
    send_to_calibre(job, result, path)
    send_to_kobo(job, result, path)
    if dest in ("library", "both"):
        job["status"] = "uploading"
        folders, filename = core.library_path(result)
        client = dbx()
        if client is None:
            raise RuntimeError("Dropbox is not connected")
        here = ""
        for folder in folders:                   # /Author, then /Author/Series
            here += "/" + folder
            client.ensure_folder(here)

        def up(sent: int, of: int) -> None:
            job["done"], job["total"] = sent, of

        job["library"] = client.upload(path, f"{here}/{filename}", up)
        remember_in_library(job["library"], path.stat().st_size if path.is_file() else 0)
        if dest == "library":
            # asked for the library only - the local copy was just transport
            try:
                path.unlink()
                job["path"] = ""
            except OSError:
                pass
    if not job["total"]:
        job["total"] = job["done"]
    job["status"] = "done"  # set last, so a poll never sees done with no size
    if quota:
        refresh_quota()      # the account page now reflects this download


@app.post("/api/jobs/retry")
def api_job_retry():
    """Run a failed (or skipped) job again, resuming any partial file."""
    job_id = str((request.get_json(silent=True) or {}).get("id") or "")
    with _lock:
        job = _jobs.get(job_id)
        result = _results.get(job["md5"]) if job else None
    if job is None or (result is None and not job.get("from_library")):
        return jsonify({"error": "unknown job"}), 404
    if job["status"] in ("linking", "downloading", "uploading"):
        return jsonify({"error": "that one is still going"}), 409

    job.update(error="", done=0, total=0, speed=0.0, path="")
    if job.get("from_library"):
        job["status"] = "downloading"
        threading.Thread(target=_run_library_job, args=(job, job["library"]),
                         daemon=True).start()
        return jsonify({"job": dict(job)})

    job["status"] = "linking"
    threading.Thread(target=_run_job, args=(job, result), kwargs={"force": True},
                     daemon=True).start()
    return jsonify({"job": dict(job)})


@app.get("/api/jobs")
def api_jobs():
    with _lock:
        jobs = [dict(job) for job in _jobs.values()]
    return jsonify({"jobs": jobs, "quota": _state["quota"],
                    "batch": batch_payload(), **queue_payload_full()})


@app.post("/api/jobs/clear")
def api_jobs_clear():
    with _lock:
        for jid in [j for j, v in _jobs.items()
                    if v["status"] in ("done", "error", "skipped")]:
            del _jobs[jid]
    return jsonify({"ok": True})


def raise_explorer_window(folder: Path, wait_s: float = 4.0) -> bool:
    """
    Bring the Explorer window for `folder` to the front.

    Windows refuses SetForegroundWindow from a process that isn't already in
    the foreground - the window opens but only blinks in the taskbar, which is
    exactly what happens here because the foreground app is the browser, not
    this server. The way round it is the documented pair: briefly drop the
    foreground lock timeout, and attach to the current foreground thread's
    input queue so we count as "the same" thread for the call.

    Best effort - returns whether the window ended up in front.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return False

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    wanted = (folder.name or str(folder)).lower()

    def find() -> int:
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls, 64)
            if cls.value not in ("CabinetWClass", "ExploreWClass"):
                return True                      # not an Explorer folder window
            title = ctypes.create_unicode_buffer(260)
            user32.GetWindowTextW(hwnd, title, 260)
            if title.value.lower() == wanted or wanted in title.value.lower():
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(visit, 0)
        return found[0] if found else 0

    deadline = time.monotonic() + wait_s
    hwnd = find()
    while not hwnd and time.monotonic() < deadline:
        time.sleep(0.15)                          # Explorer takes a moment to appear
        hwnd = find()
    if not hwnd:
        return False

    SPI_GET, SPI_SET, SPIF_SEND = 0x2000, 0x2001, 0x0002
    saved = wintypes.DWORD()
    user32.SystemParametersInfoW(SPI_GET, 0, ctypes.byref(saved), 0)
    user32.SystemParametersInfoW(SPI_SET, 0, ctypes.c_void_p(0), SPIF_SEND)

    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None)
    our_thread = kernel32.GetCurrentThreadId()
    attached = bool(user32.AttachThreadInput(fg_thread, our_thread, True))
    try:
        user32.ShowWindow(hwnd, 9)                # SW_RESTORE, in case minimised
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(fg_thread, our_thread, False)
        user32.SystemParametersInfoW(
            SPI_SET, 0, ctypes.c_void_p(saved.value), SPIF_SEND)

    # the switch is not instant - checking the instant after asking reports a
    # failure for a window that arrives a moment later
    for _ in range(15):
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.02)
    return False


@app.post("/api/reveal")
def api_reveal():
    """Open the output folder in Explorer / Finder / the desktop file manager."""
    target = Path(_state["out_dir"]).resolve()
    if not target.is_dir():
        return jsonify({"error": "folder does not exist yet"}), 404
    try:
        if sys.platform == "win32":
            os.startfile(target)  # noqa: S606 - local, fixed path
            raise_explorer_window(target)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except OSError as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def free_port(host: str, preferred: int) -> int:
    """Use the preferred port, or any free one if something already has it -
    otherwise launching the app twice just crashes with a stack trace."""
    for candidate in (preferred, 0):
        with socket.socket() as sock:
            try:
                sock.bind((host if host != "0.0.0.0" else "", candidate))
                return sock.getsockname()[1]
            except OSError:
                continue
    return preferred


def wait_for_server(host: str, port: int, timeout: float = 15.0) -> bool:
    """
    Block until Flask is actually listening.

    The app window paints whatever the URL gives it the instant it opens, and a
    window whose first frame is a connection error looks like a broken program.
    A browser can be pointed at a port that is not up yet and reloaded; this
    cannot, so it waits.
    """
    target = "127.0.0.1" if host in ("", "0.0.0.0") else host
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.25)
            if sock.connect_ex((target, port)) == 0:
                return True
        time.sleep(0.05)
    return False


def has_console() -> bool:
    """
    Whether anything printed here can actually be read.

    Not the same question as whether sys.stdout exists: a windowed PyInstaller
    build hands out a sink that accepts writes and discards them, so checking
    the stream tells you nothing. Ask Windows whether it gave this process a
    console at all.
    """
    if sys.stdout is None or sys.stderr is None:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            return bool(ctypes.windll.kernel32.GetConsoleWindow())
        except Exception:
            pass
    return True


def setup_console(diag: bool = False) -> None:
    """
    Give the app somewhere to print, whatever it was launched from.

    A windowed build has no console, so every print() in this file evaporates -
    the worst thing that can happen the one time a download fails and someone
    needs to know why. Those builds get app.log next to the .exe instead. A
    console, when there is one, is kept unbuffered and utf-8 so the background
    login result arrives when it happens rather than at exit. Only frozen builds
    are ever redirected: running from source means someone is watching a
    terminal, even when they have piped it somewhere.
    """
    if not getattr(sys, "frozen", False) or has_console():
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except (AttributeError, ValueError):
                pass
        # whatever is printed or logged - tracebacks included - has any secret
        # blanked on the way out
        if sys.stdout is not None:
            sys.stdout = secret_store.RedactingStream(sys.stdout)
        if sys.stderr is not None:
            sys.stderr = secret_store.RedactingStream(sys.stderr)
        return

    set_log_sink(diag)


def keeps_files() -> bool:
    """Would output end up in a file? Only a windowed build has no terminal."""
    return bool(getattr(sys, "frozen", False)) and not has_console()


def set_log_sink(diag: bool) -> None:
    """
    Point a windowed build's output at app.log, or at nothing.

    No log by default: what the app does is nobody's record to keep. app.log
    exists only while the diagnostic log is switched on - to report a bug - and
    switching it off deletes it. Secrets are blanked either way (secret_store).
    A terminal is left alone: it is watched, not kept.
    """
    _log["on"] = bool(diag)
    if not keeps_files():
        return
    old = _log["sink"]
    try:
        if diag:
            # start fresh once the log gets unwieldy - nobody reads the first
            # megabyte, and this is the only thing that ever trims it
            mode = "w" if LOG_PATH.is_file() and LOG_PATH.stat().st_size > 1_000_000 else "a"
            sink = open(LOG_PATH, mode, encoding="utf-8", errors="replace", buffering=1)
        else:
            sink = open(os.devnull, "w", encoding="utf-8")
    except OSError:
        return
    # both, unconditionally - whatever they pointed at before was the sink that
    # swallowed everything, so there is nothing worth keeping
    sys.stdout = sys.stderr = secret_store.RedactingStream(sink)
    _log["sink"] = sink
    if old is not None:
        try:
            old.close()
        except OSError:
            pass
    if diag:
        print(f"\n=== diagnostic log, started {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
    else:
        LOG_PATH.unlink(missing_ok=True)       # a log from before is not kept either


def busy_work() -> str:
    """What is still running, phrased for a dialog - empty when nothing is."""
    with _lock:
        jobs = sum(1 for j in _jobs.values()
                   if j["status"] not in ("done", "error", "skipped"))
    parts = []
    if jobs:
        parts.append(f"{jobs} download{'s' if jobs != 1 else ''}")
    if _sync["running"]:
        parts.append("a KOReader sync")
    if _batch["running"]:
        parts.append("a batch search")
    return " and ".join(parts)


def confirm_quit() -> bool:
    """Closing the window kills the server with it, so check first."""
    busy = busy_work()
    if not busy:
        return True
    return desktop_lib.confirm(
        "Quit?", f"{busy} still running.\n\nClosing now stops it. Quit anyway?")


def _startup_login() -> None:
    print("  logging in...")
    ensure_session(force_login=True)
    print("  login: ok" if _state["logged_in"]
          else f"  login FAILED - {_state['login_error']}")


def main() -> int:
    p = argparse.ArgumentParser(description="Local web UI for core.")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default: localhost only)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--domain", help="override the site domain")
    p.add_argument("--key", help="override the secret key (visible to other programs "
                                 "while it runs - prefer Settings)")
    p.add_argument("--out", help="download directory (default: your Downloads folder)")
    p.add_argument("--browser", action="store_true",
                   help="use your web browser instead of the app window")
    p.add_argument("--no-browser", action="store_true",
                   help="just serve - open no window and no browser")
    p.add_argument("--debug", action="store_true")
    p.add_argument("--version", action="version", version=f"KoBookies {__version__}")
    p.add_argument("--pick-folder", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--pick-files", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--initial", default="", help=argparse.SUPPRESS)
    args = p.parse_args()

    # child process spawned by pick_folder() / pick_files(). It writes to fd 1
    # directly: the parent reads that pipe, but a windowed build leaves
    # sys.stdout as None, and the answer must survive either way
    if args.pick_folder or args.pick_files:
        answer = ask_directory(args.initial) if args.pick_folder else ask_files(args.initial)
        os.write(1, answer.encode("utf-8", "replace"))
        return 0

    # read before anything prints, so a windowed build knows whether to log
    setup_console(diag=bool(core.load_config().get("diag_log")))
    bootstrap_state(args)

    port = free_port(args.host, args.port)
    if port != args.port:
        print(f"  (port {args.port} was busy, using {port} instead)")
    _guard["hosts"] = local_guard.allowed_hosts(args.host, port)

    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{port}"
    print(f"KoBookies {__version__}  ->  {url}")
    if core.SOURCE_CLOSED:
        print("  Anna's Archive has shut down: search and downloads are off")
    else:
        print(f"  domain: {_state['domain']}   key: {'set' if _state['key'] else 'NOT SET'}")
    print(f"  saving to: {Path(_state['out_dir']).resolve()}")
    if args.host != "127.0.0.1":
        print("  ! bound to a non-local address - your secret key is reachable "
              "from the network")

    # log in straight away when a key is already configured, on a background
    # thread so a slow or unreachable site cannot hold up the server starting
    if core.SOURCE_CLOSED:
        pass
    elif _state["key"]:
        threading.Thread(target=_startup_login, daemon=True).start()
    else:
        print("  no key configured - set one in the Settings panel")
    if _state["update_check"]:
        threading.Thread(target=run_update_check, daemon=True).start()

    def serve() -> None:
        app.run(host=args.host, port=port, debug=args.debug, use_reloader=False)

    if desktop_lib.available() and not args.browser and not args.no_browser:
        # the GUI toolkit needs the main thread, so the server gives it up. The
        # thread is a daemon: closing the window ends the process, exactly as
        # closing the console window used to
        server = threading.Thread(target=serve, daemon=True)
        server.start()
        if not wait_for_server(args.host, port):
            print("  ! server did not start in time")
        try:
            desktop_lib.run(url, on_closing=confirm_quit, debug=args.debug)
            return 0
        except Exception as exc:
            # no WebView2 runtime, no display, a toolkit that will not load -
            # none of it is worth failing over when a browser is right there
            print(f"  ! could not open the app window ({exc}) - using your browser")
            webbrowser.open(url)
            print("\nKeep this window open while you use the app; "
                  "closing it stops the server.")
            server.join()
            return 0

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    print("\nKeep this window open while you use the app; closing it stops the server.")
    serve()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # a double-clicked .exe would otherwise vanish before the error is readable
        import traceback
        traceback.print_exc()
        if getattr(sys, "frozen", False):
            if sys.stdin is not None and sys.stdin.isatty():
                input("\nSomething went wrong. Press Enter to close...")
            else:
                # windowed build: no console to read, so put it on screen - and
                # point at the log only if there is one, since by default there
                # is not (see set_log_sink)
                more = (f"Details: {LOG_PATH}" if _log["on"] else
                        "For details, turn on the diagnostic log in Settings → "
                        "Privacy, then do the same thing again.")
                desktop_lib.alert("KoBookies", f"Something went wrong:\n\n"
                                  f"{secret_store.redact(exc)}\n\n{more}")
        raise
