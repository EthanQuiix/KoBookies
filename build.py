#!/usr/bin/env python3
"""
Build a single-file KoBookies.exe that anyone can run without installing Python.

    python build.py                  app window, no console
    python build.py --console        keep the console window for debugging
    python build.py --setup          and wrap it in dist/KoBookiesSetup.exe

Produces dist/KoBookies.exe. Double-clicking it opens the app in
its own window - pywebview drawing the frame and Windows' built-in WebView2
rendering the page. The .exe is fully self-contained: Python, Flask, requests,
BeautifulSoup and the HTML template are all inside it.

The windowed build has nowhere to print, so it writes app.log beside the .exe
instead. Build with --console when you would rather watch it live.

Nothing secret is baked in - config.json is read from the folder the .exe sits
in at runtime, so the build never contains your key.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "KoBookies"

# What the app cannot start without: webapp.py exits on the first of these that
# is missing, and a windowed build has no console to say so in - it simply never
# opens. The check belongs here, where there is still somewhere to print.
REQUIRED = {"flask": "flask", "requests": "requests", "bs4": "beautifulsoup4"}

# Missing one of these costs a feature rather than the whole app, so the build
# says what will be absent and carries on.  module -> (pip name, what is lost)
OPTIONAL = {
    "webview": ("pywebview", "the app will open in a browser, not its own window"),
    "playwright": ("playwright", "no free downloads, no Goodreads, and no search "
                                 "at all when the site puts up its wall"),
    "paramiko": ("paramiko", "no KOReader support"),
}


def missing_from(names) -> list[str]:
    """Which of these modules this interpreter cannot import."""
    return [n for n in names if importlib.util.find_spec(n) is None]


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        # the pinned, hash-checked set - never whatever PyPI serves today, since
        # everything installed here ends up inside the .exe
        print("PyInstaller is not installed. Installing the pinned build tools now...")
        rc = subprocess.call([sys.executable, "-m", "pip", "install", "--require-hashes",
                              "-r", str(HERE / "requirements-build.txt")])
        if rc != 0:
            print("Could not install the build tools.")
            return rc

    # PyInstaller bundles what it can import. Building against an interpreter
    # that is missing these produces an .exe that dies on its first line, and
    # the only symptom is that double-clicking it appears to do nothing at all -
    # so refuse, rather than hand over something that cannot work.
    absent = missing_from(REQUIRED)
    if absent:
        print("! Not building: " + ", ".join(REQUIRED[m] for m in absent) +
              " missing from " + sys.executable)
        print("! The .exe would exit the moment it opened, with no window and")
        print("! no console to explain why.\n")
        print("!   python -m pip install --require-hashes -r requirements-build.txt\n")
        return 1

    windowed = "--console" not in sys.argv
    setup = "--setup" in sys.argv

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",
        "--name", NAME,
        "--windowed" if windowed else "--console",
        # the template is loaded at runtime, so PyInstaller cannot infer it
        "--add-data", f"{HERE / 'templates'}{os.pathsep}templates",
        "--hidden-import", "title_ai",
        "--hidden-import", "dropbox_lib",
        "--hidden-import", "koreader_lib",
        "--hidden-import", "slow_lib",
        "--hidden-import", "goodreads_lib",
        "--hidden-import", "desktop_lib",
        "--hidden-import", "local_guard",
        "--hidden-import", "calibre_lib",
        "--hidden-import", "kobo_lib",
        "--hidden-import", "share_lib",
        "--hidden-import", "update_check",
        "--hidden-import", "version",
        "--hidden-import", "secret_store",
        "--hidden-import", "paramiko",
        "--noconfirm",
        "--clean",
        str(HERE / "webapp.py"),
    ]

    # pywebview picks its backend at runtime and ships JavaScript alongside the
    # Python, so neither the imports nor the data files can be inferred from the
    # source. Collect whatever is actually installed.
    for package in ("webview", "clr_loader", "pythonnet", "playwright"):
        if importlib.util.find_spec(package) is not None:
            cmd[-1:-1] = ["--collect-all", package]

    # Name every feature this build will not have. Said once, together, because
    # a warning between two screens of PyInstaller output is a warning nobody
    # reads - and each of these is silent at runtime rather than loud.
    lost = missing_from(OPTIONAL)
    for module in lost:
        print(f"! {OPTIONAL[module][0]} is not installed - {OPTIONAL[module][1]}")
    if lost:
        print("!   python -m pip install " +
              " ".join(OPTIONAL[m][0] for m in lost) + "   then rebuild\n")

    icon = HERE / "icon.ico"
    if icon.is_file():
        cmd[-1:-1] = ["--icon", str(icon)]

    print("Building - this takes a minute or two...\n")
    rc = subprocess.call(cmd, cwd=HERE)
    if rc != 0:
        print("\nBuild failed.")
        return rc

    exe = HERE / "dist" / f"{NAME}.exe"
    if not exe.is_file():  # non-Windows build
        exe = HERE / "dist" / NAME

    print(f"\nBuilt {exe}  ({exe.stat().st_size / 1048576:.1f} MB)")
    if windowed:
        print("Opens in its own window. Needs the WebView2 runtime, which ships with")
        print("Windows 10 and 11 - older machines fall back to the browser by themselves.")
    if not setup:
        print("\nSend that ONE file to your friend. They double-click it, enter their")
        print("own domain and secret key in Settings, and they are set.")

    # running the .exe from dist/ leaves a config.json beside it - zipping the
    # folder at that point would hand over the secret key
    stray = exe.parent / "config.json"
    if stray.is_file():
        text = stray.read_text(encoding="utf-8")
        secrets = []
        if '"key": ""' not in text:
            secrets.append("your Anna's Archive key")
        if '"refresh_token"' in text:
            secrets.append("your Dropbox login")
        if '"api_key"' in text:
            secrets.append("your Gemini key")
        # "kindle" is the same block under the name it had before the rename
        if (('"koreader"' in text or '"kindle"' in text)
                and '"password": ""' not in text):
            secrets.append("your reader's SSH password")
        print("\n" + "!" * 70)
        print(f"! {stray} exists" +
              (" AND CONTAINS " + " AND ".join(secrets).upper() + "." if secrets else "."))
        print("! Send ONLY the .exe - never the folder, never that file.")
        print("!" * 70)
    else:
        print("\nDo NOT send config.json - it contains your secret key.")

    for junk in (HERE / "build", HERE / f"{NAME}.spec"):
        if junk.is_dir():
            shutil.rmtree(junk, ignore_errors=True)
        elif junk.is_file():
            junk.unlink()

    if setup:
        # Imported and called, not run as a second process: one interpreter, one
        # exit code. It also closes the trap in doing this by hand - every path
        # that fails above has already returned, so the installer cannot be
        # built from, and quietly hand out, the app .exe of a previous run.
        print("\n" + "-" * 70 + "\n")
        import build_installer
        return build_installer.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
