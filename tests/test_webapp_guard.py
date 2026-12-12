"""The guard as Flask actually runs it. Only refusals are exercised for routes
that change things, so the tests never touch config.json or queue.json."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

webapp = pytest.importorskip("webapp")

OWN = {"Host": "127.0.0.1:8765"}


@pytest.fixture()
def client():
    webapp.app.config["TESTING"] = True
    return webapp.app.test_client()


def test_status_from_own_host(client):
    reply = client.get("/api/status", headers=OWN)
    assert reply.status_code == 200
    assert reply.headers["X-Frame-Options"] == "DENY"


def test_page_carries_the_token(client):
    reply = client.get("/", headers=OWN)
    assert reply.status_code == 200
    assert webapp._guard["token"] in reply.get_data(as_text=True)


def test_rebinding_host_cannot_read_status(client):
    assert client.get("/api/status", headers={"Host": "evil.example:8765"}).status_code == 403


@pytest.mark.parametrize("route", ["/api/logout", "/api/dropbox/disconnect",
                                   "/api/koreader/forget", "/api/queue/clear",
                                   "/api/settings", "/api/library/delete"])
def test_state_changes_need_the_token(client, route):
    reply = client.post(route, headers=OWN, data="x", content_type="text/plain")
    assert reply.status_code == 403
    reply = client.post(route, headers={**OWN, "X-Shelfwright-Token": "wrong"}, json={})
    assert reply.status_code == 403


def test_cross_site_image_cannot_use_cover_proxy(client):
    reply = client.get("/api/cover?u=https://example.com/a.jpg",
                       headers={**OWN, "Sec-Fetch-Site": "cross-site"})
    assert reply.status_code == 403


def test_cover_proxy_refuses_local_network(client, monkeypatch):
    called = []
    monkeypatch.setattr(webapp.core.requests, "get",
                        lambda *a, **k: called.append(a) or pytest.fail("fetched"))
    reply = client.get("/api/cover?u=https://127.0.0.1/a.jpg", headers=OWN)
    assert reply.status_code == 502 and not called
