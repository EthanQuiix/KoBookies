#!/usr/bin/env python3
"""
KoBookies - find a file on Anna's Archive and fetch it through the fast-download API.

Flow:
  1. log in at https://<domain>/account/ with your secret key (POST field "key")
  2. GET https://<domain>/search?q=<query>
  3. parse the result rows (title, md5, downloads, extension, ...)
  4. show the first N results, pick one
  5. GET https://<domain>/dyn/api/fast_download.json?md5=<md5>&key=<key>
  6. download the returned URL to disk

Usage:
  python annas_downloader.py "mistborn final empire"
  python annas_downloader.py "mistborn" --ext epub --lang en,it --first
  python annas_downloader.py "mistborn" --pick 3 --out ./books
  python annas_downloader.py --configure
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Callable, Iterable

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    sys.exit("Missing dependencies. Run:  python -m pip install -r requirements.txt")

import secret_store


def app_dir() -> Path:
    """
    Where the app keeps config.json and its default downloads folder.

    Frozen builds unpack the code into a temp folder that is wiped on exit, so
    when running as an .exe this has to be the folder holding the .exe instead.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = app_dir()
CONFIG_PATH = APP_DIR / "config.json"


def default_download_dir() -> Path:
    """
    A "downloads" folder inside the app's own folder.

    The app keeps everything it owns together - config.json, the queue, the log -
    so books belong there too: the whole folder can then be copied to another
    computer with the library and the settings intact. It also means a fresh
    install never scatters files into a Downloads folder shared with everything
    else on the machine.

    Only the default. Settings points anywhere you like, and whatever is saved
    in config.json wins over this.
    """
    return APP_DIR / "downloads"


DEFAULT_DOMAIN = "annas-archive.pk"

# Anna's Archive went offline on 16 December 2026 and its team expects it to stay
# down. Its domains can now be bought by anyone, and a look-alike site is already
# selling fake memberships, so whatever domain is set, nothing is sent there:
# no search, no login, no key. Every function below that would reach the site
# checks this first.
SOURCE_CLOSED = True
CLOSED_NOTICE = (
    "Anna's Archive shut down on 16 December 2026, so search and downloads are "
    "off. KoBookies no longer contacts it, whatever domain is set. Beware of "
    "look-alike sites selling memberships: do not enter your key anywhere.")


class SourceClosed(requests.RequestException):
    """The site is gone; the request was never made.

    A RequestException so that every caller already handling a failed request
    reports this one the same way instead of crashing on it."""

    def __init__(self) -> None:
        super().__init__(CLOSED_NOTICE)


def ensure_open() -> None:
    """Raise SourceClosed before anything is sent to the old site."""
    if SOURCE_CLOSED:
        raise SourceClosed()


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)

MD5_HREF_RE = re.compile(r"^/md5/([0-9a-fA-F]{32})$")
SIZE_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:B|KB|MB|GB|TB)$", re.I)
YEAR_RE = re.compile(r"^(1[0-9]{3}|20[0-9]{2})$")
LANG_RE = re.compile(r"\[([a-z]{2,3}(?:-[A-Za-z]+)?)\]")
DIGITS_RE = re.compile(r"[\d,\.]+")

KNOWN_EXTS = {
    "epub", "pdf", "mobi", "azw3", "azw", "djvu", "djv", "cbz", "cbr", "fb2",
    "fb2.zip", "txt", "rtf", "doc", "docx", "lit", "chm", "zip", "rar", "7z",
    "mp3", "m4a", "m4b", "flac", "opus", "aax", "html", "htm", "md",
}


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def load_config() -> dict[str, str]:
    """
    The settings, with their secrets decrypted - in memory only.

    A config.json written before secrets were encrypted is rewritten encrypted
    the first time it is read, so no secret stays readable on disk.
    """
    if not CONFIG_PATH.is_file():
        return {}
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"! could not read {CONFIG_PATH.name}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(raw, dict):
        return {}
    cfg = secret_store.decrypt_config(raw)
    legacy = bool(secret_store.legacy_opened)
    if (secret_store.has_plaintext(raw) or legacy) and secret_store.available():
        save_config(cfg)
        secret_store.legacy_opened.clear()
        print(f"  secrets in {CONFIG_PATH.name} are "
              + ("re-encrypted for this version" if legacy else "now encrypted"))
    return cfg


def save_config(cfg: dict[str, str]) -> None:
    """Write the settings with every secret encrypted (see secret_store)."""
    text = json.dumps(secret_store.encrypt_config(cfg), indent=2)
    # written beside and swapped in, so a crash mid-write cannot leave half a file
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:  # best effort on Windows; harmless if it fails
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONFIG_PATH)
    print(f"saved {CONFIG_PATH}")


