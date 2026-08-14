#!/usr/bin/env python3
"""
Optional AI pass that turns a messy archive title into a clean filename stem.

    "Brandon Sanderson - The Alloy of Law_ A Mistborn Novel - 04"
      -> "Brandon Sanderson - Mistborn - The Alloy of Law"

Why an AI at all: the archive states series information in whatever form the
uploader used - "Book Five of Mistborn", "- 04", "5- ", "A Mistborn Novel",
or only in the publisher field, or nowhere. Rules get part of the way and then
become a pile of special cases.

Uses Google Gemini, which has a genuinely free tier. Everything here is best
effort: any failure at all leaves the deterministic "Author - Title" name in
place, because a naming nicety must never cost you a download.

Configure in config.json:

    "ai": {
      "enabled": true,
      "api_key": "AIza...",             from https://aistudio.google.com/apikey
      "model": "gemini-flash-latest"
    }

Check it works:  python title_ai.py --test
List models:     python title_ai.py --models
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Iterable

import requests

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-flash-latest"
MAX_BATCH = 40          # keep one request comfortably inside free-tier limits

INSTRUCTIONS = """\
You clean up ebook filenames. For each record you are given, produce the ideal \
filename stem.

Return these fields for each record:
  author         one primary author, natural order (First Last)
  series         the series name alone, or "" when it is standalone
  series_index   the volume number as two digits ("04"), "03.5" for a novella,
                 or "" when the series is known but its position is not
  title          the work's own title

Rules:
- Author: one primary author, natural order (First Last), not "Last, First".
- Series: the name alone. Drop wording like "Book Five of", "A ... Novel",
  "The ... Saga", "#3" - those belong in series_index, not the name.
- Use what you know. If you recognise the book, name its series and volume even
  when the record never mentions them: "Oathbringer" is
  "Brandon Sanderson - The Stormlight Archive 03 - Oathbringer".
- Accuracy outranks completeness. A wrong series is worse than no series, so
  leave series empty when you are genuinely unsure, and never attach a series to
  a standalone book just because the author wrote series elsewhere.
- Title: the work's own title. Remove series information, volume numbers,
  edition/format noise, and subtitles that only repeat the series name.
- Do not translate, expand, or reword the title. Keep its original language.
- No file extension, and none of these characters: \\ / : * ? " < > |

