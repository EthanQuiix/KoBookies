"""Anna's Archive is gone: nothing may reach it, whatever domain is set."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import annas_downloader as core  # noqa: E402

webapp = pytest.importorskip("webapp")

OWN = {"Host": "127.0.0.1:8765"}


class Tripwire:
    """A session that fails the test if anything at all is sent through it."""

    def __getattr__(self, name):
        def sent(*args, **kwargs):
            raise AssertionError(f"session.{name} was called: {args!r}")
        return sent


@pytest.fixture()
def client():
    webapp.app.config["TESTING"] = True
    return webapp.app.test_client()


def test_closed_by_default():
    assert core.SOURCE_CLOSED is True


@pytest.mark.parametrize("call", [
    lambda s: core.login(s, "annas-archive.pk", "secret-key", 5),
    lambda s: core.search(s, "look-alike.example", "dune", ext=None, lang=None,
                          content=None, sort=None, timeout=5),
    lambda s: core.account_quota(s, "annas-archive.pk", 5),
    lambda s: core.fetch_inline_info(s, "annas-archive.pk", "0" * 32, 5),
    lambda s: core.fast_download(s, "annas-archive.pk", "0" * 32, "secret-key", 5),
])
def test_nothing_is_sent(call):
    with pytest.raises(core.SourceClosed):
        call(Tripwire())


def test_counts_stay_quiet():
    rows = [core.Result(md5="0" * 32, title="t", author="a")]
    assert core.enrich_counts(Tripwire(), "annas-archive.pk", rows, 5) == rows
    assert rows[0].downloads is None


def test_closed_is_a_request_error():
    # every caller that already copes with a failed request copes with this
    assert issubclass(core.SourceClosed, core.requests.RequestException)
    assert webapp.friendly_error(core.SourceClosed()) == core.CLOSED_NOTICE


def test_command_line_refuses(capsys):
    assert core.main(["dune"]) == 1
    assert "shut down" in capsys.readouterr().err


@pytest.mark.parametrize("route", sorted(webapp.SOURCE_ROUTES))
def test_source_routes_are_gone(client, route):
    reply = client.post(route, json={"q": "dune"},
                        headers={**OWN, "X-KoBookies-Token": webapp._guard["token"]})
    assert reply.status_code == 410
    assert reply.get_json()["source_closed"] is True


def test_guard_still_comes_first(client):
    # a foreign page gets the refusal, not the notice
    reply = client.post("/api/search", json={"q": "dune"}, headers=OWN)
    assert reply.status_code == 403


def test_status_says_so(client):
    data = client.get("/api/status", headers=OWN).get_json()
    assert data["source_closed"] is True
    assert "shut down" in data["source_notice"]


def test_no_login_at_startup(monkeypatch):
    monkeypatch.setitem(webapp._state, "key", "secret-key")
    monkeypatch.setitem(webapp._state, "session", Tripwire())
    monkeypatch.setitem(webapp._state, "logged_in", False)
    webapp.ensure_session(force_login=True)
    assert webapp._state["logged_in"] is False


def test_slow_route_never_opens_a_browser(monkeypatch):
    def opened(*args, **kwargs):
        raise AssertionError("a browser was started")
    monkeypatch.setattr(webapp.slow_lib, "SlowDownloader", opened)
    with pytest.raises(core.SourceClosed):
        webapp._slow_fetch({}, core.Result(md5="0" * 32, title="t", author="a"))
    # and the one-browser-at-a-time turn was not left taken
    assert webapp._slow_turn.acquire(blocking=False)
    webapp._slow_turn.release()
