#!/usr/bin/env python3
"""
Dropbox App Folder client - the cloud library backend.

Why Dropbox and not Google Drive: creating the app takes a minute instead of a
Google Cloud project, the App Folder scope needs no verification, and - unlike
Google's equivalent `drive.file` scope - the app can still see books you added
by hand through the Dropbox website. Everything lives under
`/Apps/<your app name>/`, and the app can touch nothing else in your account.

Auth is PKCE with no redirect URI: Dropbox shows the user a code to paste back.
That means no localhost server, no port to register, and no firewall trouble -
it works the same on any machine.

Set-up, once, by the person using the app:
  1. https://www.dropbox.com/developers/apps -> Create app
  2. "Scoped access" -> "App folder" -> give it a name
  3. Permissions tab: tick files.metadata.read, files.content.read,
     files.content.write -> Submit
  4. Settings tab: copy the "App key"
"""

from __future__ import annotations

import re

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

import requests

API = "https://api.dropboxapi.com"
CONTENT = "https://content.dropboxapi.com"

# Dropbox caps a one-shot upload at 150 MB; sessions handle anything larger.
# Audiobooks and scanned PDFs go well past this, so both paths are needed.
SIMPLE_LIMIT = 140 * 1024 * 1024
CHUNK = 8 * 1024 * 1024
TIMEOUT = 60
# uploads: 20 s to connect, then up to 5 min with no answer - long enough for a
# slow link, short enough that a dead connection cannot hang a download for ever
UPLOAD_TIMEOUT = (20, 300)


def local_name(remote_path: str) -> str:
    """
    The last part of a remote path, safe to use as a file name on this machine.

    Remote names come from another system with other rules: a backslash is an
    ordinary character on the reader or in Dropbox, but a folder separator on
    Windows, so "..\\..\\x.epub" would otherwise land outside the folder.
    """
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", remote_path.rsplit("/", 1)[-1])
    name = name.strip(" .")
    return name or "book"


class DropboxError(RuntimeError):
    """Anything that went wrong, phrased for a person rather than a log."""


# --------------------------------------------------------------------------- #
# authorisation (PKCE, no redirect)
# --------------------------------------------------------------------------- #

def auth_start(app_key: str) -> tuple[str, str]:
    """Return (url_to_open, verifier). The user approves and pastes back a code."""
    verifier = base64.urlsafe_b64encode(os.urandom(64)).decode().rstrip("=")[:128]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = "https://www.dropbox.com/oauth2/authorize?" + urlencode({
        "client_id": app_key,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "token_access_type": "offline",     # ask for a refresh token
    })
    return url, verifier


def auth_finish(app_key: str, code: str, verifier: str) -> str:
    """Swap the pasted code for a long-lived refresh token."""
    resp = requests.post(f"{API}/oauth2/token", timeout=TIMEOUT, data={
        "code": code.strip(),
        "grant_type": "authorization_code",
        "code_verifier": verifier,
        "client_id": app_key,
    })
    data = _json(resp)
    if resp.status_code != 200 or "refresh_token" not in data:
        raise DropboxError(_auth_reason(resp, data))
    return data["refresh_token"]


def _auth_reason(resp: requests.Response, data: dict[str, Any]) -> str:
    detail = (data.get("error_description") or data.get("error") or resp.text)[:200]
    if "code" in str(detail) and "invalid" in str(detail).lower():
        return ("Dropbox rejected that code. They are single use and expire "
                "quickly - start the connection again and paste a fresh one.")
    if "client_id" in str(detail):
        return "Dropbox did not recognise that App key. Check it in the app's Settings tab."
    return f"Dropbox refused the connection: {detail}"


def _json(resp: requests.Response) -> dict[str, Any]:
    try:
        return resp.json()
    except ValueError:
        return {}


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #

class Dropbox:
    """Talks to one App Folder. Paths are relative to it: '/Author/Book.epub'."""

    def __init__(self, app_key: str, refresh_token: str,
                 session: requests.Session | None = None):
        self.app_key = app_key
        self.refresh_token = refresh_token
        self.session = session or requests.Session()
        self._access = ""
        self._expires = 0.0

    # -- plumbing ---------------------------------------------------------- #

    def _token(self) -> str:
        """Access tokens are short lived; swap the refresh token for a new one."""
        if self._access and time.time() < self._expires - 60:
            return self._access
        resp = self.session.post(f"{API}/oauth2/token", timeout=TIMEOUT, data={
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.app_key,
        })
        data = _json(resp)
        if resp.status_code != 200 or "access_token" not in data:
            raise DropboxError(
                "Dropbox would not renew the connection - reconnect in Settings. "
                f"({(data.get('error_description') or resp.text)[:120]})")
        self._access = data["access_token"]
        self._expires = time.time() + int(data.get("expires_in") or 14400)
        return self._access

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}"}

    def _rpc(self, path: str, payload: Any = None) -> dict[str, Any]:
        resp = self.session.post(
            f"{API}/2/{path}",
            headers={**self._headers(), "Content-Type": "application/json"},
            data=json.dumps(payload if payload is not None else None),
            timeout=TIMEOUT,
        )
        return self._check(resp, path)

    def _check(self, resp: requests.Response, what: str) -> dict[str, Any]:
        if resp.status_code == 200:
            return _json(resp)
        data = _json(resp)
        summary = str(data.get("error_summary") or resp.text)[:200]
        if resp.status_code == 401:
            raise DropboxError("Dropbox rejected the connection - reconnect in Settings.")
        if resp.status_code == 429:
            raise DropboxError("Dropbox is rate limiting; try again in a moment.")
        if "insufficient_space" in summary:
            raise DropboxError("Your Dropbox is full.")
        if "insufficient_scope" in summary or "missing_scope" in summary:
            raise DropboxError(
                "The Dropbox app is missing permissions. In its Permissions tab tick "
                "files.metadata.read, files.content.read and files.content.write, "
                "submit, then reconnect here.")
        raise DropboxError(f"Dropbox refused {what}: {summary}")

    # -- reading ----------------------------------------------------------- #

    def account_name(self) -> str:
        """Cheap call that proves the connection works."""
        data = self._rpc("users/get_current_account")
        return (data.get("name") or {}).get("display_name") or "your Dropbox"

    def list_all(self, path: str = "") -> list[dict[str, Any]]:
        """Every file and folder in the library, following pagination."""
        out: list[dict[str, Any]] = []
        page = self._rpc("files/list_folder",
                         {"path": path, "recursive": True, "limit": 2000})
        while True:
            out.extend(page.get("entries", []))
            if not page.get("has_more"):
                return out
            page = self._rpc("files/list_folder/continue",
                             {"cursor": page["cursor"]})

    def download(self, path: str, out_dir: Path,
                 on_progress: Callable[[int, int], None] | None = None) -> Path:
        """
        Stream a library file back down to `out_dir`, returning where it landed.

        Costs nothing at the archive - the book is already yours - so unlike a
        fast download there is no reason to refuse when a copy is already here;
        the name is made unique instead.
        """
        resp = self.session.post(
            f"{CONTENT}/2/files/download",
            headers={**self._headers(), "Dropbox-API-Arg": _arg({"path": path})},
            stream=True, timeout=TIMEOUT)
        if resp.status_code != 200:
            self._check(resp, "the download")          # always raises

        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / local_name(path)
        stem, suffix, n = dest.stem, dest.suffix, 2
        while dest.exists():
            dest = out_dir / f"{stem} ({n}){suffix}"
            n += 1

        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        tmp = dest.parent / (dest.name + ".part")
        with tmp.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total or done)
        tmp.replace(dest)
        return dest

    # -- writing ----------------------------------------------------------- #

    def ensure_folder(self, path: str) -> None:
        """Create a folder, treating 'it already exists' as success."""
        try:
            self._rpc("files/create_folder_v2", {"path": path, "autorename": False})
        except DropboxError as exc:
            if "conflict" not in str(exc):
                raise

    def delete(self, path: str) -> None:
        self._rpc("files/delete_v2", {"path": path})

    def move(self, path: str, dest: str) -> str:
        """
        Move a book or folder, returning where it ended up.

        Dropbox does this server-side, so nothing is uploaded or downloaded no
        matter how big the file is. `autorename` means moving onto a name that
        already exists gets a numbered suffix rather than destroying either one.
        """
        data = self._rpc("files/move_v2", {
            "from_path": path, "to_path": dest,
            "autorename": True, "allow_ownership_transfer": False})
        return (data.get("metadata") or {}).get("path_display", dest)

    def upload(self, local: Path, dest: str,
               on_progress: Callable[[int, int], None] | None = None) -> str:
        """Upload a local file, returning the path it landed at."""
        size = local.stat().st_size
        if size <= SIMPLE_LIMIT:
            with local.open("rb") as fh:
                resp = self.session.post(
                    f"{CONTENT}/2/files/upload",
                    headers={**self._headers(),
                             "Content-Type": "application/octet-stream",
                             "Dropbox-API-Arg": _arg({"path": dest, "mode": "add",
                                                      "autorename": True, "mute": True})},
                    data=fh, timeout=UPLOAD_TIMEOUT,
                )
            if on_progress:
                on_progress(size, size)
            return self._check(resp, "the upload").get("path_display", dest)

        return self._upload_session(local, dest, size, on_progress)

    def _upload_session(self, local: Path, dest: str, size: int,
                        on_progress: Callable[[int, int], None] | None) -> str:
        sent = 0
        with local.open("rb") as fh:
            first = fh.read(CHUNK)
            resp = self.session.post(
                f"{CONTENT}/2/files/upload_session/start",
                headers={**self._headers(),
                         "Content-Type": "application/octet-stream",
                         "Dropbox-API-Arg": _arg({"close": False})},
                data=first, timeout=UPLOAD_TIMEOUT)
            session_id = self._check(resp, "the upload")["session_id"]
            sent += len(first)
            if on_progress:
                on_progress(sent, size)

            while True:
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                resp = self.session.post(
                    f"{CONTENT}/2/files/upload_session/append_v2",
                    headers={**self._headers(),
                             "Content-Type": "application/octet-stream",
                             "Dropbox-API-Arg": _arg({
                                 "cursor": {"session_id": session_id, "offset": sent},
                                 "close": False})},
                    data=chunk, timeout=UPLOAD_TIMEOUT)
                if resp.status_code != 200:
                    self._check(resp, "the upload")
                sent += len(chunk)
                if on_progress:
                    on_progress(sent, size)

        resp = self.session.post(
            f"{CONTENT}/2/files/upload_session/finish",
            headers={**self._headers(),
                     "Content-Type": "application/octet-stream",
                     "Dropbox-API-Arg": _arg({
                         "cursor": {"session_id": session_id, "offset": sent},
                         "commit": {"path": dest, "mode": "add",
                                    "autorename": True, "mute": True}})},
            data=b"", timeout=UPLOAD_TIMEOUT)
        return self._check(resp, "the upload").get("path_display", dest)


def _arg(value: Any) -> str:
    """
    Dropbox passes call arguments in an HTTP header, which may only carry ASCII.
    Author names are full of accents, so non-ASCII has to be \\u-escaped or the
    request dies with a header encoding error.
    """
    return json.dumps(value, ensure_ascii=True)
