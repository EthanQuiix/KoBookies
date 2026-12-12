"""
Calibre: put each downloaded book into your Calibre library.

From there Calibre does what it is best at, and what this app does not try to
copy: sending to an e-reader plugged in by USB - a Kobo included, with the
format conversion and device bookkeeping that needs - plus covers, metadata
editing and everything else.

Books go in through `calibredb add`, Calibre's own command-line tool, with the
names worked out here (author, title, and series and number when the AI naming
pass found them), and a tag so they are easy to pick out in Calibre.

One limitation comes from Calibre, not from here: `calibredb` will not write to
a library while the Calibre window has it open. For that case Calibre has an
"auto-add" folder, which it watches and imports from while it is running - so
when calibredb is refused, the book is copied there instead, if one is set.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TIMEOUT = 180            # a large PDF can take calibredb a while to read
DEFAULT_TAG = "Shelfwright"
EXE_NAMES = ("calibredb.exe", "calibredb")

Runner = Callable[..., Any]


class CalibreError(RuntimeError):
    """Anything that went wrong, phrased for a person rather than a log."""


@dataclass
class Added:
    status: str           # "added", "duplicate", "auto-add"
    detail: str           # one line for the downloads panel
    book_id: int | None = None


# --------------------------------------------------------------------------- #
# finding Calibre
# --------------------------------------------------------------------------- #

def _config_dir() -> Path | None:
    """Where Calibre keeps its settings, honouring its own override."""
    override = os.environ.get("CALIBRE_CONFIG_DIRECTORY")
    if override:
        return Path(override)
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) / "calibre" if appdata else None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "calibre"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "calibre"


def _candidates() -> list[Path]:
    found = shutil.which("calibredb")
    out = [Path(found)] if found else []
    if sys.platform == "win32":
        for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            base = os.environ.get(var)
            if base:
                out.append(Path(base) / "Calibre2" / "calibredb.exe")
        for base in (Path.home(), Path.home() / "Desktop"):
            out.append(base / "Calibre Portable" / "Calibre" / "calibredb.exe")
    elif sys.platform == "darwin":
        out.append(Path("/Applications/calibre.app/Contents/MacOS/calibredb"))
    else:
        out.append(Path("/opt/calibre/calibredb"))
    return out


def valid_exe(path: str) -> bool:
    """
    Is this a calibredb we are willing to run?

    The path comes from Settings, so it is held to being calibredb by name: the
    setting exists to find Calibre in an unusual place, not to run anything else.
    """
    p = Path(path or "")
    return p.name.lower() in EXE_NAMES and p.is_file()


def find_calibredb(configured: str = "") -> str:
    """The calibredb to use: the configured one if it is valid, else the first found."""
    if configured:
        return configured if valid_exe(configured) else ""
    for cand in _candidates():
        if valid_exe(str(cand)):
            return str(cand)
    return ""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def default_library() -> str:
    """The library Calibre itself last opened, if it can be found."""
    conf = _config_dir()
    if conf is None:
        return ""
    path = _read_json(conf / "global.py.json").get("library_path") or ""
    return path if path and is_library(path) else ""


def default_auto_add() -> str:
    """Calibre's auto-add folder, if one is set in Calibre."""
    conf = _config_dir()
    if conf is None:
        return ""
    for name in ("gui.json", "gui.py.json"):
        path = _read_json(conf / name).get("auto_add_path") or ""
        if path and Path(path).is_dir():
            return path
    return ""


def is_library(path: str) -> bool:
    return bool(path) and (Path(path) / "metadata.db").is_file()


def detect() -> dict[str, str]:
    """Everything that can be worked out without asking, for prefilling Settings."""
    return {"calibredb": find_calibredb(), "library": default_library(),
            "auto_add": default_auto_add()}


# --------------------------------------------------------------------------- #
# running calibredb
# --------------------------------------------------------------------------- #

