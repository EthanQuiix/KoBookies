#!/usr/bin/env python3
"""
Build dist/KoBookiesSetup.exe - the installer, with the app inside it.

    python build.py            first, to make the app
    python build_installer.py  then, to wrap it

The result is one file you can send to someone. They run it, pick a folder, tick
whether they want a Desktop shortcut and whether to start it straight away, and
that is the whole install. Nothing goes in the registry and there is no
uninstaller: deleting the folder removes it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_EXE = HERE / "dist" / "KoBookies.exe"
NAME = "KoBookiesSetup"


def main() -> int:
    if not APP_EXE.is_file():
        print(f"! {APP_EXE.name} is not built yet.")
        print("  Run:  python build.py")
        return 1

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("PyInstaller is not installed. Installing the pinned build tools now...")
        if subprocess.call([sys.executable, "-m", "pip", "install", "--require-hashes",
                            "-r", str(HERE / "requirements-build.txt")]):
            return 1

    # the app .exe rides along as data; installer.py unpacks it from payload/
    staging = Path(tempfile.mkdtemp(prefix="kobookies-setup-"))
    try:
        (staging / "payload").mkdir()
        shutil.copy2(APP_EXE, staging / "payload" / APP_EXE.name)

        cmd = [
            sys.executable, "-m", "PyInstaller",
            "--onefile",
            "--name", NAME,
            "--windowed",                       # it has a window of its own
            "--add-data", f"{staging / 'payload'}{os.pathsep}payload",
            "--noconfirm",
            "--clean",
            str(HERE / "installer.py"),
        ]
        icon = HERE / "icon.ico"
        if icon.is_file():
            cmd[-1:-1] = ["--icon", str(icon)]

        print(f"Wrapping {APP_EXE.name} ({APP_EXE.stat().st_size / 1048576:.1f} MB)"
              " - this takes a minute or two...\n")
        if subprocess.call(cmd, cwd=HERE):
            print("\nBuild failed.")
            return 1
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    setup = HERE / "dist" / f"{NAME}.exe"
    if not setup.is_file():
        setup = HERE / "dist" / NAME
    print(f"\nBuilt {setup}  ({setup.stat().st_size / 1048576:.1f} MB)")
    print("\nSend that one file. It installs into a folder of their choosing,")
    print("with the Desktop shortcut and start-now boxes both ticked by default.")
    print("\nNothing secret is inside it - config.json is created on their machine")
    print("when they enter their own key.")

    for junk in (HERE / "build", HERE / f"{NAME}.spec"):
        if junk.is_dir():
            shutil.rmtree(junk, ignore_errors=True)
        elif junk.is_file():
            junk.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