def resolve_settings(args: argparse.Namespace) -> tuple[str, str]:
    """Return (domain, key). Precedence: CLI flag > env var > config.json > prompt."""
    cfg = load_config()

    domain = args.domain or os.environ.get("AA_DOMAIN") or cfg.get("domain") or DEFAULT_DOMAIN
    domain = domain.strip().rstrip("/")
    domain = re.sub(r"^https?://", "", domain)

    key = args.key or os.environ.get("AA_KEY") or cfg.get("key") or ""
    key = key.strip()
    if not key:
        key = getpass.getpass("Anna's Archive secret key: ").strip()
    if not key:
        sys.exit("No secret key given.")

    return domain, key


def configure() -> None:
    cfg = load_config()
    domain = input(f"Domain [{cfg.get('domain', DEFAULT_DOMAIN)}]: ").strip()
    key = getpass.getpass("Secret key (leave blank to keep current): ").strip()
    if domain:
        cfg["domain"] = re.sub(r"^https?://", "", domain).rstrip("/")
    cfg.setdefault("domain", DEFAULT_DOMAIN)
    if key:
        cfg["key"] = key
    save_config(cfg)


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
    return s


def login(session: requests.Session, domain: str, key: str, timeout: int) -> bool:
    """POST the secret key to /account/ and keep the session cookie."""
    secret_store.remember(key)
    ensure_open()
    url = f"https://{domain}/account/"
    resp = session.post(
        url,
        data={"key": key},
        headers={"Referer": url},
        timeout=timeout,
        allow_redirects=True,
    )
    resp.raise_for_status()

    has_session_cookie = any("account" in c.lower() for c in session.cookies.keys())
    still_showing_form = 'name="key"' in resp.text
    return has_session_cookie and not still_showing_form


def filter_values(value: str | Iterable[str] | None) -> list[str]:
    """
    One filter value, several, or none - all normalised to a list.

    Anna's Archive takes its ext and lang filters as repeated parameters
    (`?ext=epub&ext=pdf`), which is how "EPUB or PDF" is asked for, so every
    caller hands these around as lists. A plain string still works, and is
    split on commas so the command line can take `--lang en,it` too.
    """
    if not value:
        return []
    items = value.split(",") if isinstance(value, str) else list(value)
    out: list[str] = []
    for item in items:
        item = str(item).strip()
        if item and item not in out:
            out.append(item)
    return out


def search_params(
    query: str,
    *,
    ext: str | Iterable[str] | None = None,
    lang: str | Iterable[str] | None = None,
    content: str | None = None,
    sort: str | None = None,
) -> list[tuple[str, str]]:
    """The query string for one search, in the order the site writes it."""
    params: list[tuple[str, str]] = [("q", query)]
    for one in filter_values(ext):
        params.append(("ext", one.lower().lstrip(".")))
    for one in filter_values(lang):
        params.append(("lang", one.lower()))
    if content:
        params.append(("content", content))
    if sort:
        params.append(("sort", sort))
    return params


