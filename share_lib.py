"""
Send books over WiFi to an e-reader's web browser - a Kobo's, typically.

A Kobo has a simple web browser (More -> Beta features -> Web browser) and,
like send-to-Kobo web services, it adds an EPUB it downloads to its library.
So for a few minutes this serves a tiny page on the local network: open its
address on the reader, type the code, tap a book.

It is a separate, deliberately small server, never the app itself, which only
ever listens on 127.0.0.1:

- it listens on this computer's local-network address only, and answers only
  devices on a private network;
- it serves only the books chosen for this share, read-only, nothing else;
- a fresh 6-digit code is needed for everything, and ten wrong codes end the
  share;
- it switches itself off after a few minutes, and it logs nothing.
"""

from __future__ import annotations

import hmac
import html
import ipaddress
import logging
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

DEFAULT_PORT = 8790
DEFAULT_MINUTES = 15
MAX_WRONG = 10
TYPES = {
    "epub": "application/epub+zip", "pdf": "application/pdf",
    "mobi": "application/x-mobipocket-ebook", "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar", "txt": "text/plain; charset=utf-8",
    "rtf": "application/rtf", "html": "text/html; charset=utf-8",
}


class ShareError(RuntimeError):
    pass


def lan_address() -> str:
    """
    This computer's address on the local network.

    Connecting a UDP socket sends nothing; it only makes the system pick the
    interface it would route through, whose address is the one to give out.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("10.254.254.254", 1))
            addr = sock.getsockname()[0]
        except OSError:
            addr = ""
    if not addr or not ipaddress.ip_address(addr).is_private or addr.startswith("127."):
        raise ShareError("This computer does not seem to be on a home or office "
                         "network. Connect it to the same WiFi as the reader.")
    return addr


@dataclass
class Book:
    path: Path
    name: str            # file name as the reader will save it

    @property
    def kind(self) -> str:
        return TYPES.get(self.name.lower().rsplit(".", 1)[-1], "application/octet-stream")


@dataclass
class Share:
    books: list[Book]
    code: str
    host: str
    port: int
    expires: float
    wrong: int = 0
    taken: list[str] = field(default_factory=list)
    ended: str = ""           # why it stopped, once it has

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


def _page(title: str, body: str) -> bytes:
    # kept to what an e-reader's old, slow browser renders well: no scripts,
    # no styles it cannot do, big targets for a finger on e-ink
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:sans-serif;font-size:1.3em;margin:1em}"
        "a{display:block;padding:.8em .4em;border-bottom:1px solid #999;color:#000}"
        "input{font-size:1.4em;width:7em}button{font-size:1.3em}</style>"
        f"</head><body>{body}</body></html>"
    ).encode("utf-8")


def _chunks(handle: Any, size: int = 256 * 1024) -> Any:
    """Yield a file in pieces, closing it however the response ends."""
    try:
        while chunk := handle.read(size):
            yield chunk
    finally:
        handle.close()


class ShareServer:
    """One share at a time; start() and stop() from any thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._share: Share | None = None
        self._server: Any = None
        self._timer: threading.Timer | None = None
        self._allow_loopback = False
        # no record of who fetched what: only real errors
        logging.getLogger("werkzeug").setLevel(logging.ERROR)

    # -- control ----------------------------------------------------------- #

    def start(self, books: list[Book], minutes: int = DEFAULT_MINUTES,
              host: str | None = None, port: int = DEFAULT_PORT,
              allow_loopback: bool = False) -> Share:
        from werkzeug.serving import make_server
        if not books:
            raise ShareError("There is no book to share.")
        self.stop()
        host = host or lan_address()
        server = None
        for candidate in (port, 0):
            try:
                server = make_server(host, candidate, self._wsgi, threaded=True)
                break
            except OSError:
                continue
        if server is None:
            raise ShareError("Could not open a port to share from.")
        self._allow_loopback = allow_loopback
        share = Share(books=books, code=f"{secrets.randbelow(10**6):06d}", host=host,
                      port=server.server_port, expires=time.time() + minutes * 60)
        with self._lock:
            self._share, self._server = share, server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._timer = threading.Timer(minutes * 60, self.stop, kwargs={"why": "time is up"})
        self._timer.daemon = True
        self._timer.start()
        return share

    def stop(self, why: str = "stopped") -> None:
        with self._lock:
            server, share = self._server, self._share
            self._server = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if share is not None and not share.ended:
            share.ended = why
        if server is not None:
            # shutdown() waits for serve_forever to return; from a request
            # thread that would deadlock, so it always runs on its own thread
            threading.Thread(target=lambda: (server.shutdown(), server.server_close()),
                             daemon=True).start()

    def status(self) -> dict[str, Any]:
        share = self._share
        if share is None:
            return {"active": False}
        active = self._server is not None and not share.ended
        return {
            "active": active, "url": share.url, "code": share.code if active else "",
            "seconds_left": max(0, int(share.expires - time.time())) if active else 0,
            "books": [b.name for b in share.books], "taken": list(share.taken),
            "ended": share.ended,
        }

    # -- serving ------------------------------------------------------------ #

    def _allowed_client(self, addr: str) -> bool:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if ip.is_loopback:
            return self._allow_loopback
        return ip.is_private and not ip.is_multicast

    def _wsgi(self, environ: dict[str, Any], start_response: Any) -> list[bytes]:
        share = self._share
        headers = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                   ("Referrer-Policy", "no-referrer")]

        def reply(status: str, body: bytes, kind: str = "text/html; charset=utf-8",
                  extra: list[tuple[str, str]] | None = None) -> list[bytes]:
            start_response(status, headers + [("Content-Type", kind),
                                              ("Content-Length", str(len(body)))]
                           + (extra or []))
            return [body] if environ.get("REQUEST_METHOD") != "HEAD" else [b""]

        if share is None or share.ended or time.time() > share.expires:
            return reply("410 Gone", _page("Finished", "<p>This share has ended.</p>"))
        if environ.get("REQUEST_METHOD") not in ("GET", "HEAD"):
            return reply("405 Method Not Allowed", b"", "text/plain")
        if not self._allowed_client(environ.get("REMOTE_ADDR", "")):
            return reply("403 Forbidden", b"", "text/plain")

        path = environ.get("PATH_INFO", "/")
        query = parse_qs(environ.get("QUERY_STRING", ""))
        parts = [p for p in path.split("/") if p]

        if parts and parts[0] == "b" and len(parts) >= 3:
            code, index = parts[1], parts[2]
        else:
            code, index = (query.get("code") or [""])[0].strip(), ""

        if not code:
            return reply("200 OK", _page("Books", (
                "<p>Type the code shown on the computer:</p>"
                "<form method='get' action='/'><input name='code' inputmode='numeric' "
                "autocomplete='off' maxlength='6'> <button>Open</button></form>")))

        if not hmac.compare_digest(code.encode(), share.code.encode()):
            with self._lock:
                share.wrong += 1
                too_many = share.wrong >= MAX_WRONG
            if too_many:
                self.stop(why="too many wrong codes")
                return reply("403 Forbidden", _page("Finished",
                             "<p>Too many wrong codes - this share has ended.</p>"))
            return reply("403 Forbidden", _page("Wrong code", (
                "<p>That code is not right.</p><p><a href='/'>Try again</a></p>")))

        if not index:
            items = "".join(
                f"<a href='/b/{share.code}/{i}/{quote(b.name)}'>{html.escape(b.name)}</a>"
                for i, b in enumerate(share.books))
            return reply("200 OK", _page("Books", (
                f"<p>Tap a book to add it to this reader:</p>{items}")))

        if not index.isdigit() or int(index) >= len(share.books):
            return reply("404 Not Found", _page("Not found", "<p>No such book.</p>"))
        book = share.books[int(index)]
        try:
            handle = open(book.path, "rb")       # noqa: SIM115 - closed by _chunks
            size = book.path.stat().st_size
        except OSError:
            return reply("404 Not Found", _page("Not found",
                         "<p>That book is no longer on the computer.</p>"))
        ascii_name = book.name.encode("ascii", "replace").decode().replace('"', "'")
        if book.name not in share.taken:
            share.taken.append(book.name)
        start_response("200 OK", headers + [
            ("Content-Type", book.kind), ("Content-Length", str(size)),
            ("Content-Disposition",
             f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(book.name)}")])
        if environ.get("REQUEST_METHOD") == "HEAD":
            handle.close()
            return [b""]
        # streamed in pieces: a 100 MB PDF should not sit whole in memory,
        # once per reader that asks for it
        return _chunks(handle)
