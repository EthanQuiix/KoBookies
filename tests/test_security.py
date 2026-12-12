"""Tests for the security hardening: request guard, cover proxy, SSH pinning, names."""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import annas_downloader as core  # noqa: E402
import dropbox_lib  # noqa: E402
import koreader_lib  # noqa: E402
import local_guard  # noqa: E402

HOSTS = local_guard.allowed_hosts("127.0.0.1", 8765)
TOKEN = "s3cret-token"


def check(method="GET", **headers):
    headers.setdefault("Host", "127.0.0.1:8765")
    return local_guard.check_request(method, headers, HOSTS, TOKEN)


# --------------------------------------------------------------------------- #
# request guard
# --------------------------------------------------------------------------- #

class TestRequestGuard:
    def test_own_page_get_is_allowed(self):
        assert check("GET", **{"Sec-Fetch-Site": "same-origin"}) is None

    def test_own_page_post_with_token_is_allowed(self):
        assert check("POST", Origin="http://127.0.0.1:8765",
                     **{"X-Shelfwright-Token": TOKEN}) is None

    def test_localhost_name_is_allowed(self):
        assert check("GET", Host="localhost:8765") is None

    def test_post_without_token_is_refused(self):
        assert check("POST") == "missing or wrong request token"

    def test_post_with_wrong_token_is_refused(self):
        assert check("POST", **{"X-Shelfwright-Token": "guess"}) is not None

    def test_rebinding_host_is_refused(self):
        assert check("GET", Host="evil.example:8765") == "unexpected Host header"

    def test_wrong_port_is_refused(self):
        assert check("GET", Host="127.0.0.1:9999") == "unexpected Host header"

    def test_cross_site_is_refused_even_for_get(self):
        assert check("GET", **{"Sec-Fetch-Site": "cross-site"}) == "cross-site request"

    def test_foreign_origin_is_refused(self):
        assert check("POST", Origin="https://evil.example",
                     **{"X-Shelfwright-Token": TOKEN}) == "unexpected Origin"

    def test_null_origin_is_refused(self):
        assert check("POST", Origin="null",
                     **{"X-Shelfwright-Token": TOKEN}) == "unexpected Origin"

    def test_typed_address_counts_as_same_site(self):
        assert check("GET", **{"Sec-Fetch-Site": "none"}) is None

    def test_non_local_bind_adds_that_name(self):
        hosts = local_guard.allowed_hosts("192.168.1.20", 8765)
        assert "192.168.1.20:8765" in hosts and "127.0.0.1:8765" in hosts
        assert "0.0.0.0:8765" not in local_guard.allowed_hosts("0.0.0.0", 8765)


# --------------------------------------------------------------------------- #
# cover proxy URLs
# --------------------------------------------------------------------------- #

def resolver(*addrs):
    def resolve(host, port, proto=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, proto, "", (a, port)) for a in addrs]
    return resolve


class TestPublicHttpsUrl:
    @pytest.mark.parametrize("addr", ["127.0.0.1", "10.0.0.5", "192.168.1.1",
                                      "172.16.0.1", "169.254.169.254", "0.0.0.0",
                                      "::1", "fe80::1", "::ffff:127.0.0.1"])
    def test_private_addresses_are_refused(self, addr):
        assert not local_guard.public_https_url("https://x.example/c.jpg", resolver(addr))

    def test_public_address_is_allowed(self):
        assert local_guard.public_https_url("https://x.example/c.jpg",
                                            resolver("93.184.216.34"))

    def test_one_private_answer_is_enough_to_refuse(self):
        assert not local_guard.public_https_url(
            "https://x.example/c.jpg", resolver("93.184.216.34", "10.0.0.1"))

    @pytest.mark.parametrize("url", ["http://x.example/c.jpg", "file:///c:/x",
                                     "https://user:pw@x.example/c.jpg", "https:///c.jpg"])
    def test_bad_urls_are_refused(self, url):
        assert not local_guard.public_https_url(url, resolver("93.184.216.34"))

    def test_unresolvable_is_refused(self):
        def fail(*_a, **_k):
            raise socket.gaierror("nope")
        assert not local_guard.public_https_url("https://x.example/c.jpg", fail)


# --------------------------------------------------------------------------- #
# SSH host key pinning
# --------------------------------------------------------------------------- #

class FakeKey:
    def __init__(self, raw: bytes):
        self.raw = raw

    def asbytes(self) -> bytes:
        return self.raw


class TestPinnedHostKey:
    def test_first_key_is_trusted_and_recorded(self):
        policy = koreader_lib.PinnedHostKey("")
        policy.missing_host_key(None, "reader", FakeKey(b"a"))
        assert policy.seen == koreader_lib.fingerprint(FakeKey(b"a"))

    def test_same_key_passes(self):
        known = koreader_lib.fingerprint(FakeKey(b"a"))
        koreader_lib.PinnedHostKey(known).missing_host_key(None, "reader", FakeKey(b"a"))

    def test_changed_key_is_refused_before_login(self):
        known = koreader_lib.fingerprint(FakeKey(b"a"))
        with pytest.raises(koreader_lib.KOReaderError):
            koreader_lib.PinnedHostKey(known).missing_host_key(None, "reader",
                                                               FakeKey(b"b"))

    def test_no_password_reaches_an_impostor(self):
        """The policy is consulted by paramiko before auth; prove it is installed."""
        paramiko = pytest.importorskip("paramiko")
        installed = {}

        class Recorder(paramiko.SSHClient):
            def set_missing_host_key_policy(self, policy):
                installed["policy"] = policy
                super().set_missing_host_key_policy(policy)

            def connect(self, **kwargs):
                installed["policy"].missing_host_key(self, kwargs["hostname"],
                                                     FakeKey(b"impostor"))
                installed["auth"] = True          # never reached

        known = koreader_lib.fingerprint(FakeKey(b"real"))
        reader = koreader_lib.KOReader("10.0.0.9", password="pw", known_fingerprint=known)
        original = koreader_lib.paramiko.SSHClient
        koreader_lib.paramiko.SSHClient = Recorder
        try:
            with pytest.raises(koreader_lib.KOReaderError):
                reader._connect()
        finally:
            koreader_lib.paramiko.SSHClient = original
        assert isinstance(installed["policy"], koreader_lib.PinnedHostKey)
        assert "auth" not in installed


# --------------------------------------------------------------------------- #
# file names
# --------------------------------------------------------------------------- #

class TestNames:
    @pytest.mark.parametrize("name", ["CON.epub", "nul", "com1.pdf", "LPT9", "Aux .txt"])
    def test_windows_device_names_are_defused(self, name):
        assert core.sanitize(name).startswith("_")

    @pytest.mark.parametrize("name", ["Conan.epub", "Console Wars.epub", "Null Set"])
    def test_ordinary_names_are_left_alone(self, name):
        assert core.sanitize(name) == name

    @pytest.mark.parametrize("ext,want", [("epub", "epub"), (".PDF", "pdf"),
                                          ("epub/../../x", "bin"), ("", "bin"),
                                          ("averyverylongext", "bin")])
    def test_extensions(self, ext, want):
        assert core.safe_ext(ext) == want

    @pytest.mark.parametrize("mod", [dropbox_lib, koreader_lib])
    def test_remote_backslashes_cannot_escape(self, mod):
        name = mod.local_name("/Author/..\\..\\evil.epub")
        assert "\\" not in name and "/" not in name
        assert mod.local_name("/Author/") == "book"