def search(
    session: requests.Session,
    domain: str,
    query: str,
    *,
    ext: str | Iterable[str] | None,
    lang: str | Iterable[str] | None,
    content: str | None,
    sort: str | None,
    timeout: int,
) -> str:
    ensure_open()
    params = search_params(query, ext=ext, lang=lang, content=content, sort=sort)
    resp = session.get(f"https://{domain}/search", params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.text


QUOTA_RE = re.compile(
    r"fast\s+downloads?\s+used[^<]*?\(last\s*(\d+)\s*hours?\)\s*:?\s*"
    r"<strong>\s*([\d,]+)\s*/\s*([\d,]+)\s*</strong>",
    re.I | re.S,
)


def account_quota(
    session: requests.Session, domain: str, timeout: int
) -> dict[str, int] | None:
    """
    Read the real fast-download quota off the account page.

    The number in fast_download.json is only a snapshot from whichever download
    last happened, so it goes stale the moment the window moves or a download
    happens elsewhere. The account page is the live figure - note it states
    downloads *used* over a rolling 18-hour window, not "left today", so both
    the arithmetic and the wording come from here.

    Returns None when not logged in or the page has changed shape.
    """
    ensure_open()
    resp = session.get(f"https://{domain}/account/", timeout=timeout)
    resp.raise_for_status()
    if 'name="key"' in resp.text:          # still the login form: not logged in
        return None

    match = QUOTA_RE.search(resp.text.replace("<!--", " ").replace("-->", " "))
    if not match:
        return None

    hours = int(match.group(1))
    used = int(match.group(2).replace(",", ""))
    total = int(match.group(3).replace(",", ""))
    return {"used": used, "per_period": total,
            "left": max(total - used, 0), "hours": hours}


INLINE_INFO_FIELDS = {
    "downloads": "downloads_total",
    "stars": "great_quality_count",
    "lists": "lists_count",
    "issues": "reports_count",
    "comments": "comments_count",
}


def fetch_inline_info(
    session: requests.Session, domain: str, md5: str, timeout: int
) -> dict[str, Any]:
    """
    Counters for one record.

    The search page does NOT include these numbers in its HTML - it ships a
    script that fetches them per record and injects them into the row, so
    scraping the page alone can only ever come back empty. This is the same
    call the page makes; the odd Accept header is what the site keys its CDN
    cache on.
    """
    ensure_open()
    resp = session.get(
        f"https://{domain}/dyn/md5/inline_info/{md5}",
        headers={"Accept": "text/css"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def enrich_counts(
    session: requests.Session,
    domain: str,
    results: list["Result"],
    timeout: int,
    workers: int = 8,
) -> list["Result"]:
    """Fill in each result's counters, in parallel. Best effort: a failed
    lookup leaves that record's counts as-is rather than failing the search."""
    if not results:
        return results

    def one(res: "Result") -> None:
        try:
            data = fetch_inline_info(session, domain, res.md5, timeout)
        except (requests.RequestException, ValueError):
            return
        for attr, key in INLINE_INFO_FIELDS.items():
            value = data.get(key)
            if isinstance(value, int):
                setattr(res, attr, value)

    with ThreadPoolExecutor(max_workers=min(workers, len(results))) as pool:
        list(pool.map(one, results))
    return results


def fast_download(
    session: requests.Session, domain: str, md5: str, key: str, timeout: int
) -> dict[str, Any]:
    secret_store.remember(key)
    ensure_open()
    try:
        resp = session.get(
            f"https://{domain}/dyn/api/fast_download.json",
            params={"md5": md5, "key": key},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        # the API takes the key in the URL, and requests puts the URL in its
        # error text - which ends up on screen and in app.log. Re-raised with
        # the key blanked, and without the original attached, so a traceback
        # cannot print it either.
        raise RuntimeError(
            f"fast download request failed: {secret_store.redact(exc)}") from None
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(
            f"fast_download.json returned non-JSON (HTTP {resp.status_code}): "
            f"{resp.text[:300]!r}"
        ) from None
    return data


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

@dataclass
class Result:
    md5: str
    title: str = ""
    author: str = ""
    publisher: str = ""
    filename: str = ""
    language: str = ""
    languages: list[str] = field(default_factory=list)
    ext: str = ""
    size: str = ""
    year: str = ""
    kind: str = ""
    source: str = ""
    downloads: int | None = None
    stars: int | None = None
    lists: int | None = None
    issues: int | None = None
    comments: int | None = None
    partial: bool = False
    nice_name: str = ""   # AI-cleaned "Author - Series - Title", when available
    # the same AI pass, split up: author / series / series_index / title. Kept
    # apart from `meta`, which is the archive's own raw metadata line.
    ai_meta: dict = field(default_factory=dict)
    meta: str = ""
    cover: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"/md5/{self.md5}"


def _uncomment(html: str) -> str:
    """
    Anna's Archive ships part of the result list inside HTML comments (they are
    un-commented client-side). Strip the comment delimiters so the rows become
    parseable, keeping document order intact.
    """
    return html.replace("<!--", " ").replace("-->", " ")


def _int_from(text: str | None) -> int | None:
    if not text:
        return None
    m = DIGITS_RE.search(text)
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", "").replace(".", ""))
    except ValueError:
        return None


def _has_class(node, needle: str) -> bool:
    classes = node.get("class") or []
    return needle in " ".join(classes if isinstance(classes, list) else [classes])


def _counter(row, titles: tuple[str, ...], icon: str) -> int | None:
    """
    Read one of the little badges (downloads / rating / lists / issues).

    Tries the tooltip first, then the icon class. The tooltip text is
    translated on non-English pages, the icon class never is - and the
    "Save" link reuses the bookmark icon, so icon matches that carry no
    number are skipped rather than trusted.
    """
    for title in titles:
        node = row.find("span", title=title)
        if node is not None:
            value = _int_from(node.get_text(" ", strip=True))
            if value is not None:
                return value

    for icon_span in row.find_all("span", class_=lambda c: c and icon in " ".join(
            c if isinstance(c, list) else [c])):
        if icon_span.parent is None:
            continue
        value = _int_from(icon_span.parent.get_text(" ", strip=True))
        if value is not None:
            return value
    return None


ROW_STOP_TAGS = {"body", "html", "main", "form", "table", "ul", "ol"}


def _row_for(anchor):
    """
    Widest ancestor of an /md5/ anchor that still describes only that record.

    Climbing stops as soon as an ancestor would also swallow a *different*
    /md5/ link, which finds the whole row without depending on Tailwind class
    names - those change every time the site is restyled, and a row that is
    cut short loses the badges at the bottom of the card.
    """
    own = anchor["href"].lower()
    node = anchor
    widest = anchor.parent or anchor

    for _ in range(10):
        parent = node.parent
        if parent is None or parent.name in ROW_STOP_TAGS:
            break
        if any(a["href"].lower() != own
               for a in parent.find_all("a", href=MD5_HREF_RE)):
            break
        node = widest = parent

    return widest


def _parse_meta_line(text: str, res: Result) -> None:
    res.meta = text
    parts = [p.strip() for p in text.split("·") if p.strip()]
    for part in parts:
        low = part.lower()
        # a record can be listed under several languages ("English [en] · French
        # [fr]"), so collect them all - keeping only the first makes a filtered
        # search look like it returned the wrong language
        if (m := LANG_RE.search(part)):
            code = m.group(1)
            if code not in res.languages:
                res.languages.append(code)
            continue
        if not res.ext and low.lstrip(".") in KNOWN_EXTS:
            res.ext = low.lstrip(".")
            continue
        if not res.size and SIZE_RE.match(part):
            res.size = part.replace(" ", "")
            continue
        if not res.year and YEAR_RE.match(part):
            res.year = part
            continue
        if part.startswith("\U0001f680") or part.startswith("/"):  # rocket = source list
            res.source = part.lstrip("\U0001f680").strip()
            continue
        if not res.kind and any(w in low for w in ("book", "comic", "magazine",
                                                   "article", "journal", "standard",
                                                   "audiobook", "musical")):
            res.kind = part
            continue
        res.tags.append(part)

    res.language = ", ".join(res.languages)


PARTIAL_MARKER = "js-partial-matches"


def _split_partial(html: str) -> tuple[str, str]:
    """
    Separate real hits from the site's "Show N partial matches" block.

    That block is served in the page but hidden behind a button, and it ignores
    the ext/lang filters - so parsing straight through it hands back fuzzy
    matches in the wrong format and language as if they were results.
    """
    idx = html.find(PARTIAL_MARKER)
    if idx == -1:
        return html, ""
    start = html.rfind("<", 0, idx)
    return html[:start], html[start:]


def parse_results(html: str, include_partial: bool = False) -> list[Result]:
    exact_html, partial_html = _split_partial(_uncomment(html))
    results = _parse_rows(exact_html)

    # fall back to partial matches only when there is nothing else to show,
    # and label them so they are never mistaken for real hits
    if partial_html and (include_partial or not results):
        seen = {r.md5 for r in results}
        for extra in _parse_rows(partial_html):
            if extra.md5 not in seen:
                extra.partial = True
                results.append(extra)
    return results


def _parse_rows(html: str) -> list[Result]:
    """Pull every result row out of one already-uncommented chunk of the page."""
    soup = BeautifulSoup(html, "html.parser")

    results: list[Result] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=MD5_HREF_RE):
        md5 = MD5_HREF_RE.match(anchor["href"]).group(1).lower()
        if md5 in seen:
            continue

        row = _row_for(anchor)
        res = Result(md5=md5)

        # title: the /md5/ link that actually carries text (the cover link is empty)
        for a in row.find_all("a", href=MD5_HREF_RE):
            text = a.get_text(" ", strip=True)
            if text:
                res.title = text
                break
        if not res.title:
            fallback = row.find(attrs={"data-content": True})
            res.title = fallback["data-content"] if fallback else ""
        if not res.title:
            continue  # cover-only anchor, real row comes later
        seen.add(md5)

        # original filename / path
        fn = row.find("div", class_=lambda c: c and "font-mono" in " ".join(
            c if isinstance(c, list) else [c]))
        if fn is not None:
            res.filename = fn.get_text(" ", strip=True)

        # author + publisher links carry distinguishing icons
        for a in row.find_all("a", href=lambda h: h and h.startswith("/search?q=")):
            text = a.get_text(" ", strip=True)
            if not text:
                continue
            icons = " ".join(
                " ".join(sp.get("class", [])) for sp in a.find_all("span")
            )
            if "user-edit" in icons and not res.author:
                res.author = text
            elif "company" in icons and not res.publisher:
                res.publisher = text
            elif not res.author:
                res.author = text

        img = row.find("img", src=True)
        if img and img["src"].startswith("http"):
            res.cover = img["src"]

        blurb = row.find(
            "div",
            class_=lambda c: c and "text-gray-600" in " ".join(
                c if isinstance(c, list) else [c]
            ),
        )
        if blurb:
            res.description = blurb.get_text(" ", strip=True)

        res.downloads = _counter(row, ("Downloads",), "icon-[typcn--download]")
        res.stars = _counter(row, ("Great quality", "Good quality"),
                             "icon-[material-symbols--star]")
        res.lists = _counter(row, ("Lists",), "icon-[pepicons-pencil--bookmark-filled]")
        res.issues = _counter(row, ("File issues",), "icon-[material-symbols--warning]")

        # the line reading "English [en] · EPUB · 7.6MB · 2006 · ..."; fall back to
        # any div carrying the separator so a restyle cannot hide it completely
        meta_div = row.find(
            "div",
            class_=lambda c: c and all(
                w in " ".join(c if isinstance(c, list) else [c])
                for w in ("font-semibold", "text-sm")
            ),
        )
        if meta_div is None:
            meta_div = next(
                (d for d in row.find_all("div")
                 if "·" in d.get_text() and not d.find("div")),
                None,
            )
        if meta_div is not None:
            clone = BeautifulSoup(str(meta_div), "html.parser")
            junk = clone.find_all(["script", "a", "style"])
            junk += clone.find_all("span", title=True)          # the counter badges
            junk += clone.find_all(
                "span",
                class_=lambda c: c and "text-xs" in " ".join(
                    c if isinstance(c, list) else [c]
                ),
            )
            for node in junk:
                node.decompose()
            _parse_meta_line(clone.get_text(" ", strip=True), res)

        if not res.ext and "." in res.filename:
            candidate = res.filename.rsplit(".", 1)[-1].lower()
            if candidate in KNOWN_EXTS:
                res.ext = candidate

        results.append(res)

    return results


# --------------------------------------------------------------------------- #
# output
# --------------------------------------------------------------------------- #

def format_result(idx: int, r: Result) -> str:
    bits = [b for b in (r.ext.upper(), r.size, r.language, r.year) if b]
    dl = f"{r.downloads:,} downloads" if r.downloads is not None else "? downloads"
    extra = []
    if r.stars:
        extra.append(f"{r.stars}★")
    if r.issues:
        extra.append(f"{r.issues} issue(s)")

    lines = [f"[{idx}] {r.title}" + ("   (partial match)" if r.partial else "")]
    if r.author:
        lines.append(f"     {r.author}" + (f" — {r.publisher}" if r.publisher else ""))
    lines.append(
        "     " + " · ".join(filter(None, [" · ".join(bits), dl, " · ".join(extra)]))
    )
    lines.append(f"     md5: {r.md5}")
    return "\n".join(lines)


def print_results(results: Iterable[Result]) -> None:
    for i, r in enumerate(results, start=1):
        print(format_result(i, r))
        print()


# --------------------------------------------------------------------------- #
# download
# --------------------------------------------------------------------------- #

# names Windows reserves for devices: "CON.epub" cannot be created, and on older
# systems opening it talks to the console instead of a file
WINDOWS_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
    + [f"{dev}{n}" for dev in ("COM", "LPT") for n in "123456789\u00b9\u00b2\u00b3"])


def sanitize(name: str, limit: int = 150) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    name = name[:limit].rstrip(" .") or "download"
    if name.split(".", 1)[0].rstrip(" ").upper() in WINDOWS_RESERVED:
        name = "_" + name
    return name


def safe_ext(ext: str) -> str:
    """A file extension fit for a filename: short, letters and digits only."""
    ext = (ext or "").strip().lstrip(".").lower()
    return ext if re.fullmatch(r"[a-z0-9]{1,8}", ext) else "bin"


AUTHOR_SPLIT_RE = re.compile(r"\s*[;&]\s*|\s+and\s+", re.I)
DISPOSITION_RE = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?')


def normalize_author(author: str) -> str:
    """
    "Sanderson, Brandon" -> "Brandon Sanderson".

    Only a single comma is flipped: two or more usually means a suffix
    ("King, Jr., Martin") or a list the archive did not separate properly,
    and guessing there does more harm than leaving the field alone.
    """
    first = AUTHOR_SPLIT_RE.split(author.strip())[0].strip(" ,")
    if first.count(",") == 1:
        last, given = (part.strip() for part in first.split(","))
        if last and given and len(given.split()) <= 4:
            return f"{given} {last}"
    return first


def server_name(headers: dict[str, str]) -> str:
    match = DISPOSITION_RE.search(headers.get("Content-Disposition", ""))
    return sanitize(requests.utils.unquote(match.group(1))) if match else ""


def target_name(r: Result, headers: dict[str, str]) -> str:
    """
    Always "Author - Title.ext", so a downloads folder stays consistent.

    The name the CDN offers is deliberately ignored: it differs per source
    (library path fragments, ISBNs, underscores, the odd scanner serial), which
    is precisely what makes filenames a mess. It is still consulted for the
    extension when the record itself does not state one.
    """
    ext = (r.ext or "").lstrip(".").lower()
    if not ext:
        offered = server_name(headers) or r.filename
        ext = offered.rsplit(".", 1)[-1].lower() if "." in offered else "bin"
    # both sources are text off a web page or a server header
    ext = safe_ext(ext)

    stem = " ".join(r.nice_name.split()) if r.nice_name else ""
    if not stem and r.ai_meta:
        # the one-line name and the fields are set together by the AI pass, but
        # deriving it here too means they cannot quietly drift apart
        try:
            import title_ai
            stem = title_ai.display_name(r.ai_meta)
        except Exception:
            stem = ""
    if not stem:
        title = " ".join(r.title.split()) or r.md5
        author = normalize_author(r.author)
        stem = f"{author} - {title}" if author else title
    return f"{sanitize(stem)}.{ext}"


def apply_ai_names(results: list["Result"], cfg: dict[str, Any] | None = None,
                   timeout: int = 60) -> str:
    """
    Fill in `nice_name` on each result using the optional AI pass.

    Returns "" on success or a short reason it was skipped. Every failure path
    is silent-by-design at the call site: a naming nicety must never cost you a
    download, so the deterministic "Author - Title" name simply stands.
    """
    try:
        import title_ai
    except ImportError:
        return "title_ai.py not found"

    cfg = load_config() if cfg is None else cfg
    if not title_ai.configured(cfg):
        return "AI naming is off"

    try:
        names = title_ai.normalize(
            [{"md5": r.md5, "title": r.title, "author": r.author,
              "publisher": r.publisher, "filename": r.filename} for r in results],
            cfg, timeout,
        )
    except Exception as exc:
        return str(exc)

    for r in results:
        fields = names.get(r.md5)
        if fields:
            r.nice_name = fields.get("name", "")
            r.ai_meta = {k: fields.get(k, "") for k in
                         ("author", "series", "series_index", "title")}
    return ""


COPY_SUFFIX_RE = re.compile(r"\s*\(\d+\)$")


def _match_key(stem: str) -> str:
    """Loose key for 'is this the same book' - case, spacing and a '(2)' suffix
    should not make a file look like a different one."""
    return re.sub(r"[^a-z0-9]+", " ", COPY_SUFFIX_RE.sub("", stem).lower()).strip()


def existing_file(r: "Result", out_dir: Path) -> Path | None:
    """
    A file already on disk that looks like this record, or None.

    Fast downloads are the scarce resource - a rolling allowance of a few dozen -
    so it is worth a directory listing to avoid spending one on a book that is
    already sitting in the folder. Matching ignores case, punctuation, the
    extension and any "(2)" copy suffix.
    """
    if not out_dir.is_dir():
        return None

    wanted = {_match_key(Path(target_name(r, {})).stem)}
    if r.nice_name:
        wanted.add(_match_key(r.nice_name))
    author = normalize_author(r.author)
    title = " ".join(r.title.split())
    if title:
        wanted.add(_match_key(f"{author} - {title}" if author else title))
    wanted.discard("")

    for path in out_dir.iterdir():
        if path.is_file() and path.suffix.lower() != ".part":
            if _match_key(path.stem) in wanted:
                return path
    return None


def library_path(r: "Result") -> tuple[list[str], str]:
    """
    Where this book belongs in the library: (folders, filename).

        Brandon Sanderson / Mistborn / Brandon Sanderson - Mistborn 04 - The Alloy of Law.epub
        Frank Herbert     / Frank Herbert - Dune.epub

    The author is the top folder and a series gets its own folder inside it.
    Without the AI pass there is no reliable series, so those books sit directly
    in the author folder rather than being filed under a guess.

    The filename is the *whole* name - exactly what the same book would be
    called in your downloads folder. The folders are how you browse; the
    filename has to survive leaving them, because it will: copied to a reader,
    attached to an email, dropped in a folder of its own. A file called
    "04 - The Alloy of Law.epub" is only meaningful while it stays put.
    """
    meta = r.ai_meta or {}
    author = (meta.get("author") or normalize_author(r.author) or "").strip()
    series = (meta.get("series") or "").strip()

    folders = [sanitize(author or "Unknown Author", 100)]
    if series:
        folders.append(sanitize(series, 100))
    return folders, target_name(r, {})


SERIES_TAIL_RE = re.compile(r"^(?P<series>.+?)\s+(?P<index>\d{1,3})$")


def parse_library_name(filename: str, folders: Iterable[str] = ()) -> dict[str, str]:
    """
    The inverse of `target_name`: read author / series / index / title back out
    of a filename this app wrote.

        Brandon Sanderson - Mistborn 04 - The Alloy of Law.epub
          -> author "Brandon Sanderson", series "Mistborn", index "04",
             title "The Alloy of Law"

    Needed for books coming *in* from a reader, where all we have is a filename
    and the folders it sat in. Anything not in this shape - a book sideloaded
    from somewhere else - falls back to the folders it was found in, then to
    nothing, so it still lands somewhere sensible rather than being refused.
    """
    stem = Path(filename).stem.strip()
    folders = [f.strip() for f in folders if f and f.strip()]
    parts = [p.strip() for p in stem.split(" - ") if p.strip()]

    author = series = index = ""
    if len(parts) >= 3:
        # Author - Series NN - Title, or Author - Series - Title
        author, middle, title = parts[0], parts[1], " - ".join(parts[2:])
        hit = SERIES_TAIL_RE.match(middle)
        if hit:
            series, index = hit.group("series"), hit.group("index")
        else:
            series = middle
    elif len(parts) == 2:
        author, title = parts
    else:
        title = stem

    # the folders it was filed under are better evidence than a guess: this app
    # writes Author/Series/, so a book that came from here round-trips exactly
    if folders:
        author = author or folders[0]
        if len(folders) > 1:
            series = series or folders[1]

    return {"author": author, "series": series, "series_index": index,
            "title": title or stem}


def result_from_file(filename: str, folders: Iterable[str] = (),
                     md5: str = "") -> "Result":
    """A Result standing for a book we found on a device, ready for library_path()."""
    fields = parse_library_name(filename, folders)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return Result(
        md5=md5 or "",
        title=fields["title"],
        author=fields["author"],
        ext=ext,
        filename=filename,
        nice_name=Path(filename).stem,   # keep the name it already has
        ai_meta=fields,
    )


def download(session: requests.Session, url: str, r: Result, out_dir: Path,
             timeout: int, overwrite: bool,
             on_progress: Callable[[int, int, float], None] | None = None,
             use_server_name: bool = False, resume: bool = True) -> Path:
    """
    Stream `url` into `out_dir`. Without `on_progress` a bar is drawn on stdout;
    with it, the callback gets (bytes_done, bytes_total, mb_per_second) instead.
    """
    out_dir.mkdir(parents=True, exist_ok=True)

    # a retry after a dropped connection should not re-download what we already
    # have, so ask for the rest of the file if a .part is sitting there
    provisional = out_dir / target_name(r, {})
    part = provisional.with_suffix(provisional.suffix + ".part")
    have = part.stat().st_size if (resume and part.is_file()) else 0
    headers = {"Range": f"bytes={have}-"} if have else {}

    with session.get(url, stream=True, timeout=timeout, headers=headers) as resp:
        resp.raise_for_status()
        # 206 means the server honoured the range; anything else means it sent
        # the whole file again, so the old bytes must go or the file is corrupt
        resuming = have > 0 and resp.status_code == 206
        if have and not resuming:
            have = 0

        offered = server_name(resp.headers) if use_server_name else ""
        dest = out_dir / (offered or target_name(r, resp.headers))
        if dest.exists() and not overwrite:
            stem, suffix = dest.stem, dest.suffix
            n = 2
            while dest.exists():
                dest = out_dir / f"{stem} ({n}){suffix}"
                n += 1

        total = int(resp.headers.get("Content-Length") or 0) + have
        done = have
        started = time.monotonic()
        tmp = dest.with_suffix(dest.suffix + ".part")
        if resuming and part != tmp:
            part.replace(tmp)                  # keep the bytes we already had

        with tmp.open("ab" if resuming else "wb") as fh:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                elapsed = max(time.monotonic() - started, 0.001)
                # only this run's bytes count toward speed, or a resume would
                # report a wildly optimistic figure
                speed = (done - have) / elapsed / 1024 / 1024
                if on_progress is not None:
                    on_progress(done, total, speed)
                    continue
                if total:
                    pct = done * 100 // total
                    bar = "#" * (pct // 4) + "." * (25 - pct // 4)
                    sys.stdout.write(
                        f"\r  [{bar}] {pct:3d}%  "
                        f"{done/1048576:.1f}/{total/1048576:.1f} MB  {speed:.1f} MB/s"
                    )
                else:
                    sys.stdout.write(f"\r  {done/1048576:.1f} MB  {speed:.1f} MB/s")
                sys.stdout.flush()

        if on_progress is None:
            sys.stdout.write("\n")
        tmp.replace(dest)

    return dest


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def choose(results: list[Result], args: argparse.Namespace) -> Result | None:
    if args.pick:
        if not 1 <= args.pick <= len(results):
            sys.exit(f"--pick {args.pick} is out of range (1-{len(results)}).")
        return results[args.pick - 1]
    if args.first:
        return results[0]

    while True:
        raw = input(f"Download which? [1-{len(results)}, q to quit]: ").strip().lower()
        if raw in ("q", "quit", "", "n", "no"):
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(results):
            return results[int(raw) - 1]
        print("  ?")


def report_quota(info: dict[str, Any] | None) -> None:
    if not isinstance(info, dict):
        return
    left = info.get("downloads_left")
    per_day = info.get("downloads_per_day")
    if left is not None:
        print(f"  fast downloads left today: {left}" + (f"/{per_day}" if per_day else ""))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="annas_downloader",
        description="Search Anna's Archive and download via the fast-download API.",
    )
    p.add_argument("query", nargs="*", help="what to search for (e.g. a file name)")
    p.add_argument("--domain", help=f"site domain (default: {DEFAULT_DOMAIN} or config.json)")
    p.add_argument("--key", help="secret key (else AA_KEY env var, config.json, or prompt)")
    p.add_argument("--ext", help="filter by extension; several allowed, e.g. epub,pdf")
    p.add_argument("--lang", help="filter by language code; several allowed, e.g. en,it")
    p.add_argument("--content", help="content type filter, e.g. book_fiction, book_nonfiction")
    p.add_argument("--sort", help="sort order, e.g. newest, oldest, largest, smallest")
    p.add_argument("-n", "--limit", type=int, default=5, help="results to show (default 5)")
    p.add_argument("-o", "--out", default=None,
                   help="output directory (default: your Downloads folder)")
    p.add_argument("--pick", type=int, metavar="N", help="pick result N without prompting")
    p.add_argument("--first", action="store_true", help="pick the first result without prompting")
    p.add_argument("--list-only", action="store_true", help="just show results, don't download")
    p.add_argument("--json", action="store_true", help="print results as JSON")
    p.add_argument("--overwrite", action="store_true", help="overwrite instead of renaming")
    p.add_argument("--server-name", action="store_true",
                   help="keep the filename the server offers instead of 'Author - Title.ext'")
    p.add_argument("--no-login", action="store_true", help="skip the /account/ login step")
    p.add_argument("--no-ai", action="store_true",
                   help="skip the AI filename cleanup even if configured")
    p.add_argument("--no-counts", action="store_true",
                   help="skip the per-result counter lookups (one request each)")
    p.add_argument("--dump-html", metavar="FILE",
                   help="save the raw search page for debugging the parser")
    p.add_argument("--timeout", type=int, default=60, help="HTTP timeout in seconds")
    p.add_argument("--configure", action="store_true", help="store domain + key in config.json")
    p.add_argument("--save-config", action="store_true", help="save the settings used this run")
    return p


def main(argv: list[str] | None = None) -> int:
    # result metadata contains emoji; the default Windows console codec chokes on it
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    args = build_parser().parse_args(argv)

    if SOURCE_CLOSED:
        return fail(CLOSED_NOTICE)

    if args.configure:
        configure()
        return 0

    query = " ".join(args.query).strip()
    if not query:
        build_parser().print_help()
        return 2

    domain, key = resolve_settings(args)
    if args.save_config:
        save_config({"domain": domain, "key": key})

    session = make_session()

    if not args.no_login:
        print(f"* logging in to {domain} ...")
        try:
            ok = login(session, domain, key, args.timeout)
        except requests.RequestException as exc:
            return fail(f"login request failed: {exc}")
        if ok:
            print("  logged in")
        else:
            print("  ! login did not take (bad key?) - continuing, "
                  "the API key is sent separately")

    print(f"* searching for {query!r} ...")
    try:
        html = search(
            session, domain, query,
            ext=args.ext, lang=args.lang, content=args.content,
            sort=args.sort, timeout=args.timeout,
        )
    except requests.RequestException as exc:
        return fail(f"search failed: {exc}")

    if args.dump_html:
        Path(args.dump_html).write_text(html, encoding="utf-8")
        print(f"  raw page written to {args.dump_html} ({len(html):,} bytes)")

    results = parse_results(html)[: max(args.limit, 0) or None]
    if not results:
        print("no results")
        return 1

    if not args.no_counts:
        enrich_counts(session, domain, results, args.timeout)

    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2, ensure_ascii=False))
    else:
        print(f"\n{len(results)} result(s):\n")
        print_results(results)

    if args.list_only:
        return 0

    chosen = choose(results, args)
    if chosen is None:
        return 0

    if not args.no_ai:
        skipped = apply_ai_names([chosen], timeout=args.timeout)
        if chosen.nice_name:
            print(f"  AI name: {chosen.nice_name}")
        elif skipped and skipped != "AI naming is off":
            print(f"  ! AI naming skipped: {skipped}")

    print(f"* requesting download link for {chosen.md5} ...")
    try:
        data = fast_download(session, domain, chosen.md5, key, args.timeout)
    except (requests.RequestException, RuntimeError) as exc:
        return fail(str(exc))

    report_quota(data.get("account_fast_download_info"))

    url = data.get("download_url")
    if not url:
        return fail(
            "no download_url returned: "
            + (data.get("error") or json.dumps(data, ensure_ascii=False)[:400])
        )

    print(f"* downloading {chosen.title!r} ...")
    try:
        out_dir = Path(args.out) if args.out else default_download_dir()
        path = download(session, url, chosen, out_dir, args.timeout, args.overwrite,
                        use_server_name=args.server_name)
    except requests.RequestException as exc:
        return fail(f"download failed: {exc}")

    print(f"saved -> {path}")
    return 0


def fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\naborted")
        raise SystemExit(130) from None
