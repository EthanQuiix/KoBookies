"""The WiFi share, served for real on 127.0.0.1 (loopback allowed for tests only)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import share_lib  # noqa: E402


@pytest.fixture()
def share(tmp_path):
    book = tmp_path / "Dune.epub"
    book.write_bytes(b"PK-epub-bytes")
    pdf = tmp_path / "Scan é.pdf"
    pdf.write_bytes(b"%PDF")
    server = share_lib.ShareServer()
    info = server.start([share_lib.Book(book, book.name), share_lib.Book(pdf, pdf.name)],
                        minutes=1, host="127.0.0.1", port=0, allow_loopback=True)
    yield server, info
    server.stop()


def get(info, path, **kw):
    return requests.get(info.url + path, timeout=5, **kw)


def test_landing_page_asks_for_the_code(share):
    _server, info = share
    reply = get(info, "/")
    assert reply.status_code == 200 and "name='code'" in reply.text
    assert "Dune" not in reply.text                 # nothing without the code
    assert reply.headers["Cache-Control"] == "no-store"


def test_code_lists_books_and_download_works(share):
    server, info = share
    listing = get(info, f"/?code={info.code}")
    assert listing.status_code == 200 and "Dune.epub" in listing.text
    book = get(info, f"/b/{info.code}/0/Dune.epub")
    assert book.content == b"PK-epub-bytes"
    assert book.headers["Content-Type"] == "application/epub+zip"
    assert 'filename="Dune.epub"' in book.headers["Content-Disposition"]
    pdf = get(info, f"/b/{info.code}/1/x")
    assert "filename*=UTF-8''Scan%20%C3%A9.pdf" in pdf.headers["Content-Disposition"]
    assert server.status()["taken"] == ["Dune.epub", "Scan é.pdf"]


def test_wrong_code_is_refused_everywhere(share):
    _server, info = share
    wrong = "999999" if info.code != "999999" else "888888"
    listing = get(info, f"/?code={wrong}")
    assert listing.status_code == 403 and "Dune" not in listing.text
    assert get(info, f"/b/{wrong}/0/Dune.epub").status_code == 403


def test_ten_wrong_codes_end_the_share(share):
    server, info = share
    wrong = "123456" if info.code != "123456" else "654321"
    for _ in range(share_lib.MAX_WRONG):
        get(info, f"/?code={wrong}")
    status = server.status()
    assert not status["active"] and status["ended"] == "too many wrong codes"
    time.sleep(0.3)
    with pytest.raises(requests.ConnectionError):
        get(info, f"/?code={info.code}")


def test_expired_share_serves_nothing(share):
    server, info = share
    server._share.expires = time.time() - 1
    assert get(info, f"/b/{info.code}/0/Dune.epub").status_code == 410


def test_only_reads_and_only_listed_books(share):
    _server, info = share
    assert requests.post(info.url + f"/?code={info.code}", timeout=5).status_code == 405
    assert get(info, f"/b/{info.code}/7/x").status_code == 404
    assert get(info, f"/b/{info.code}/..%2F..%2Fconfig.json/x").status_code == 404


def test_only_private_network_clients():
    server = share_lib.ShareServer()
    assert server._allowed_client("192.168.1.42")
    assert server._allowed_client("10.0.0.7")
    assert not server._allowed_client("8.8.8.8")
    assert not server._allowed_client("127.0.0.1")       # unless a test allows it
    assert not server._allowed_client("not an address")


def test_stop_ends_it(share):
    server, info = share
    server.stop()
    assert server.status()["active"] is False and server.status()["code"] == ""


def test_through_the_app(monkeypatch, tmp_path):
    webapp = pytest.importorskip("webapp")
    book = tmp_path / "Book.epub"
    book.write_bytes(b"epub")

    class LocalShare(share_lib.ShareServer):
        def start(self, books, **_kw):
            return super().start(books, minutes=1, host="127.0.0.1", port=0,
                                 allow_loopback=True)
    monkeypatch.setattr(webapp, "_share", LocalShare())
    monkeypatch.setitem(webapp._state, "kobo", {"kepub": False})
    webapp._jobs["sj"] = {"status": "done", "path": str(book), "title": "t"}
    headers = {"Host": "127.0.0.1:8765", "X-KoBookies-Token": webapp._guard["token"]}
    client = webapp.app.test_client()
    try:
        st = client.post("/api/share/start", json={"source": "session"},
                         headers=headers).get_json()
        assert st["active"] and st["books"] == ["Book.epub"] and len(st["code"]) == 6
        assert requests.get(f"{st['url']}/b/{st['code']}/0/Book.epub", timeout=5).content == b"epub"
        assert client.post("/api/share/stop", headers=headers).get_json()["active"] is False
    finally:
        webapp._jobs.pop("sj", None)
        webapp._share.stop()


def test_large_book_is_streamed(tmp_path):
    big = tmp_path / "Big.pdf"
    big.write_bytes(b"x" * (3 * 1024 * 1024 + 7))          # several chunks, odd tail
    server = share_lib.ShareServer()
    info = server.start([share_lib.Book(big, big.name)], minutes=1, host="127.0.0.1",
                        port=0, allow_loopback=True)
    try:
        reply = get(info, f"/b/{info.code}/0/Big.pdf")
        assert reply.content == big.read_bytes()
        assert reply.headers["Content-Length"] == str(big.stat().st_size)
        head = requests.head(f"{info.url}/b/{info.code}/0/Big.pdf", timeout=5)
        assert head.status_code == 200 and head.content == b""
    finally:
        server.stop()
