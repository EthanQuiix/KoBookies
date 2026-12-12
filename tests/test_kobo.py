"""Kobo over USB, against a folder dressed up as a plugged-in Kobo."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import kobo_lib  # noqa: E402


@pytest.fixture()
def kobo(tmp_path):
    root = tmp_path / "KOBOeReader"
    (root / ".kobo").mkdir(parents=True)
    (root / ".kobo" / "version").write_text(
        "N1234567890,4.1.15,4.38.23038,4.1.15,4.1.15,00000000-0000-0000-0000-000000000393")
    (root / ".kobo" / "KoboReader.sqlite").write_text("the Kobo's own database")
    return kobo_lib.find_kobos([(root, "KOBOeReader"), (tmp_path, "OTHER")])[0]


@pytest.fixture()
def book(tmp_path):
    path = tmp_path / "Brandon Sanderson - Mistborn 04 - The Alloy of Law.epub"
    path.write_text("epub")
    return path


def test_finds_only_the_kobo(kobo, tmp_path):
    assert kobo.root.endswith("KOBOeReader")
    assert kobo.firmware == "4.38.23038" and kobo.free > 0
    assert kobo_lib.find_kobos([(tmp_path, "USB STICK")]) == []


def test_sends_into_author_and_series_folders(kobo, book):
    status, where = kobo_lib.send(book, kobo, ["Brandon Sanderson", "Mistborn"])
    assert status == "sent"
    dest = Path(kobo.root) / where
    assert dest.parts[-4:] == ("Shelfwright", "Brandon Sanderson", "Mistborn", book.name)
    assert dest.read_text() == "epub"
    assert not list(Path(kobo.root).rglob("*.part"))


def test_never_overwrites_and_never_touches_the_kobo_files(kobo, book):
    kobo_lib.send(book, kobo, [], folder="Books")
    book.write_text("a different file with the same name")
    status, where = kobo_lib.send(book, kobo, [], folder="Books")
    assert status == "already there"
    assert (Path(kobo.root) / where).read_text() == "epub"
    assert (Path(kobo.root) / ".kobo" / "KoboReader.sqlite").read_text() == "the Kobo's own database"


def test_refuses_what_a_kobo_cannot_open(kobo, tmp_path):
    odd = tmp_path / "x.djvu"
    odd.write_text("x")
    with pytest.raises(kobo_lib.KoboError, match="cannot open"):
        kobo_lib.send(odd, kobo)


def test_folder_cannot_escape_the_kobo(kobo, book):
    status, where = kobo_lib.send(book, kobo, ["..", ".."], folder="..")
    assert status == "sent"
    assert (Path(kobo.root) / where).resolve().is_relative_to(Path(kobo.root).resolve())


def test_unplugged_kobo(kobo, book):
    import shutil
    shutil.rmtree(Path(kobo.root) / ".kobo")
    with pytest.raises(kobo_lib.KoboError, match="not plugged in"):
        kobo_lib.send(book, kobo)


def test_kepub_conversion(kobo, book, tmp_path):
    exe = tmp_path / "kepubify.exe"
    exe.write_text("")
    calls = []

    def fake_kepubify(cmd, **kwargs):
        calls.append(cmd)
        out_dir, src = Path(cmd[cmd.index("-o") + 1]), Path(cmd[-1])
        (out_dir / (src.stem + "_converted.kepub.epub")).write_text("kepub")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    status, where = kobo_lib.send(book, kobo, [], kepubify=str(exe), runner=fake_kepubify)
    assert where.endswith("The Alloy of Law.kepub.epub")
    assert (Path(kobo.root) / where).read_text() == "kepub"
    assert calls[0][-2:] == ["--", str(book)]


def test_kepub_failure_says_so(kobo, book, tmp_path):
    exe = tmp_path / "kepubify.exe"
    exe.write_text("")

    def broken(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "error: invalid epub")
    with pytest.raises(kobo_lib.KoboError, match="invalid epub"):
        kobo_lib.send(book, kobo, [], kepubify=str(exe), runner=broken)


def test_pdf_is_never_converted(kobo, tmp_path):
    exe = tmp_path / "kepubify.exe"
    exe.write_text("")
    pdf = tmp_path / "Scan.pdf"
    pdf.write_text("pdf")
    status, where = kobo_lib.send(pdf, kobo, [], kepubify=str(exe),
                                  runner=lambda *a, **k: pytest.fail("converted a PDF"))
    assert where.endswith("Scan.pdf")


def test_only_kepubify_will_be_run(tmp_path):
    other = tmp_path / "evil.exe"
    other.write_text("")
    assert not kobo_lib.valid_kepubify(str(other))
    assert kobo_lib.find_kepubify(str(other)) == ""


# --------------------------------------------------------------------------- #
# through the app
# --------------------------------------------------------------------------- #

def test_send_route_and_auto_send(kobo, book, monkeypatch, tmp_path):
    webapp = pytest.importorskip("webapp")
    monkeypatch.setattr(webapp.kobo_lib, "find_kobos", lambda: [kobo])
    monkeypatch.setattr(webapp.core, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setitem(webapp._state, "kobo", {"auto": True, "folder": "Books"})
    monkeypatch.setitem(webapp._state, "dev", False)

    from annas_downloader import Result
    result = Result(md5="k" * 32, title="The Alloy of Law", author="Sanderson, Brandon")
    job = {"status": "downloading", "done": 1, "total": 1}
    webapp.send_to_kobo(job, result, book)
    assert job["kobo"].startswith("sent to the Kobo")
    assert (Path(kobo.root) / "Books" / "Brandon Sanderson" / book.name).is_file()

    webapp._jobs["kj"] = {"status": "done", "path": str(book), "md5": "", "title": "t"}
    try:
        reply = webapp.app.test_client().post(
            "/api/kobo/send", json={"id": "kj"},
            headers={"Host": "127.0.0.1:8765", "X-Shelfwright-Token": webapp._guard["token"]})
        assert reply.status_code == 200
        assert reply.get_json()["job"]["kobo"] in ("already on the Kobo",
                                                   "sent to the Kobo - eject it to see the book")
    finally:
        webapp._jobs.pop("kj", None)


def test_no_kobo_plugged_in_does_not_fail_the_download(book, monkeypatch):
    webapp = pytest.importorskip("webapp")
    monkeypatch.setattr(webapp.kobo_lib, "find_kobos", lambda: [])
    monkeypatch.setitem(webapp._state, "kobo", {"auto": True})
    monkeypatch.setitem(webapp._state, "dev", False)
    job = {"status": "downloading"}
    webapp.send_to_kobo(job, None, book)
    assert "No Kobo plugged in" in job["kobo"] and job["status"] == "downloading"


def test_folder_setting_refuses_escapes(monkeypatch, tmp_path):
    webapp = pytest.importorskip("webapp")
    monkeypatch.setattr(webapp.core, "CONFIG_PATH", tmp_path / "config.json")
    headers = {"Host": "127.0.0.1:8765", "X-Shelfwright-Token": webapp._guard["token"]}
    client = webapp.app.test_client()
    for bad in ("../x", ".kobo", "a/../../b"):
        assert client.post("/api/kobo/settings", json={"folder": bad},
                           headers=headers).status_code == 400
