"""The new-version check: GitHub's answer is never trusted as it comes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import update_check  # noqa: E402

requests = update_check.requests


class Reply:
    def __init__(self, status: int, body: bytes = b"[]"):
        self.status_code, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class Session:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def releases(*tags, draft=()):
    return json.dumps([{"tag_name": t, "draft": t in draft} for t in tags]).encode()


@pytest.mark.parametrize("text, expected", [
    ("v0.1.1", (0, 1, 1)), ("1.2.3", (1, 2, 3)), ("v10.0.0", (10, 0, 0)),
    ("v1.2", None), ("v1.2.3-beta", None), ("latest", None), ("", None),
    ("v1.2.3\"><script>", None),
])
def test_parse_version(text, expected):
    assert update_check.parse_version(text) == expected


def test_newer_prerelease_counts():
    s = Session(Reply(200, releases("v0.1.0", "v0.2.0", "v0.1.1")))
    out = update_check.check("0.1.1", s)
    assert out == {"checked": True, "newer": True, "latest": "0.2.0",
                   "url": "https://github.com/EthanQuiix/KoBookies/releases/tag/v0.2.0",
                   "error": ""}


def test_up_to_date():
    out = update_check.check("0.1.1", Session(Reply(200, releases("v0.1.0", "v0.1.1"))))
    assert out["newer"] is False and out["latest"] == "0.1.1" and not out["error"]


def test_drafts_and_odd_tags_ignored():
    body = releases("v9.9.9", "nightly", "v0.1.2\"onmouseover=x", "v0.1.0", draft=("v9.9.9",))
    out = update_check.check("0.1.0", Session(Reply(200, body)))
    assert out["latest"] == "0.1.0" and out["newer"] is False


def test_link_built_here_not_taken_from_answer():
    body = json.dumps([{"tag_name": "v1.0.0",
                        "html_url": "https://evil.example/download"}]).encode()
    out = update_check.check("0.1.0", Session(Reply(200, body)))
    assert out["url"].startswith("https://github.com/EthanQuiix/KoBookies/releases/tag/")


def test_asks_github_only_without_cookies_or_redirects():
    s = Session(Reply(200, releases("v0.1.0")))
    update_check.check("0.1.0", s)
    url, kwargs = s.calls[0]
    assert url == "https://api.github.com/repos/EthanQuiix/KoBookies/releases"
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["User-Agent"] == "KoBookies-update-check"
    assert "Cookie" not in kwargs["headers"]


@pytest.mark.parametrize("reply, needle", [
    (Reply(404), "private"),
    (Reply(403), "limiting"),
    (Reply(500), "could not reach"),
    (requests.ConnectionError("down"), "could not reach"),
    (Reply(200, b"not json"), "unexpected"),
    (Reply(200, b"[" + b" " * (update_check.MAX_BYTES + 10) + b"]"), "unexpected"),
    (Reply(200, b"[]"), "no release"),
    (Reply(200, b"{}"), "no release"),
])
def test_failures_are_one_line(reply, needle):
    out = update_check.check("0.1.0", Session(reply))
    assert out["checked"] is True and out["newer"] is False
    assert needle in out["error"]


webapp = pytest.importorskip("webapp")
OWN = {"Host": "127.0.0.1:8765"}


def test_routes_need_the_token():
    client = webapp.app.test_client()
    assert client.post("/api/update/check", json={}, headers=OWN).status_code == 403
    assert client.post("/api/update/settings", json={"on": True},
                       headers=OWN).status_code == 403


def test_off_by_default(monkeypatch, tmp_path):
    monkeypatch.setattr(webapp.core, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(webapp, "load_queue", lambda: None)
    args = type("A", (), {"domain": None, "key": None, "out": str(tmp_path)})()
    webapp.bootstrap_state(args)
    assert webapp._state["update_check"] is False
    assert webapp._state["show_tutorial"] is False   # nothing to walk through


def test_check_now_reports(monkeypatch):
    monkeypatch.setattr(webapp.update_check, "check",
                        lambda current: {"checked": True, "newer": True, "latest": "9.0.0",
                                         "url": "x", "error": ""})
    client = webapp.app.test_client()
    data = client.post("/api/update/check", json={},
                       headers={**OWN, "X-KoBookies-Token": webapp._guard["token"]}).get_json()
    assert data["update"]["latest"] == "9.0.0"