Return one entry per input record, keeping the same id."""

SCHEMA = {
    "type": "object",
    "properties": {
        "books": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "author": {"type": "string"},
                    "series": {"type": "string"},
                    "series_index": {"type": "string"},
                    "title": {"type": "string"},
                },
                "required": ["id", "author", "series", "series_index", "title"],
            },
        }
    },
    "required": ["books"],
}


def display_name(fields: dict[str, str]) -> str:
    """The one-line filename form, built from the fields."""
    author = (fields.get("author") or "").strip()
    series = (fields.get("series") or "").strip()
    index = (fields.get("series_index") or "").strip()
    title = (fields.get("title") or "").strip()
    if not title:
        return ""
    middle = f"{series} {index}".strip() if series else ""
    parts = [p for p in (author, middle, title) if p]
    return " - ".join(parts)


def settings(cfg: dict[str, Any]) -> dict[str, Any]:
    return cfg.get("ai") or {}


def configured(cfg: dict[str, Any]) -> bool:
    ai = settings(cfg)
    return bool(ai.get("enabled") and ai.get("api_key"))


# Google's service is busy often enough that a single 503 should not be the end
# of it: losing the pass means a book keeps its raw name and is filed under the
# author instead of its series, which is a lasting mess for a passing fault.
BUSY_CODES = {500, 502, 503, 504}
TRIES = 3

# On the free tier the allowance is per model, not per key - each of these has
# its own daily count. So a model that has run out is not the end of the day's
# tidying: the next one along still has its own budget untouched. Ordered by
# capability, and every one of them confirmed available on a free-tier key.
FALLBACK_MODELS = (
    "gemini-3.6-flash",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
)


def models_to_try(ai: dict[str, Any]) -> list[str]:
    """The chosen model first, then the others, each with its own allowance."""
    first = ai.get("model") or DEFAULT_MODEL
    return [first] + [m for m in FALLBACK_MODELS if m != first]


def _post(ai: dict[str, Any], body: dict[str, Any], timeout: int) -> dict[str, Any]:
    """
    Ask Gemini, moving to another model rather than giving up.

    Two different failures are handled differently. Busy or silent means wait
    and ask the same model again - it is a passing fault. Out of allowance means
    that model is done for the day, so there is nothing to wait for and the next
    model, with its own untouched count, is tried at once.
    """
    trouble: list[str] = []
    for which, model in enumerate(models_to_try(ai)):
        try:
            return _ask(ai, model, body, timeout, first=(which == 0))
        except _OutOfRoad as exc:
            trouble.append(f"{model}: {exc}")
    raise RuntimeError("every model was unavailable - " + "; ".join(trouble)
                       + " - names were left as they came")


class _OutOfRoad(RuntimeError):
    """This model is no use right now; try the next one."""


def _ask(ai: dict[str, Any], model: str, body: dict[str, Any], timeout: int,
         first: bool) -> dict[str, Any]:
    last = ""
    for attempt in range(1, TRIES + 1):
        try:
            resp = requests.post(
                f"{ENDPOINT}/{model}:generateContent",
                headers={"x-goog-api-key": ai["api_key"],
                         "Content-Type": "application/json"},
                json=body,
                timeout=timeout,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            # no status to inspect - the service simply never answered, which is
            # the same passing fault as a 503 and deserves the same patience
            last = type(exc).__name__
            if attempt == TRIES:
                raise _OutOfRoad(f"no answer ({last})") from exc
            time.sleep(2 * attempt)
            continue

        if resp.status_code == 404:
            if first:
                raise RuntimeError(
                    f"model {model!r} not found - run 'python title_ai.py "
                    f"--models' to see what your key can use")
            raise _OutOfRoad("not available to this key")
        if resp.status_code == 400 and "API key" in resp.text:
            raise RuntimeError("Gemini rejected the API key")   # no model fixes this
        if resp.status_code == 429:
            # its allowance is spent, and on the free tier that is counted per
            # model - so waiting achieves nothing but the next model might
            raise _OutOfRoad("out of allowance for now")
        if resp.status_code in BUSY_CODES:
            last = f"HTTP {resp.status_code}"
            if attempt < TRIES:
                time.sleep(2 * attempt)    # 2s, then 4s
                continue
            raise _OutOfRoad(f"busy ({last})")
        resp.raise_for_status()
        return resp.json()
    raise _OutOfRoad("no answer")


def _records(items: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    out = []
    for item in items:
        out.append({
            "id": item["md5"],
            "title": item.get("title", ""),
            "author": item.get("author", ""),
            "publisher": item.get("publisher", ""),      # often holds the series
            "original_filename": item.get("filename", ""),
        })
    return out


def normalize(
    items: list[dict[str, Any]], cfg: dict[str, Any], timeout: int = 60
) -> dict[str, str]:
    """
    Map md5 -> {author, series, series_index, title, name}.

    Records the model does not return, or returns badly, are simply absent from
    the result, and the caller keeps its own name for those.
    """
    if not configured(cfg) or not items:
        return {}

    ai = settings(cfg)
    names: dict[str, dict[str, str]] = {}

    for start in range(0, len(items), MAX_BATCH):
        chunk = items[start:start + MAX_BATCH]
        body = {
            "systemInstruction": {"parts": [{"text": INSTRUCTIONS}]},
            "contents": [{"parts": [{"text": json.dumps(_records(chunk),
                                                        ensure_ascii=False)}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": SCHEMA,
                "temperature": 0,
            },
        }
        data = _post(ai, body, timeout)
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise RuntimeError(f"could not read Gemini's reply: {exc}") from None

        wanted = {item["md5"] for item in chunk}
        for entry in parsed.get("books", []):
            md5 = entry.get("id")
            # only accept ids we asked about, so a hallucinated row cannot
            # rename a file we never sent
            if md5 not in wanted:
                continue
            fields = {k: str(entry.get(k) or "").strip()
                      for k in ("author", "series", "series_index", "title")}
            fields["name"] = display_name(fields)
            if fields["name"]:
                names[md5] = fields

    return names


# --------------------------------------------------------------------------- #
# command line helpers
# --------------------------------------------------------------------------- #

SAMPLE = [
    # series stated as a suffix
    {"md5": "1" * 32, "title": "The Alloy of Law: A Mistborn Novel - 04",
     "author": "Sanderson, Brandon", "publisher": "Tor Books, Mistborn, 4, 2011",
     "filename": "zlib/Brandon Sanderson/The Alloy of Law_ A Mistborn Novel - 04.epub"},
    # series stated in words, number only in the filename
    {"md5": "2" * 32, "title": "Shadows of Self: Book Five of Mistborn",
     "author": "Sanderson, Brandon", "publisher": "Tor Publishing Group",
     "filename": "zlib/no-category/Brandon Sanderson/5- Shadows of Self.epub"},
    # series only in the publisher field
    {"md5": "3" * 32, "title": "Mistborn", "author": "Sanderson, Brandon",
     "publisher": "ePubLibre, Mistborn, 1, 2006", "filename": "Mistborn_98111418.epub"},
    # series mentioned NOWHERE - only inference can place this one
    {"md5": "4" * 32, "title": "Oathbringer", "author": "Sanderson, Brandon",
     "publisher": "Tor Books, 2017", "filename": "zlib/Oathbringer.epub"},
    # genuinely standalone - must NOT be given a series
    {"md5": "5" * 32, "title": "Dune", "author": "Herbert, Frank",
     "publisher": "Ace Books, 1965", "filename": "dune.epub"},
    # obscure enough that inventing a series would be a mistake
    {"md5": "6" * 32, "title": "Notes on a Provincial Railway Timetable",
     "author": "Unknown", "publisher": "", "filename": "notes.epub"},
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    import annas_downloader as core

    cfg = core.load_config()
    ai = settings(cfg)
    if not ai.get("api_key"):
        print("No AI key configured. Add this to config.json:\n")
        print(json.dumps({"ai": {"enabled": True, "api_key": "AIza...",
                                 "model": DEFAULT_MODEL}}, indent=2))
        print("\nGet a free key at https://aistudio.google.com/apikey")
        return 1

    if "--models" in sys.argv:
        resp = requests.get(ENDPOINT, headers={"x-goog-api-key": ai["api_key"]},
                            timeout=30)
        resp.raise_for_status()
        for m in resp.json().get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                print(f"  {m['name'].removeprefix('models/'):<40} {m.get('displayName','')}")
        return 0

    print(f"model: {ai.get('model') or DEFAULT_MODEL}\n")
    names = normalize(SAMPLE, {"ai": {**ai, "enabled": True}})
    for item in SAMPLE:
        got = names.get(item["md5"])
        print(f"  before: {item['title']}")
        print(f"  after : {got or '(unchanged - no reply for this one)'}\n")
    return 0 if names else 1


if __name__ == "__main__":
    raise SystemExit(main())
