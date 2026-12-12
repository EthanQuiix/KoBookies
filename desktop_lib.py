#!/usr/bin/env python3
"""
The native app window.

pywebview draws a real OS window and hosts the page inside the system web view
- WebView2 on Windows, WebKit on macOS and Linux - so the entire Flask UI is
reused unchanged; only the frame around it differs from a browser tab.

Everything here degrades to nothing when pywebview is not installed: available()
returns False and webapp.py opens a browser instead. Nothing else in the app
imports pywebview, so that is the only fallback anyone has to reason about.
"""

from __future__ import annotations

import sys
from typing import Any, Callable

try:
    import webview
except ImportError:  # not installed, or no GUI toolkit underneath it
    webview = None  # type: ignore[assignment]

if webview is not None:
    try:  # pywebview 5.4+
        from webview import FileDialog
        FOLDER, OPEN = FileDialog.FOLDER, FileDialog.OPEN
    except ImportError:  # older releases, where these were bare constants
        FOLDER, OPEN = webview.FOLDER_DIALOG, webview.OPEN_DIALOG

TITLE = "Shelfwright"
SIZE = (1500, 950)          # roomy enough for a long queue beside the results
MIN_SIZE = (900, 620)
MARGIN = 80                 # leave the taskbar and a little desk showing


def window_size() -> tuple[int, int]:
    """
    How big to open, without running off a smaller screen.

    A fixed size big enough to be comfortable on a large monitor is bigger than
    some laptops have, so ask the screen first and only take what fits. If the
    toolkit will not say, the fixed size stands - it did before.
    """
    try:
        screen = webview.screens[0]
        wide = max(MIN_SIZE[0], min(SIZE[0], screen.width - MARGIN))
        tall = max(MIN_SIZE[1], min(SIZE[1], screen.height - MARGIN))
        return wide, tall
    except Exception:
        return SIZE

BOOK_TYPES = (
    "Books (*.epub;*.pdf;*.mobi;*.azw3;*.azw;*.djvu;*.cbz;*.cbr;*.fb2;*.txt)",
    "All files (*.*)",
)

_window: Any = None


def available() -> bool:
    """Whether an app window can be opened at all."""
    return webview is not None


def window() -> Any:
    """The live window - None before run() is called and after it returns."""
    return _window


def run(url: str, on_closing: Callable[[], bool] | None = None,
        debug: bool = False) -> None:
    """
    Open the window and block until the user closes it.

    This has to be called on the main thread, because every GUI toolkit under
    pywebview insists on owning it. Flask therefore runs on a daemon thread and
    is torn down with the process the moment this returns - the same bargain as
    the console build, where closing the window stopped the server too.

    on_closing is asked before the window shuts; returning False vetoes it,
    which is how a download in progress gets a chance to object.
    """
    global _window
    # by name, never by position: the third positional argument of
    # create_window is `html`, so passing the size positionally quietly builds a
    # window with a number for its content and shows you a black rectangle
    wide, tall = window_size()
    _window = webview.create_window(
        TITLE, url, width=wide, height=tall, min_size=MIN_SIZE)
    if on_closing is not None:
        _window.events.closing += on_closing
    try:
        # private mode: the window keeps no cache, cookies or history on disk.
        # It is pywebview's default today; stated so an upgrade cannot change it
        webview.start(debug=debug, private_mode=True)
    finally:
        _window = None


def confirm(title: str, message: str) -> bool:
    """Native yes/no box. Says yes when the dialog is unavailable, so a missing
    feature can never trap the user in a window they cannot close."""
    win = _window
    if win is None or not hasattr(win, "create_confirmation_dialog"):
        return True
    try:
        return bool(win.create_confirmation_dialog(title, message))
    except Exception:
        return True


def pick_folder(initial: str) -> str:
    """The OS folder chooser, owned by our window. Raises if pywebview cannot
    show it, which the caller treats as a signal to use its own chooser."""
    chosen = _window.create_file_dialog(FOLDER, directory=initial or "")
    return chosen[0] if chosen else ""


def pick_files(initial: str) -> list[str]:
    """The OS file chooser, multi-select. Raises as pick_folder does."""
    chosen = _window.create_file_dialog(
        OPEN, directory=initial or "", allow_multiple=True, file_types=BOOK_TYPES)
    return list(chosen or ())


def alert(title: str, message: str) -> bool:
    """
    Show a plain error box without needing a window.

    A windowed build that dies during startup has no console to print to and no
    pywebview window yet, so the crash would be completely silent. Returns
    whether the message actually reached a screen.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)  # MB_ICONERROR
        return True
    except Exception:
        return False
