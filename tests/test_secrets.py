"""Secrets: encrypted on disk, migrated from plain text, never shown or logged."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import annas_downloader as core  # noqa: E402
import secret_store  # noqa: E402

SECRETS = {
    "key": "aa-secret-key-0123456789",
    "ai": {"enabled": True, "api_key": "AIzaFakeGeminiKey123456", "model": "m"},
    "dropbox": {"app_key": "dbxappkey123", "refresh_token": "dbx-refresh-token-xyz",
                "account": "me"},
    "koreader": {"host": "10.0.0.9", "password": "reader-pass-42"},
}
PLAINS = ["aa-secret-key-0123456789", "AIzaFakeGeminiKey123456", "dbxappkey123",
          "dbx-refresh-token-xyz", "reader-pass-42"]


@pytest.fixture()
def fake_dpapi(monkeypatch):
    """A reversible stand-in, so the tests run anywhere. Real DPAPI is below."""
    monkeypatch.setattr(secret_store, "available", lambda: True)
    monkeypatch.setattr(secret_store, "protect_bytes", lambda b: b"X" + b[::-1])

    def unprotect(b):
        if not b.startswith(b"X"):
            raise OSError("not ours")
        return b[1:][::-1]
    monkeypatch.setattr(secret_store, "unprotect_bytes", unprotect)
    secret_store.unreadable.clear()


@pytest.fixture()
def config_file(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(core, "CONFIG_PATH", path)
    return path


def test_nothing_readable_on_disk(fake_dpapi, config_file):
    core.save_config(json.loads(json.dumps(SECRETS)))
    text = config_file.read_text(encoding="utf-8")
    for plain in PLAINS:
        assert plain not in text
    assert text.count(secret_store.PREFIX) == 5
    # the rest is untouched and still readable
    assert '"host": "10.0.0.9"' in text and '"account": "me"' in text


def test_round_trip(fake_dpapi, config_file):
    core.save_config(json.loads(json.dumps(SECRETS)))
    assert core.load_config() == SECRETS


def test_plain_config_is_migrated_on_first_read(fake_dpapi, config_file):
    config_file.write_text(json.dumps(SECRETS), encoding="utf-8")
    assert core.load_config() == SECRETS
    text = config_file.read_text(encoding="utf-8")
    assert not any(plain in text for plain in PLAINS)


def test_old_kindle_section_is_covered(fake_dpapi, config_file):
    config_file.write_text(json.dumps({"kindle": {"password": "old-reader-pw"}}))
    core.load_config()
    assert "old-reader-pw" not in config_file.read_text(encoding="utf-8")


def test_unreadable_secret_is_dropped_and_reported(fake_dpapi, config_file):
    core.save_config(json.loads(json.dumps(SECRETS)))
    data = json.loads(config_file.read_text(encoding="utf-8"))
    data["key"] = secret_store.PREFIX + "Tm90T3Vycw=="        # another account's blob
    config_file.write_text(json.dumps(data))
    cfg = core.load_config()
    assert "key" not in cfg and cfg["ai"]["api_key"] == SECRETS["ai"]["api_key"]
    assert "key" in secret_store.unreadable


def test_without_dpapi_secrets_are_never_written(monkeypatch, config_file):
    monkeypatch.setattr(secret_store, "available", lambda: False)
    core.save_config(json.loads(json.dumps(SECRETS)))
    text = config_file.read_text(encoding="utf-8")
    assert not any(plain in text for plain in PLAINS)
    assert "key" not in json.loads(text)


def test_save_is_atomic(fake_dpapi, config_file):
    core.save_config({"domain": "x"})
    assert not config_file.with_name("config.json.tmp").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_real_dpapi_round_trip():
    blob = secret_store.protect("a-real-secret-value")
    assert blob.startswith(secret_store.PREFIX) and "a-real-secret-value" not in blob
    assert secret_store.unprotect(blob) == "a-real-secret-value"
    with pytest.raises(secret_store.SecretError):
        secret_store.unprotect(secret_store.PREFIX + "AAAA")


# --------------------------------------------------------------------------- #
# redaction
# --------------------------------------------------------------------------- #

def test_redacts_known_values_and_url_keys():
    secret_store.remember("some-long-secret-value")
    text = secret_store.redact(
        "HTTPSConnectionPool: Max retries exceeded with url: "
        "/dyn/api/fast_download.json?md5=abc&key=whatever-it-is (and some-long-secret-value)")
    assert "whatever-it-is" not in text and "some-long-secret-value" not in text
    assert "md5=abc" in text


def test_short_values_are_not_blanked_everywhere():
    secret_store.remember("root")
    assert secret_store.redact("/mnt/root/books") == "/mnt/root/books"


def test_bearer_tokens_are_redacted():
    assert "abcdefgh12345" not in secret_store.redact("Authorization: Bearer abcdefgh12345")


def test_redacting_stream():
    sink = io.StringIO()
    secret_store.remember("stream-secret-123")
    stream = secret_store.RedactingStream(sink)
    stream.write("token is stream-secret-123\n")
    stream.write(b"bytes too: stream-secret-123\n")
    assert sink.getvalue() == "token is ***\nbytes too: ***\n"
    assert not hasattr(stream, "buffer")          # no raw way around it


def test_fast_download_error_never_shows_the_key(monkeypatch):
    # the redaction itself, as it worked while the site was up
    monkeypatch.setattr(core, "SOURCE_CLOSED", False)
    class Boom:
        def get(self, url, params=None, timeout=None):
            import requests
            raise requests.ConnectionError(
                f"Max retries exceeded with url: {url}?md5=x&key={params['key']}")
    with pytest.raises(RuntimeError) as info:
        core.fast_download(Boom(), "example.org", "x", "the-account-key-999", 5)
    assert "the-account-key-999" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_web_responses_never_carry_a_secret(monkeypatch):
    webapp = pytest.importorskip("webapp")
    secret_store.remember("leaky-secret-value")

    with webapp.app.test_request_context("/api/status"):
        reply = webapp.harden_response(
            webapp.jsonify({"error": "failed with leaky-secret-value"}))
    assert "leaky-secret-value" not in reply.get_data(as_text=True)
    assert "***" in reply.get_data(as_text=True)


def test_secrets_from_before_the_rename_are_rewrapped(fake_dpapi, config_file, monkeypatch):
    # an old blob opens only with the legacy entropy; reading it re-encrypts it
    monkeypatch.setattr(secret_store, "legacy_unprotect_bytes",
                        [lambda b: b[1:] if b.startswith(b"L") else (_ for _ in ()).throw(OSError())])
    import base64
    old = secret_store.PREFIX + base64.b64encode(b"L" + b"pre-rename-secret").decode()
    config_file.write_text(json.dumps({"key": old}))
    assert core.load_config()["key"] == "pre-rename-secret"
    rewritten = json.loads(config_file.read_text())["key"]
    assert rewritten != old and secret_store.unprotect(rewritten) == "pre-rename-secret"
    assert not secret_store.legacy_opened
