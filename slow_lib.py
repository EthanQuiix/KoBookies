#!/usr/bin/env python3
"""
Slow downloads - the path that needs no account and no fast-download credits.

WHY THERE IS A BROWSER HERE AT ALL
----------------------------------
The archive sits behind DDoS-Guard, which was measured rather than guessed at:

  * a plain HTTP client gets 403 on every content page (/search, /md5/...),
    while the front page "/" is served to anyone;
  * curl_cffi impersonating Chrome's exact TLS fingerprint ALSO gets 403, so
    this is not TLS fingerprinting - it is a JavaScript challenge that has to
    actually run;
  * borrowing the cleared cookies into a plain client worked once and then
    stopped, so it is not something to depend on.

A real browser is therefore a requirement, not a preference. What follows is
built to use one as little, and as invisibly, as possible.

THE THREE IDEAS THAT MAKE IT BEARABLE
-------------------------------------
1. ALWAYS HEADFUL, USUALLY OFF-SCREEN. A headless browser is the single easiest
   thing for an anti-bot wall to spot, and Playwright cannot turn a headless
   window visible later - that is fixed at launch. So the browser is always a
   real one, parked far off-screen where nobody sees it. When a person really is
   needed it is moved on-screen, and afterwards moved back. No relaunching, no
   headless/headful guessing, and the window appears exactly when it must.

2. ONE BROWSER, MANY BOOKS. A session is opened once and reused, so a queue of
   twenty books starts one browser instead of twenty. The clearance it earns on
   the way in is then spent on every book that follows.

3. THE BROWSER ONLY FINDS THE LINK; REQUESTS MOVES THE BYTES. Once the countdown
   is done and the real file URL is known, the transfer is an ordinary streamed
   HTTP request with the browser's cookies - resumable, with honest progress,
   and the browser is free immediately. If the file host refuses that, the
   browser downloads it after all.

The one thing deliberately not automated is a captcha. When one appears the
window is brought forward and you are asked to solve it.
"""

from __future__ import annotations

import ctypes
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

import requests

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - the .exe always bundles it
    sync_playwright = None
    PlaywrightTimeout = PlaywrightError = Exception

# --------------------------------------------------------------------------- #
#  Timings and placement                                                       #
# --------------------------------------------------------------------------- #

WAIT_FOR_PAGE = 60_000          # milliseconds, one navigation
WAIT_FOR_HUMAN = 600           # seconds we will wait for a captcha to be solved
WAIT_FOR_BUTTON = 300          # seconds for a countdown to run down
CHALLENGE_WAIT = 40            # seconds to let the wall's own script finish
TRANSFER_TIMEOUT = 120         # seconds without a byte before giving up

# Far enough off-screen that no arrangement of monitors can show it. The window
# is real and rendering - only its position keeps it out of sight.
OFF_SCREEN = (-32000, -32000)
ON_SCREEN = (80, 60)
WINDOW_SIZE = (1100, 820)

# TEMPORARY, for watching what actually happens: leave the browser on screen the
# whole time instead of parking it out of sight. Set back to False to go quiet.
WATCH_BROWSER = False

# Automation markers an anti-bot wall reads: the switch Chromium starts with,
# the blink feature, and navigator.webdriver inside the page. All three are
# turned off - a driven browser that announces itself is the thing being blocked.
QUIET_ARGS = [
    "--disable-blink-features=AutomationControlled",
    # Chromium notices a window nobody can see and stops painting it. Parked
    # off-screen that means the page freezes mid-render, and moving it back on
    # screen shows a dead picture instead of a sign-in form. This keeps it
    # drawing wherever it happens to sit.
    "--disable-features=CalculateNativeWinOcclusion",
]
SKIP_DEFAULT_ARGS = ["--enable-automation"]
NO_WEBDRIVER = "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"

DEAD_LINKS = {"#", "", "javascript:void(0)", "javascript:"}

# a mirror that is simply down: no button now and none coming
DOWN_HINTS = (
    "bad gateway", "502", "503 service", "service unavailable",
    "504 gateway", "gateway time-out", "gateway timeout",
    "internal server error", "origin is unreachable", "web server is down",
    "no server is available", "temporarily unavailable",
)

