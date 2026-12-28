"""
Is there a newer KoBookies?

Off unless switched on in Settings -> Privacy, or asked for with "Check now":
asking reveals your IP address to GitHub, and this app sends nothing anywhere
on its own. When it does ask, it asks only GitHub's public API, sends no cookie
and no identifier beyond a fixed User-Agent (GitHub refuses requests without
one), reads at most a small capped answer, and never downloads or runs
anything: it only says that a new version exists and links to its page.

Pre-releases count: every 0.x release is published as one, and GitHub's
"latest release" endpoint leaves those out, so the release list is read instead.
"""
from __future__ import annotations

import json
import re
from typing import Any

import requests

REPO = "EthanQuiix/KoBookies"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
USER_AGENT = "KoBookies-update-check"
TIMEOUT = (5, 10)
MAX_BYTES = 512 * 1024        # a page of release metadata is a few tens of KB

# "v1.2.3" or "1.2.3", nothing else: the tag ends up in a link on the page
TAG_RE = re.compile(r"^v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = TAG_RE.match((text or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def newest(releases: Any) -> tuple[tuple[int, int, int], str] | None:
    """The highest published version in GitHub's release list, with its tag."""
    best: tuple[tuple[int, int, int], str] | None = None
    if not isinstance(releases, list):
        return None
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = rel.get("tag_name")
        version = parse_version(tag) if isinstance(tag, str) else None
        if version and (best is None or version > best[0]):
            best = (version, tag)
    return best


def _read_capped(resp: requests.Response) -> bytes:
    data = b""
    for chunk in resp.iter_content(16384):
        data += chunk
        if len(data) > MAX_BYTES:
            raise ValueError("answer too large")
    return data


def check(current: str, session: requests.Session | None = None) -> dict[str, Any]:
    """
    Compare `current` with the newest release.

    Always returns a dict for the page: {"checked": True, "newer": bool,
    "latest": "x.y.z" or "", "url": release page or "", "error": "" or why}.
    The link is built here from a validated tag, never taken from the answer.
    """
    out: dict[str, Any] = {"checked": True, "newer": False, "latest": "",
                           "url": "", "error": ""}
    mine = parse_version(current)
    getter = session or requests.Session()
    try:
        with getter.get(RELEASES_API, params={"per_page": 20}, timeout=TIMEOUT,
                        stream=True, allow_redirects=False,
                        headers={"User-Agent": USER_AGENT,
                                 "Accept": "application/vnd.github+json"}) as resp:
            if resp.status_code == 404:
                out["error"] = ("no public release found - the repository may "
                                "still be private")
                return out
            if resp.status_code == 403:
                out["error"] = "GitHub is limiting requests right now - try later"
                return out
            resp.raise_for_status()
            releases = json.loads(_read_capped(resp).decode("utf-8"))
    except (requests.RequestException, ValueError) as exc:
        out["error"] = "could not reach GitHub" if isinstance(
            exc, requests.RequestException) else "unexpected answer from GitHub"
        return out
    finally:
        if session is None:
            getter.close()

    found = newest(releases)
    if found is None:
        out["error"] = "no release published yet"
        return out
    version, tag = found
    out["latest"] = ".".join(map(str, version))
    out["url"] = f"{RELEASES_PAGE}/tag/{tag}"
    out["newer"] = mine is not None and version > mine
    return out
