"""No logs by default, an opt-in diagnostic log, and erasing every trace."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

webapp = pytest.importorskip("webapp")
core = webapp.core


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """Every file the app keeps, redirected into a temp folder."""
    paths = {
        "QUEUE_PATH": tmp_path / "queue.json",
        "GOODREADS_MAP": tmp_path / "goodreads.json",
        "SLOW_PROFILE": tmp_path / "browser-profile",
        "GOODREADS_PROFILE": tmp_path / "goodreads-profile",
        "LOG_PATH": tmp_path / "app.log",
    }
    for attr, path in paths.items():
        monkeypatch.setattr(webapp, attr, path)
    monkeypatch.setattr(core, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(webapp, "_log", {"on": False, "sink": None})
    # stdout/stderr are swapped by set_log_sink; put them back afterwards
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    return paths


def post(path, body=None):
    client = webapp.app.test_client()
    return client.post(path, json=body or {}, headers={
        "Host": "127.0.0.1:8765", "X-Shelfwright-Token": webapp._guard["token"]})


def test_request_lines_are_not_logged():
    assert logging.getLogger("werkzeug").level == logging.ERROR


def test_windowed_build_writes_nothing_by_default(home, monkeypatch):
    monkeypatch.setattr(webapp, "keeps_files", lambda: True)
    home["LOG_PATH"].write_text("an old log from before")
    webapp.set_log_sink(False)
    print("this goes nowhere")
    assert not home["LOG_PATH"].exists()          # the old one is gone too
    webapp._log["sink"].close()


def test_diagnostic_log_on_then_off(home, monkeypatch):
    monkeypatch.setattr(webapp, "keeps_files", lambda: True)
    webapp.set_log_sink(True)
    webapp.secret_store.remember("diag-secret-value")
    print("something happened with diag-secret-value")
    sys.stdout.flush()
    text = home["LOG_PATH"].read_text(encoding="utf-8")
    assert "something happened" in text and "diag-secret-value" not in text
    webapp.set_log_sink(False)
    assert not home["LOG_PATH"].exists()
    webapp._log["sink"].close()


def test_log_switch_route(home):
    home["LOG_PATH"].write_text("x")
    reply = post("/api/privacy/log", {"on": False})
    assert reply.status_code == 200 and reply.get_json()["diag_log"] is False
    assert not home["LOG_PATH"].exists()
    assert post("/api/privacy/log", {"on": True}).get_json()["diag_log"] is True
    post("/api/privacy/log", {"on": False})


def test_wipe_erases_traces_and_keeps_the_rest(home, tmp_path):
    home["QUEUE_PATH"].write_text("[]")
    home["GOODREADS_MAP"].write_text("{}")
    for profile in ("SLOW_PROFILE", "GOODREADS_PROFILE"):
        (home[profile] / "Default").mkdir(parents=True)
        (home[profile] / "Default" / "History").write_text("visited pages")
    home["LOG_PATH"].write_text("old log")
    (tmp_path / "config.json").write_text('{"domain": "x"}')
    book = tmp_path / "A Book.epub"
    book.write_text("epub")
    webapp._jobs["j1"] = {"status": "done", "title": "t"}
    webapp._queue.append("abc")

    reply = post("/api/privacy/wipe")
    assert reply.status_code == 200, reply.get_json()
    assert reply.get_json()["left"] == []
    for path in home.values():
        assert not path.exists(), path
    assert not webapp._jobs and not webapp._queue
    assert (tmp_path / "config.json").is_file() and book.is_file()


def test_wipe_waits_for_running_downloads(home):
    webapp._jobs["j2"] = {"status": "downloading", "title": "t"}
    try:
        reply = post("/api/privacy/wipe")
        assert reply.status_code == 409
    finally:
        webapp._jobs.pop("j2", None)


def test_wipe_needs_the_token(home):
    client = webapp.app.test_client()
    reply = client.post("/api/privacy/wipe", headers={"Host": "127.0.0.1:8765"})
    assert reply.status_code == 403
