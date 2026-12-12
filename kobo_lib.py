"""
Kobo over USB: copy books straight onto a Kobo that is plugged in.

A Kobo running its own software shows up as an ordinary drive (labelled
KOBOeReader) with a hidden .kobo folder at its root. Books copied anywhere on
it are picked up by the Kobo itself once it is ejected and unplugged - there
is no database to edit, and this module never touches the Kobo's own files.

Calibre does more (managing what is on the device, metadata, collections) and
stays the recommended way; this is the quick one, for people without Calibre.

Optionally, EPUBs go across as KEPUB - the Kobo's own flavour of EPUB, which it
pages faster and keeps better reading statistics for - converted with
kepubify, an open-source tool, when it is installed.
"""

from __future__ import annotations

import os
import re
import shutil
import string
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LABEL = "KOBOeReader"
DEFAULT_FOLDER = "Shelfwright"
# what a Kobo opens itself; anything else would sit on it unseen
FORMATS = {"epub", "kepub", "pdf", "mobi", "cbz", "cbr", "txt", "html", "htm", "rtf"}
KEPUBIFY_NAMES = ("kepubify.exe", "kepubify", "kepubify-windows-64bit.exe",
                  "kepubify-windows-arm64.exe", "kepubify-darwin-64bit",
                  "kepubify-linux-64bit", "kepubify-linux-arm64")
TIMEOUT = 180

Runner = Callable[..., Any]


class KoboError(RuntimeError):
    """Anything that went wrong, phrased for a person rather than a log."""


@dataclass
class Kobo:
    root: str             # "E:\\" or "/Volumes/KOBOeReader"
    label: str
    firmware: str
    free: int             # bytes

    def as_dict(self) -> dict[str, Any]:
        return {"root": self.root, "label": self.label, "firmware": self.firmware,
                "free": self.free}


# --------------------------------------------------------------------------- #
# finding a plugged-in Kobo
# --------------------------------------------------------------------------- #

def is_kobo(root: Path) -> bool:
    return (root / ".kobo").is_dir()


def _firmware(root: Path) -> str:
    """The firmware version, from .kobo/version (serial,?,firmware,...)."""
    try:
        parts = (root / ".kobo" / "version").read_text(encoding="utf-8",
                                                      errors="replace").split(",")
    except OSError:
        return ""
    return parts[2].strip() if len(parts) > 2 and re.fullmatch(r"[\d.]+", parts[2].strip()) else ""


def _windows_roots() -> list[tuple[Path, str]]:
    """Removable drives and their labels, without Windows' "insert a disk" popups."""
    import ctypes
    kernel32 = ctypes.windll.kernel32
    SEM_FAILCRITICALERRORS = 0x0001
    old = kernel32.SetErrorMode(SEM_FAILCRITICALERRORS)
    roots = []
    try:
        mask = kernel32.GetLogicalDrives()
        for i, letter in enumerate(string.ascii_uppercase):
            if not mask & (1 << i):
                continue
            root = f"{letter}:\\"
            # 2 removable, 3 fixed: a Kobo is removable, but some USB stacks
            # report mass storage as fixed - so both, and the .kobo folder decides
            if kernel32.GetDriveTypeW(root) not in (2, 3):
                continue
            label = ctypes.create_unicode_buffer(261)
            ok = kernel32.GetVolumeInformationW(root, label, 261, None, None, None, None, 0)
            roots.append((Path(root), label.value if ok else ""))
    finally:
        kernel32.SetErrorMode(old)
    return roots


def _other_roots() -> list[tuple[Path, str]]:
    bases = [Path("/Volumes")] if sys.platform == "darwin" else [
        Path("/media"), Path("/run/media"), Path("/mnt")]
    found = []
    for base in bases:
        try:
            for entry in base.iterdir():
                # /media/<user>/KOBOeReader on most Linux desktops
                for cand in ([entry] + list(entry.iterdir()) if entry.is_dir() else []):
                    if cand.is_dir():
                        found.append((cand, cand.name))
        except OSError:
            continue
    return found


