"""calibre_lib, with calibredb replaced by a recorder - no Calibre needed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import calibre_lib  # noqa: E402


@pytest.fixture()
def setup(tmp_path):
    exe = tmp_path / "Calibre2" / "calibredb.exe"
    exe.parent.mkdir()
    exe.write_text("")
    lib = tmp_path / "Calibre Library"
    lib.mkdir()
    (lib / "metadata.db").write_text("")
    book = tmp_path / "Brandon Sanderson - Mistborn 04 - The Alloy of Law.epub"
    book.write_text("epub")
    return exe, lib, book


def runner(code=0, stdout="", stderr=""):
    calls = []

    def run(cmd, **kwargs):
        assert kwargs["env"]["CALIBRE_OVERRIDE_LANG"] == "en"
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, code, stdout, stderr)
    run.calls = calls
    return run


FIELDS = {"title": "The Alloy of Law", "author": "Brandon Sanderson",
          "series": "Mistborn", "series_index": "04", "language": "en"}


def test_add_passes_metadata_and_tag(setup):
    exe, lib, book = setup
    run = runner(stdout="Added book ids: 42\n")
    added = calibre_lib.add_book(str(exe), str(lib), book, FIELDS, runner=run)
    assert added.status == "added" and added.book_id == 42
    cmd = run.calls[0]
    assert cmd[:4] == [str(exe), "add", "--library-path", str(lib)]
    assert cmd[cmd.index("--series-index") + 1] == "4"
    assert cmd[cmd.index("--tags") + 1] == "Shelfwright"
    assert cmd[cmd.index("--languages") + 1] == "en"
    assert cmd[-2:] == ["--", str(book)]


def test_half_volume_number(setup):
    exe, lib, book = setup
    cmd = calibre_lib.add_command(str(exe), str(lib), book,
                                  {**FIELDS, "series_index": "03.5"})
    assert cmd[cmd.index("--series-index") + 1] == "3.5"


def test_odd_fields_are_left_out(setup):
    exe, lib, book = setup
    cmd = calibre_lib.add_command(str(exe), str(lib), book,
                                  {"title": "X", "series_index": "4", "language": "English"},
                                  tag="")
    assert "--series-index" not in cmd and "--languages" not in cmd and "--tags" not in cmd


def test_duplicate_is_reported_not_replaced(setup):
    exe, lib, book = setup
    run = runner(stdout="The following books were not added as they already exist "
                        "in the database (see --duplicates option):\n  The Alloy of Law")
    added = calibre_lib.add_book(str(exe), str(lib), book, FIELDS, runner=run)
    assert added.status == "duplicate"
    assert "--duplicates" not in run.calls[0] and "--automerge" not in run.calls[0]


def test_open_calibre_falls_back_to_auto_add(setup, tmp_path):
    exe, lib, book = setup
    auto = tmp_path / "auto"
    auto.mkdir()
    (auto / book.name).write_text("someone else's")
    run = runner(code=1, stderr="Another calibre program such as calibre-server or the "
                                "main calibre program is running.")
    added = calibre_lib.add_book(str(exe), str(lib), book, FIELDS,
                                 auto_add=str(auto), runner=run)
    assert added.status == "auto-add"
    assert (auto / book.name).read_text() == "someone else's"     # never overwritten
    assert (auto / f"{book.stem} (2){book.suffix}").read_text() == "epub"
    assert book.is_file()                                          # copied, not moved
    assert not list(auto.glob("*.part"))


def test_open_calibre_without_auto_add_says_why(setup):
    exe, lib, book = setup
    run = runner(code=1, stderr="Another calibre program ... is running.")
    with pytest.raises(calibre_lib.CalibreError, match="Calibre is open"):
        calibre_lib.add_book(str(exe), str(lib), book, FIELDS, runner=run)


def test_not_a_library(setup, tmp_path):
    exe, _lib, book = setup
    with pytest.raises(calibre_lib.CalibreError, match="metadata.db"):
        calibre_lib.add_book(str(exe), str(tmp_path), book, FIELDS, runner=runner())


def test_only_calibredb_will_be_run(tmp_path):
    other = tmp_path / "evil.exe"
    other.write_text("")
    assert not calibre_lib.valid_exe(str(other))
    assert calibre_lib.find_calibredb(str(other)) == ""
    with pytest.raises(calibre_lib.CalibreError):
        calibre_lib.add_book(str(other), str(tmp_path), other, FIELDS, runner=runner())


def test_detects_library_from_calibre_settings(setup, tmp_path, monkeypatch):
    _exe, lib, _book = setup
    conf = tmp_path / "conf"
    conf.mkdir()
    import json
    (conf / "global.py.json").write_text(json.dumps({"library_path": str(lib)}))
    (conf / "gui.json").write_text(json.dumps({"auto_add_path": str(tmp_path)}))
    monkeypatch.setenv("CALIBRE_CONFIG_DIRECTORY", str(conf))
    assert calibre_lib.default_library() == str(lib)
    assert calibre_lib.default_auto_add() == str(tmp_path)


def test_webapp_fields_prefer_ai_names():
    webapp = pytest.importorskip("webapp")
    from annas_downloader import Result
    r = Result(md5="a" * 32, title="Alloy of law_ a mistborn novel", author="Sanderson, Brandon",
               languages=["en-US"],
               ai_meta={"author": "Brandon Sanderson", "series": "Mistborn",
                        "series_index": "04", "title": "The Alloy of Law"})
    f = webapp.calibre_fields(r)
    assert f == {"title": "The Alloy of Law", "author": "Brandon Sanderson",
                 "series": "Mistborn", "series_index": "04", "language": "en"}
    plain = webapp.calibre_fields(Result(md5="b" * 32, title="Dune", author="Herbert, Frank"))
    assert plain["author"] == "Frank Herbert" and plain["series"] == ""