# something only a person can answer
CAPTCHA_SELECTORS = (
    "iframe[src*='recaptcha']", "iframe[src*='hcaptcha']",
    "iframe[src*='challenges.cloudflare.com']", "iframe[title*='captcha' i]",
    ".g-recaptcha", ".h-captcha", "#turnstile-widget", "[data-sitekey]",
)
CAPTCHA_HINTS = (
    "verify you are human", "i'm not a robot", "confirm you are human",
    "are you a robot", "prove you are human", "complete the captcha",
    "security check",
)

# the wall itself, as opposed to a captcha inside it
WALL_HINTS = ("ddos-guard", "checking your browser", "just a moment")

COUNTDOWN_RE = re.compile(r"(\d{1,3})\s*(?:seconds?|secs?\b)", re.I)

LIMIT_HINTS = (
    "you have downloaded too", "too many downloads", "daily limit",
    "limit reached", "try again in", "wait a bit", "come back later",
)


class SlowError(RuntimeError):
    """Anything that went wrong, phrased for a person rather than a log."""


class RateLimited(SlowError):
    """The free allowance is spent - waiting is the only cure."""


class NeedsYou(SlowError):
    """A person was needed and did not arrive in time."""


class Walled(SlowError):
    """The site would not let even a real browser through."""


def available() -> str:
    """"" if slow downloads can run, otherwise why not."""
    if sync_playwright is None:
        return "This build has no browser engine, so slow downloads are unavailable."
    return ""


# --------------------------------------------------------------------------- #
#  Moving the window on and off screen (Windows)                               #
# --------------------------------------------------------------------------- #
#
# Playwright has no idea about window placement, so this is done through the OS.
# Everything here degrades to doing nothing off Windows, where the app does not
# ship anyway - the browser simply stays visible in that case.

_user32 = ctypes.windll.user32 if sys.platform == "win32" else None
SW_SHOW, SW_HIDE, SW_RESTORE = 5, 0, 9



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

