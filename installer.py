#!/usr/bin/env python3
"""
A small installer for KoBookies.

Puts the app in a folder of your choosing, optionally drops a shortcut on the
Desktop, and optionally starts it when it is done. Built by build_installer.py,
which packs the already-built KoBookies.exe inside this one.

Why a folder rather than a bare .exe on the Desktop: the app keeps its settings
in config.json beside itself, along with the download queue and its log. In a
folder of its own that is tidy, and the whole folder can be copied to another
computer with everything intact. Loose on the Desktop it would scatter three
files around.

The settings file deliberately stays outside the .exe. It holds the Anna's
Archive key, the Dropbox login, the Gemini key and the reader's SSH password -
baking it in would mean handing all of that to anyone you gave the app to.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_NAME = "KoBookies"
EXE_NAME = "KoBookies.exe"
FOLDER_NAME = "KoBookies"


def inside_a_folder_of_its_own(picked: str) -> Path:
    """
    Turn a folder someone chose into the folder the app should live in.

    The chooser hands back the folder you are standing in, so picking C:\\ would
    otherwise install to the root of the drive and scatter config.json, the log
    and the downloads folder across it. Unless what was picked is already named
    for the app, it gets a folder of its own inside.
    """
    path = Path(picked)
    if path.name.lower() == FOLDER_NAME.lower():
        return path
    return path / FOLDER_NAME


def is_drive_root(path: Path) -> bool:
    resolved = path.resolve()
    return resolved.parent == resolved


def payload() -> Path:
    """The app .exe carried inside this installer (or beside it, when testing)."""
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        packed = Path(bundled) / "payload" / EXE_NAME
        if packed.is_file():
            return packed
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent
    return here / EXE_NAME



def powershell() -> str:
    """
    PowerShell by its full path. A bare "powershell" is looked up in the
    program's own folder before System32, so a file planted beside the app
    could stand in for it; the full path cannot be stood in for that way.
    """
    import os
    full = (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
            / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return str(full) if full.is_file() else "powershell"

def default_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "Programs" / "KoBookies"


def desktop_dir() -> Path:
    """The real Desktop, which is not always under the home folder (OneDrive)."""
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "Desktop")
            candidate = Path(os.path.expandvars(raw))
            if candidate.is_dir():
                return candidate
        except (ImportError, OSError, ValueError):
            pass
    return Path.home() / "Desktop"


def make_shortcut(target: Path, where: Path, name: str) -> str:
    """
    Create a .lnk. Returns "" on success or a reason it could not.

    Done through the Windows scripting host rather than a library, so the
    installer needs nothing installed to work.
    """
    if sys.platform != "win32":
        return "shortcuts are a Windows thing"
    link = where / f"{name}.lnk"
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
        "$s.TargetPath = '%s';"
        "$s.WorkingDirectory = '%s';"
        "$s.Description = 'Search and download books';"
        "$s.Save()"
    ) % (str(link).replace("'", "''"), str(target).replace("'", "''"),
         str(target.parent).replace("'", "''"))
    try:
        done = subprocess.run(
            [powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=60,
            creationflags=0x08000000)          # no console flash
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)[:120]
    if done.returncode != 0 or not link.is_file():
        return (done.stderr or "the shortcut could not be created").strip()[:160]
    return ""


class Installer(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Install {APP_NAME}")
        self.resizable(False, False)
        self.configure(padx=18, pady=16)

        tk.Label(self, text=APP_NAME, font=("Segoe UI", 14, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        tk.Label(self, justify="left", wraplength=430, fg="#555",
                 text="It will be installed into its own folder, which keeps its "
                      "settings, queue and log together. Copy that folder to another "
                      "computer later and everything comes with it - except your keys "
                      "and passwords, which are locked to this Windows account and "
                      "have to be entered again there.").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(4, 14))

        tk.Label(self, text="Install into").grid(row=2, column=0, sticky="w")
        self.where = tk.StringVar(value=str(default_dir()))
        tk.Entry(self, textvariable=self.where, width=48).grid(
            row=3, column=0, columnspan=2, sticky="we", pady=(2, 0))
        ttk.Button(self, text="Browse…", command=self.browse).grid(
            row=3, column=2, sticky="e", padx=(8, 0), pady=(2, 0))

        self.shortcut = tk.BooleanVar(value=True)
        self.launch = tk.BooleanVar(value=True)
        ttk.Checkbutton(self, text="Create a shortcut on the Desktop",
                        variable=self.shortcut).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(14, 0))
        ttk.Checkbutton(self, text=f"Start {APP_NAME} when this finishes",
                        variable=self.launch).grid(
            row=5, column=0, columnspan=3, sticky="w")

        tk.Label(self, text="Moving from another computer? (keys and passwords will "
                            "need entering again)", fg="#555").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(14, 0))
        self.settings = tk.StringVar(value="")
        row = tk.Frame(self)
        row.grid(row=7, column=0, columnspan=3, sticky="we", pady=(2, 0))
        tk.Entry(row, textvariable=self.settings, width=40).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row, text="Bring settings…", command=self.pick_settings).pack(
            side="left", padx=(8, 0))

        self.status = tk.Label(self, text="", fg="#555", anchor="w",
                               wraplength=430, justify="left")
        self.status.grid(row=8, column=0, columnspan=3, sticky="we", pady=(14, 0))

        buttons = tk.Frame(self)
        buttons.grid(row=9, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        self.go = ttk.Button(buttons, text="Install", command=self.install)
        self.go.pack(side="left", padx=(8, 0))
        self.go.focus()

    def browse(self):
        current = Path(self.where.get() or Path.home())
        chosen = filedialog.askdirectory(
            # open at the parent, since the folder itself may not exist yet
            initialdir=str(current.parent if current.name.lower() == FOLDER_NAME.lower()
                           else current),
            title="Which folder should it go inside?", mustexist=False)
        if chosen:
            self.where.set(str(inside_a_folder_of_its_own(chosen)))

    def pick_settings(self):
        chosen = filedialog.askopenfilename(
            title="Choose the config.json you copied over",
            filetypes=[("Settings", "config.json *.json"), ("All files", "*.*")])
        if chosen:
            self.settings.set(chosen)

    def say(self, text: str):
        self.status.config(text=text)
        self.update_idletasks()

    def install(self):
        src = payload()
        if not src.is_file():
            messagebox.showerror(
                APP_NAME, f"The app is missing from this installer.\n\n"
                          f"Expected it at:\n{src}")
            return

        target = Path(self.where.get().strip() or default_dir())
        # a path typed by hand is taken as typed - but the root of a drive is
        # almost never meant, and would leave the app's files loose on it
        if is_drive_root(target) and not messagebox.askyesno(
                APP_NAME,
                f"Install straight into {target}?\n\n"
                f"The app keeps its settings, log and downloads folder beside "
                f"itself, so those would sit loose in the root of the drive. "
                f"Most people want {target / FOLDER_NAME} instead."):
            return

        self.go.config(state="disabled")
        try:
            self.say(f"Creating {target}…")
            target.mkdir(parents=True, exist_ok=True)
            exe = target / EXE_NAME

            self.say("Copying the app…")
            shutil.copy2(src, exe)

            brought = self.settings.get().strip()
            if brought:
                self.say("Bringing your settings across…")
                shutil.copy2(brought, target / "config.json")

            notes = []
            if self.shortcut.get():
                self.say("Making the Desktop shortcut…")
                why = make_shortcut(exe, desktop_dir(), APP_NAME)
                notes.append("Shortcut created." if not why
                             else f"No shortcut: {why}")

            if self.launch.get():
                self.say("Starting it…")
                subprocess.Popen([str(exe)], cwd=str(target))
                notes.append("Started.")
        except Exception as exc:
            self.go.config(state="normal")
            self.say("")
            messagebox.showerror(APP_NAME, f"Install failed:\n\n{exc}")
            return

        messagebox.showinfo(
            APP_NAME,
            f"Installed into:\n{target}\n\n" + "\n".join(notes) +
            "\n\nYour key and other settings live in config.json in that folder. "
            "Copy the whole folder to move to another computer - and do not send "
            "that file to anyone, it is your account.")
        self.destroy()


def main() -> int:
    if sys.platform != "win32":
        print("This installer is for Windows. Elsewhere, just run the .exe.")
        return 1
    Installer().mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