def _run(cmd: list[str], runner: Runner = subprocess.run) -> tuple[int, str]:
    # calibredb answers in the language Calibre is set to ("Ajouter les ids de
    # livre : 2"), and its answer is what says added, duplicate or refused - so
    # it is asked to answer in English. Only its messages change, not the books.
    kwargs: dict[str, Any] = {"env": {**os.environ, "CALIBRE_OVERRIDE_LANG": "en"}}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
    try:
        done = runner(cmd, capture_output=True, text=True, encoding="utf-8",
                      errors="replace", timeout=TIMEOUT, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise CalibreError("Calibre took too long to answer.") from exc
    except OSError as exc:
        raise CalibreError(f"Could not start calibredb: {exc}") from exc
    return done.returncode, f"{done.stdout or ''}\n{done.stderr or ''}".strip()


def _busy(text: str) -> bool:
    """calibredb's refusal while the Calibre window (or its server) has the library."""
    low = text.lower()
    return "another calibre program" in low or ("is running" in low and "calibre" in low)


def version(exe: str, runner: Runner = subprocess.run) -> str:
    code, out = _run([exe, "--version"], runner)
    if code != 0:
        raise CalibreError(f"calibredb did not run: {out[:200]}")
    match = re.search(r"\d+(?:\.\d+)+", out)
    return match.group(0) if match else out.splitlines()[0][:60]


def _number(index: str) -> str:
    """The AI pass writes "04" or "03.5"; calibredb wants a plain number."""
    try:
        value = float((index or "").strip())
    except ValueError:
        return ""
    return f"{value:g}" if value >= 0 else ""


def add_command(exe: str, library: str, book: Path, fields: dict[str, str],
                tag: str = DEFAULT_TAG) -> list[str]:
    cmd = [exe, "add", "--library-path", library]
    if fields.get("title"):
        cmd += ["--title", fields["title"]]
    if fields.get("author"):
        cmd += ["--authors", fields["author"]]
    if fields.get("series"):
        cmd += ["--series", fields["series"]]
        number = _number(fields.get("series_index", ""))
        if number:
            cmd += ["--series-index", number]
    lang = (fields.get("language") or "").strip().lower()
    if re.fullmatch(r"[a-z]{2,3}", lang):
        cmd += ["--languages", lang]
    if tag:
        cmd += ["--tags", tag]
    # "--" so a file whose name starts with a dash is never read as an option
    return [*cmd, "--", str(book)]


def add_book(exe: str, library: str, book: Path, fields: dict[str, str],
             tag: str = DEFAULT_TAG, auto_add: str = "",
             runner: Runner = subprocess.run) -> Added:
    """
    Add one book to the library. Never replaces or merges into a book already
    there: calibredb's default is to skip a title and author it already has.
    """
    if not valid_exe(exe):
        raise CalibreError("calibredb was not found. Set where Calibre is in Settings.")
    if not is_library(library):
        raise CalibreError(f"No Calibre library at {library} (no metadata.db there).")
    if not book.is_file():
        raise CalibreError("The downloaded file is not there any more.")

    code, out = _run(add_command(exe, library, book, fields, tag), runner)
    if code == 0:
        ids = re.search(r"Added book ids?:\s*([\d, ]+)", out, re.I)
        if ids:
            first = int(ids.group(1).split(",")[0].strip())
            return Added("added", "added to Calibre", first)
        if "already exist" in out.lower():
            return Added("duplicate", "already in Calibre - left as it was")
        return Added("added", "added to Calibre")
    if _busy(out):
        if auto_add:
            return Added("auto-add", f"Calibre is open - left in its auto-add folder "
                                     f"({copy_to_auto_add(book, auto_add).name})")
        raise CalibreError("Calibre is open, and it will not share its library while it "
                           "is. Close Calibre, or set its auto-add folder in Settings.")
    raise CalibreError(f"Calibre refused the book: {out.splitlines()[-1][:200] if out else code}")


def copy_to_auto_add(book: Path, folder: str) -> Path:
    """Copy (never move, never overwrite) into Calibre's watched folder."""
    target_dir = Path(folder)
    if not target_dir.is_dir():
        raise CalibreError(f"The auto-add folder {folder} does not exist.")
    dest = target_dir / book.name
    stem, suffix, n = dest.stem, dest.suffix, 2
    while dest.exists():
        dest = target_dir / f"{stem} ({n}){suffix}"
        n += 1
    # copy to a name Calibre ignores, then rename, so it never imports half a file
    part = dest.with_name(dest.name + ".part")
    shutil.copyfile(book, part)
    part.replace(dest)
    return dest