def find_kobos(roots: list[tuple[Path, str]] | None = None) -> list[Kobo]:
    """Every Kobo plugged in right now."""
    if roots is None:
        roots = _windows_roots() if sys.platform == "win32" else _other_roots()
    kobos = []
    for root, label in roots:
        try:
            if not is_kobo(root):
                continue
            free = shutil.disk_usage(root).free
        except OSError:
            continue
        kobos.append(Kobo(str(root), label or LABEL, _firmware(root), free))
    return kobos


# --------------------------------------------------------------------------- #
# KEPUB, through kepubify
# --------------------------------------------------------------------------- #

def valid_kepubify(path: str) -> bool:
    """Held to being kepubify by name: the setting finds it, it runs nothing else."""
    p = Path(path or "")
    return p.name.lower() in KEPUBIFY_NAMES and p.is_file()


def find_kepubify(configured: str = "") -> str:
    if configured:
        return configured if valid_kepubify(configured) else ""
    for name in ("kepubify", "kepubify.exe"):
        found = shutil.which(name)
        if found and valid_kepubify(found):
            return found
    return ""


def to_kepub(exe: str, book: Path, workdir: Path, runner: Runner = subprocess.run) -> Path:
    """Convert one EPUB; returns the .kepub.epub written into workdir."""
    if not valid_kepubify(exe):
        raise KoboError("kepubify was not found. Set where it is, or turn KEPUB off.")
    out_dir = Path(tempfile.mkdtemp(prefix="kepub-", dir=workdir))
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000            # CREATE_NO_WINDOW
    try:
        done = runner([exe, "-o", str(out_dir), "--", str(book)], capture_output=True,
                      text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT,
                      **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise KoboError(f"kepubify did not run: {exc}") from exc
    made = sorted(out_dir.glob("*.kepub.epub"))
    if done.returncode != 0 or len(made) != 1:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        raise KoboError("kepubify could not convert it" +
                        (f": {detail[-1][:160]}" if detail else "."))
    return made[0]


# --------------------------------------------------------------------------- #
# copying
# --------------------------------------------------------------------------- #

def _safe_part(name: str) -> str:
    """One folder or file name, fit for the Kobo's FAT32 storage."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:120].rstrip(" .") or "book"


def send(book: Path, kobo: Kobo, folders: list[str] | None = None,
         folder: str = DEFAULT_FOLDER, kepubify: str = "",
         runner: Runner = subprocess.run) -> tuple[str, str]:
    """
    Copy one book onto the Kobo. Returns (status, path on the Kobo), where
    status is "sent" or "already there". Never overwrites anything.
    """
    root = Path(kobo.root)
    if not is_kobo(root):
        raise KoboError("The Kobo is not plugged in any more.")
    if not book.is_file():
        raise KoboError("The downloaded file is not there any more.")
    ext = book.name.lower().rsplit(".", 1)[-1] if "." in book.name else ""
    if ext not in FORMATS:
        raise KoboError(f"A Kobo cannot open .{ext or '?'} files.")

    # the folders only tidy the drive for anyone browsing it; the Kobo's own
    # library lists every book wherever it sits
    parts = [p for p in ([folder] if folder else []) + list(folders or []) if p]
    target_dir = root.joinpath(*(_safe_part(p) for p in parts))
    if not target_dir.resolve().is_relative_to(root.resolve()):
        raise KoboError("That folder is outside the Kobo.")

    with tempfile.TemporaryDirectory(prefix="kobo-") as tmp:
        source, name = book, _safe_part(book.name)
        if kepubify and ext == "epub":
            source = to_kepub(kepubify, book, Path(tmp), runner)
            name = _safe_part(book.name[: -len(".epub")] + ".kepub.epub")
        dest = target_dir / name
        if dest.exists():
            return "already there", str(dest.relative_to(root))
        size = source.stat().st_size
        if shutil.disk_usage(root).free < size + 1024 * 1024:
            raise KoboError("There is not enough space left on the Kobo.")
        target_dir.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        try:
            shutil.copyfile(source, part)
            os.replace(part, dest)
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise KoboError(f"Could not write to the Kobo: {exc.strerror or exc}") from exc
    return "sent", str(dest.relative_to(root))