def _edge_pids() -> set[int]:
    """Every msedge process id right now, so a new browser can be spotted."""
    if sys.platform != "win32":
        return set()
    import subprocess
    try:
        out = subprocess.run(
            [powershell(), "-NoProfile", "-Command",
             "Get-Process msedge -ErrorAction SilentlyContinue | "
             "Select-Object -ExpandProperty Id"],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return set()
    return {int(x) for x in out.split() if x.strip().isdigit()}


def _windows_of(pids: Iterable[int]) -> list[int]:
    """Top-level windows belonging to those processes."""
    if _user32 is None or not pids:
        return []
    wanted, found = set(pids), []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(hwnd, _):
        pid = ctypes.c_ulong()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in wanted or not _user32.GetWindowTextLengthW(hwnd):
            return True
        # A browser owns several top-level windows, most of them hidden helpers
        # that are invisible and disabled. Handing those to ShowWindow and
        # SetForegroundWindow put the focus on a window nobody can see, which is
        # why the real one looked alive and refused every click. Only the window
        # a person could actually use is wanted here.
        if not _user32.IsWindowVisible(hwnd) or not _user32.IsWindowEnabled(hwnd):
            return True
        kind = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(hwnd, kind, 64)
        if kind.value and not kind.value.startswith("Chrome_WidgetWin"):
            return True
        found.append(hwnd)
        return True

    try:
        _user32.EnumWindows(each, 0)
    except Exception:
        return []
    return found


HWND_TOP, HWND_TOPMOST, HWND_NOTOPMOST = 0, -1, -2
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040


def _place(hwnds: Iterable[int], x: int, y: int, front: bool) -> None:
    """
    Move windows, and when bringing one forward, really bring it forward.

    Windows will not simply let a background process take the foreground, so
    asking once tends to leave the window behind everything with only a taskbar
    button blinking. Lifting it topmost and immediately dropping it back gets it
    in front without leaving it pinned over everything else afterwards.
    """
    if _user32 is None:
        return
    for hwnd in hwnds:
        try:
            if front:
                _user32.ShowWindow(hwnd, SW_RESTORE)
                _user32.SetWindowPos(hwnd, ctypes.c_void_p(HWND_TOPMOST), x, y,
                                     WINDOW_SIZE[0], WINDOW_SIZE[1], SWP_SHOWWINDOW)
                _user32.SetWindowPos(hwnd, ctypes.c_void_p(HWND_NOTOPMOST), x, y,
                                     WINDOW_SIZE[0], WINDOW_SIZE[1], SWP_SHOWWINDOW)
                _user32.BringWindowToTop(hwnd)
                _user32.SetForegroundWindow(hwnd)
                _user32.FlashWindow(hwnd, True)
            else:
                _user32.ShowWindow(hwnd, SW_SHOW)
                _user32.SetWindowPos(hwnd, ctypes.c_void_p(HWND_TOP), x, y,
                                     WINDOW_SIZE[0], WINDOW_SIZE[1], SWP_NOACTIVATE)
        except Exception:
            pass                      # placement is a courtesy, never a failure


# --------------------------------------------------------------------------- #
#  One browser, used for as many books as you like                             #
# --------------------------------------------------------------------------- #

class SlowSession:
    """
    A live browser pointed at the archive.

    Built for one thread: Playwright's synchronous API belongs to the thread
    that created it, and the download worker is that thread. Use as a context
    manager so the browser is always closed:

        with SlowSession(domain, profile) as s:
            s.fetch_book(md5, out_dir, "Author - Title.epub")
    """

    def __init__(self, domain: str, profile_dir: Path,
                 on_status: Callable[[str], None] | None = None,
                 should_cancel: Callable[[], bool] | None = None,
                 allow_window: bool = True):
        self.domain = domain
        self.profile_dir = Path(profile_dir)
        self.on_status = on_status or (lambda text: None)
        self.should_cancel = should_cancel or (lambda: False)
        # when False the browser is never brought on screen, so anything
        # needing a person fails instead of waiting on someone who cannot see it
        self.allow_window = allow_window

        self._pw = None
        self._ctx = None
        self._page = None
        self._hwnds: list[int] = []
        self._warm = False
        self._shown = False

    # -- lifecycle ---------------------------------------------------------- #

    def __enter__(self) -> "SlowSession":
        why = available()
        if why:
            raise SlowError(why)
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        before = _edge_pids()
        self._say("opening the browser")
        self._pw = sync_playwright().start()
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(
                str(self.profile_dir),
                channel="msedge",
                # Never headless. It is the easiest thing for a wall to spot,
                # and a hidden window is achieved by placement instead.
                headless=False,
                accept_downloads=True,
                locale="en-US",
                chromium_sandbox=True,
                viewport={"width": 1280, "height": 900},
                args=[f"--window-position="
                      f"{(ON_SCREEN if WATCH_BROWSER else OFF_SCREEN)[0]},"
                      f"{(ON_SCREEN if WATCH_BROWSER else OFF_SCREEN)[1]}",
                      f"--window-size={WINDOW_SIZE[0]},{WINDOW_SIZE[1]}",
                      *QUIET_ARGS],
                ignore_default_args=SKIP_DEFAULT_ARGS,
            )
        except PlaywrightError as exc:
            self._stop_pw()
            raise SlowError(
                "Could not start the browser. Slow downloads use the Microsoft "
                f"Edge already on this computer. ({str(exc)[:140]})") from exc

        try:
            self._ctx.add_init_script(NO_WEBDRIVER)
        except Exception:
            pass                      # older Playwright; the flags still apply

        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        # give the window a moment to exist before hunting for it
        time.sleep(1.5)
        self._hwnds = _windows_of(_edge_pids() - before)
        self.hide_window()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        for shut in (getattr(self._ctx, "close", None),):
            try:
                if shut:
                    shut()
            except Exception:
                pass
        self._stop_pw()
        self._ctx = self._page = None
        self._hwnds = []

    def _stop_pw(self) -> None:
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None

    # -- being seen, or not ------------------------------------------------- #

    def show_window(self, why: str) -> None:
        """Bring the browser forward, because a person is needed."""
        if not self._shown:
            _place(self._hwnds, *ON_SCREEN, front=True)
            self._shown = True
        self._say(f"waiting for you - {why}")

    def hide_window(self) -> None:
        """Put it back out of sight - unless we are watching it work."""
        if WATCH_BROWSER:
            return
        _place(self._hwnds, *OFF_SCREEN, front=False)
        self._shown = False

    # -- plumbing ----------------------------------------------------------- #

    def _say(self, text: str) -> None:
        self.on_status(text)

    def _stop_if_cancelled(self) -> None:
        if self.should_cancel():
            raise SlowError("cancelled")

    def _text(self) -> str:
        try:
            return (self._page.text_content("body") or "")[:8000].lower()
        except Exception:
            return ""

    def _title(self) -> str:
        try:
            return (self._page.title() or "").lower()
        except Exception:
            return ""

    def _looks_walled(self) -> bool:
        title, body = self._title(), self._text()
        return (any(h in title for h in WALL_HINTS)
                or (len(body) < 400 and any(h in body for h in WALL_HINTS)))

    def _diagnose(self) -> tuple[str, str]:
        """
        What is on screen: ("down"|"limit"|"captcha"|"wall"|"countdown"|"", detail).

        Waiting only makes sense when there is something to wait for. A mirror
        answering Bad Gateway will never show a button; a captcha is not a
        countdown. Telling them apart is the difference between a useful message
        and five minutes of silence.
        """
        body = self._text()
        if any(h in body for h in DOWN_HINTS):
            return "down", next(h for h in DOWN_HINTS if h in body)
        if any(h in body for h in LIMIT_HINTS):
            return "limit", ""
        for selector in CAPTCHA_SELECTORS:
            try:
                if self._page.locator(selector).count():
                    return "captcha", ""
            except Exception:
                continue
        if any(h in body for h in CAPTCHA_HINTS):
            return "captcha", ""
        if self._looks_walled():
            return "wall", ""
        hit = COUNTDOWN_RE.search(body)
        if hit:
            return "countdown", hit.group(1)
        return "", ""

    def _settle(self, seconds: int = CHALLENGE_WAIT) -> bool:
        """Wait for the wall's own script to finish and hand over the real page."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._stop_if_cancelled()
            if not self._looks_walled() and len(self._text()) > 400:
                return True
            time.sleep(1.5)
        return False

    # -- navigation --------------------------------------------------------- #

    def warm_up(self) -> None:
        """
        Clear the wall on the front page before asking for anything else.

        Measured: going straight to a content URL is refused, while the front
        page is served and its challenge sets the cookies that make everything
        afterwards work. Arriving the way a person would is the whole trick.
        """
        if self._warm:
            return
        self._say("saying hello to the site")
        self._page.goto(f"https://{self.domain}/", wait_until="domcontentloaded",
                        timeout=WAIT_FOR_PAGE)
        if not self._settle():
            self._solve_wall_by_hand()
        self._warm = True

    def open(self, url: str, saying: str, tries: int = 3) -> Any:
        """
        Navigate, waiting out the wall, and hand back the response.

        A first 403 is usually the challenge itself rather than a refusal: its
        script runs and the next ask is served. Treating that first 403 as "this
        book has no free copy" is exactly the mistake this used to make.
        """
        self.warm_up()
        last = ""
        for attempt in range(1, tries + 1):
            self._stop_if_cancelled()
            self._say(saying if attempt == 1
                      else f"{saying} - try {attempt} of {tries}")
            try:
                answer = self._page.goto(url, wait_until="domcontentloaded",
                                         timeout=WAIT_FOR_PAGE)
            except PlaywrightTimeout as exc:
                last = str(exc).splitlines()[0][:80]
                continue
            except PlaywrightError as exc:
                if "ERR_NAME_NOT_RESOLVED" in str(exc):
                    raise SlowError(
                        f"Could not find “{self.domain}”. Check the domain in "
                        f"Settings, or your internet connection.") from exc
                last = str(exc).splitlines()[0][:80]
                continue

            code = answer.status if answer is not None else 0
            if code == 429:
                raise RateLimited(
                    "The site is turning requests away for now (too many "
                    "already). It eases off; the queue keeps the rest.")
            if code >= 500:
                last = f"the site answered {code}"
                time.sleep(2 * attempt)
                continue
            if code in (401, 403) or self._looks_walled():
                last = f"the site answered {code}"
                self._say("the site is checking the browser")
                if self._settle():
                    continue          # cleared; ask again and it should be served
                if attempt >= tries:
                    self._solve_wall_by_hand()
                continue
            return answer

        raise Walled(
            f"“{self.domain}” would not serve that page ({last or 'no answer'}). "
            f"Its check is refusing us just now - it is worth trying again later.")

    def html_of(self, url: str, saying: str) -> str:
        """
        The HTML a plain request would have received.

        Read from the response body, never the rendered page: the site builds
        its result rows in the browser, so scraping the screen gives every row
        the same title.
        """
        answer = self.open(url, saying)
        html = answer.text()
        if not html or len(html) < 500:
            raise Walled("the site returned an empty page")
        return html

    # -- when a person is genuinely needed ---------------------------------- #

    def _solve_wall_by_hand(self) -> None:
        """Show the window so the wall can be satisfied, then hide it again."""
        if not self.allow_window:
            raise Walled(
                "the site wants to check the browser, and the window is not "
                "allowed on screen to let you answer it")
        self.show_window("the site is asking to check the browser")
        deadline = time.monotonic() + WAIT_FOR_HUMAN
        try:
            while time.monotonic() < deadline:
                self._stop_if_cancelled()
                if not self._looks_walled() and len(self._text()) > 400:
                    self._say("thank you - carrying on")
                    return
                time.sleep(2)
            raise Walled("the site's check was not cleared in time")
        finally:
            self.hide_window()

    def _solve_captcha_by_hand(self) -> None:
        """Show the window for a captcha, wait for it to go, then hide."""
        if not self.allow_window:
            raise NeedsYou("a captcha is waiting and the window cannot be shown")
        self.show_window("there is a captcha to solve")
        deadline = time.monotonic() + WAIT_FOR_HUMAN
        try:
            while time.monotonic() < deadline:
                self._stop_if_cancelled()
                if self._diagnose()[0] != "captcha":
                    self._say("thank you - carrying on")
                    return
                time.sleep(2)
            raise NeedsYou("the captcha was not solved in time")
        finally:
            self.hide_window()

    # -- finding the download ----------------------------------------------- #

    def _real_link(self, text: str = "", href: str = "") -> Any:
        """
        The first link that actually goes somewhere.

        The page is full of buttons pointing at "#" for options you do not have,
        so taking the first match blindly lands on one of those every time.
        """
        wanted = []
        if text:
            wanted.append(f"a:has-text('{text}')")
        if href:
            wanted.append(f"a[href*='{href}']")
        try:
            found = self._page.locator(", ".join(wanted)).all()
        except PlaywrightError:
            return None
        for link in found:
            try:
                target = link.get_attribute("href")
            except PlaywrightError:
                continue
            if target and target not in DEAD_LINKS:
                return link
        return None

    def _absolute(self, href: str) -> str:
        if href.startswith("/"):
            from urllib.parse import urlparse
            parts = urlparse(self._page.url)
            return f"{parts.scheme}://{parts.netloc}{href}"
        return href

    def _file_link(self) -> str:
        """
        The address of the actual file, if the page is showing it yet.

        The mirror puts the real link on the page once the countdown is done -
        an ordinary anchor pointing at the partner host. Reading its href is
        far steadier than clicking and hoping a download event arrives: the
        link may open in a new tab, in which case the event never reaches the
        page we are watching. This also means the browser is finished the
        moment the link appears.
        """
        try:
            found = self._page.eval_on_selector_all(
                "a[href]",
                """els => els.map(e => [e.getAttribute('href') || '',
                                        (e.innerText || '').trim().slice(0, 40)])""")
        except Exception:
            return ""

        here = self.domain.lower()
        best = ""
        for href, text in found:
            if not href.lower().startswith("http"):
                continue
            low, words = href.lower(), text.lower()
            # the file lives on a partner host, not on the archive itself
            if here in low:
                continue
            looks_like_a_file = any(
                f".{ext}" in low for ext in
                ("epub", "pdf", "mobi", "azw3", "azw", "djvu", "fb2", "cbz", "cbr"))
            offers_it = ("download" in words or words == "get"
                         or "get.php" in low)
            if looks_like_a_file and offers_it:
                return href           # named and shaped right: certainly it
            if looks_like_a_file and not best:
                best = href           # shaped right: keep as a fallback
        return best

    def _wait_for_file_link(self) -> str:
        """
        Wait for the mirror to hand over the link, saying what is holding it up.

        Every poll looks at the page rather than assuming: a dead mirror is
        given up on at once, a captcha brings the window forward, and a
        countdown is reported with the seconds still on it.
        """
        deadline = time.monotonic() + WAIT_FOR_BUTTON
        said = ""
        while time.monotonic() < deadline:
            self._stop_if_cancelled()
            href = self._file_link()
            if href:
                return href

            kind, detail = self._diagnose()
            if kind == "down":
                raise SlowError(
                    f"That mirror is down right now ({detail}). Nothing to wait "
                    f"for - worth trying this book again later.")
            if kind == "limit":
                raise RateLimited(
                    "The free mirror says you have had your share for now. It "
                    "refills over a few hours; the queue keeps the rest.")
            if kind == "captcha":
                self._solve_captcha_by_hand()
                said = ""
                continue
            if kind == "wall":
                self._solve_wall_by_hand()
                said = ""
                continue

            now = (f"counting down - {detail}s left" if kind == "countdown"
                   else "waiting for the mirror")
            if now != said:
                said = now
                self._say(now)
            time.sleep(1.5)

        raise SlowError(
            "The mirror never offered the file. It may be having trouble; this "
            "book is worth trying again later.")

    # -- moving the bytes --------------------------------------------------- #

    def _cookies_for(self, url: str) -> dict[str, str]:
        try:
            return {c["name"]: c["value"] for c in self._ctx.cookies(url)}
        except Exception:
            return {}

    def _user_agent(self) -> str:
        try:
            return self._page.evaluate("() => navigator.userAgent")
        except Exception:
            return ""

    def _stream(self, url: str, dest: Path,
                on_progress: Callable[[int, int], None] | None) -> bool:
        """
        Fetch the file with an ordinary streamed request, resuming if we can.

        The browser has done the hard part by now - cleared the wall, sat out
        the countdown and revealed the real address. Actually moving the bytes
        is something requests does better: resumable, honest progress, and the
        browser is free the moment this starts.

        Returns False if the file host refuses us, so the caller can fall back
        to letting the browser fetch it.
        """
        part = dest.with_suffix(dest.suffix + ".part")
        have = part.stat().st_size if part.is_file() else 0
        headers = {
            "User-Agent": self._user_agent() or "Mozilla/5.0",
            "Referer": f"https://{self.domain}/",
            "Accept": "*/*",
        }
        if have:
            headers["Range"] = f"bytes={have}-"

        try:
            with requests.get(url, headers=headers, cookies=self._cookies_for(url),
                              stream=True, timeout=TRANSFER_TIMEOUT,
                              allow_redirects=True) as answer:
                if answer.status_code in (401, 403, 429) or answer.status_code >= 500:
                    return False
                if have and answer.status_code == 200:
                    have = 0          # server ignored the range; start over
                    part.unlink(missing_ok=True)
                answer.raise_for_status()

                total = int(answer.headers.get("Content-Length") or 0) + have
                # a wall page is small and HTML; a book is neither
                kind = (answer.headers.get("Content-Type") or "").lower()
                if "text/html" in kind and total and total < 100_000:
                    return False

                done = have
                with open(part, "ab" if have else "wb") as fh:
                    for chunk in answer.iter_content(chunk_size=262_144):
                        self._stop_if_cancelled()
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done += len(chunk)
                        if on_progress:
                            on_progress(done, total or done)
        except SlowError:
            raise
        except Exception:
            return False

        if not part.is_file() or part.stat().st_size == 0:
            return False
        part.replace(dest)
        return True

    def _free_name(self, out_dir: Path, filename: str) -> Path:
        """A name that is not already taken."""
        dest = out_dir / filename
        stem, suffix, n = dest.stem, dest.suffix, 2
        while dest.exists():
            dest = out_dir / f"{stem} ({n}){suffix}"
            n += 1
        return dest

    def _save(self, href: str, out_dir: Path, filename: str,
              on_progress: Callable[[int, int], None] | None) -> Path:
        """
        Fetch the file, preferring an ordinary request over the browser.

        The browser has done everything only it can do - cleared the wall, sat
        out the countdown, and revealed the address. Moving the bytes is
        something requests does better, and it leaves the browser free at once.
        Only if the file host turns that away do we ask the browser to fetch it.
        """
        dest = self._free_name(out_dir, filename)
        self._say("downloading")
        if self._stream(href, dest, on_progress):
            return dest

        self._say("the file host refused a plain request - using the browser")
        try:
            with self._page.expect_download(timeout=WAIT_FOR_PAGE * 3) as caught:
                self._page.evaluate("u => { window.location.href = u; }", href)
            download = caught.value
            download.save_as(str(dest))
        except PlaywrightTimeout as exc:
            raise SlowError(
                "The mirror offered a link but nothing came of it. The file host "
                "may be busy; this book is worth trying again later.") from exc
        if on_progress:
            size = dest.stat().st_size if dest.is_file() else 0
            on_progress(size, size)
        return dest

    # -- one book, start to finish ------------------------------------------ #

    def fetch_book(self, md5: str, out_dir: Path, filename: str,
                   on_progress: Callable[[int, int], None] | None = None) -> Path:
        """Fetch one book by md5, saving it as `filename`. Returns where it landed."""
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        self.open(f"https://{self.domain}/md5/{md5}", "opening the book's page")

        slow = self._real_link(text="Slow Partner Server")
        libgen = self._real_link(text="Libgen", href="libgen")

        if slow is None and libgen is None:
            kind, _ = self._diagnose()
            if kind == "limit":
                raise RateLimited(
                    "The archive is not offering a free download for this book "
                    "just now - usually the day's free allowance. It refills.")
            raise SlowError(
                "No free mirror was offered for this book. Some records only "
                "have fast downloads, and some have no working mirror at all.")

        if slow is not None:
            self.open(self._absolute(slow.get_attribute("href")),
                      "going to the free mirror")
            if self._diagnose()[0] == "limit":
                raise RateLimited(
                    "The free mirror says you have had your share for now. It "
                    "refills over a few hours; the queue keeps the rest.")
        else:
            self.open(self._absolute(libgen.get_attribute("href")),
                      "no archive mirror - trying Libgen")

        href = self._wait_for_file_link()
        return self._save(href, out_dir, filename, on_progress)


# --------------------------------------------------------------------------- #
#  The two ways the app asks for something                                     #
# --------------------------------------------------------------------------- #

def page_html(url: str, profile_dir: Path, show_window: bool = True,
              on_status: Callable[[str], None] | None = None) -> str:
    """
    One page of HTML, fetched through a browser nobody has to look at.

    Used when the wall turns an ordinary search request away. There is nothing
    to configure: the browser is always real and always off-screen, and
    show_window only says whether it may come forward if a person is needed.
    """
    from urllib.parse import urlsplit
    domain = urlsplit(url).netloc
    with SlowSession(domain, profile_dir, on_status=on_status,
                     allow_window=show_window) as session:
        return session.html_of(url, "asking the site through a browser")


class SlowDownloader:
    """
    One book, for callers that want a single download and nothing kept open.

    A queue is better served by holding a SlowSession open across the whole run
    - one browser for twenty books rather than twenty browsers.
    """

    def __init__(self, domain: str, profile_dir: Path,
                 on_status: Callable[[str], None] | None = None,
                 should_cancel: Callable[[], bool] | None = None,
                 show_window: bool = True):
        self.domain = domain
        self.profile_dir = Path(profile_dir)
        self.on_status = on_status
        self.should_cancel = should_cancel
        self.show_window = show_window

    def fetch(self, md5: str, out_dir: Path, filename: str,
              on_progress: Callable[[int, int], None] | None = None) -> Path:
        why = available()
        if why:
            raise SlowError(why)
        with SlowSession(self.domain, self.profile_dir,
                         on_status=self.on_status,
                         should_cancel=self.should_cancel,
                         allow_window=self.show_window) as session:
            return session.fetch_book(md5, Path(out_dir), filename, on_progress)
