"""
Goodreads, driven through a real browser window.

Goodreads answers a headless browser with an empty holding page (HTTP 202) - it
will not even see its own saved sign-in - and a plain HTTP client with nothing
useful at all. Measured, not assumed. So the browser here is always a real one.

It is simply kept out of sight: parked far off-screen, exactly as slow downloads
do it, and brought forward only for the one thing nobody else can do - signing
in. Afterwards it goes back. Signing in is remembered in a profile folder of its
own, so you are asked at most once.

Nothing here writes to your profile except set_shelf() and set_progress(), and
both refuse to run until sign-in has been confirmed.
"""
from __future__ import annotations

import difflib
import re
import time
from pathlib import Path
from typing import Any, Callable

import slow_lib

HOME = "https://www.goodreads.com"
WAIT_FOR_PAGE = 60_000
WAIT_FOR_SIGN_IN = 600_000      # ten minutes; signing in is done by hand
SETTLE_SECONDS = 25             # how long to let the holding page clear

# the holding page: a 202 with nothing in it, which becomes the real page once
# the browser has satisfied whatever it is checking
WALL_CODES = {202, 429, 503}

SHELVES = {
    "reading": "currently-reading",
    "finished": "read",
    "want": "to-read",
}
# what a "gave up on it" shelf tends to be called, when someone has made one
ABANDONED_NAMES = ("abandoned", "did-not-finish", "dnf", "did not finish",
                   "unfinished", "gave-up", "set-aside")


# Below this, a percentage has not really moved. Every progress update is a post
# on your public feed, so drift of a page or two is not worth announcing.
PROGRESS_EPSILON = 0.01


class GoodreadsError(RuntimeError):
    """Something went wrong that is worth showing to the user."""


class NotSignedIn(GoodreadsError):
    """The saved profile is not signed in (any more)."""


class Walled(GoodreadsError):
    """Goodreads served the holding page and never let go of it."""


def available() -> str:
    """Empty when a browser can be driven, else why not. Same engine as downloads."""
    return slow_lib.available()


def normalise(text: str) -> str:
    """Squash a title or author down to what is worth comparing."""
    text = (text or "").lower()
    text = re.sub(r"\(.*?\)|\[.*?\]", " ", text)        # (Mistborn, #1), [Kindle]
    text = re.sub(r"\b(the|a|an|and|of|vol|volume|book)\b", " ", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(text.split())


# Editions that are not the book: cash-in summaries, study guides and audio
# adaptations all carry the real title, so on title alone they score perfectly.
# Searching "Project Hail Mary" really does return three summaries above the
# novel, and "[Dramatized Adaptation]" ties with the book it adapts.
NOT_THE_BOOK = (
    "summary", "study guide", "analysis of", "sparknotes", "companion",
    "dramatized", "dramatised", "adaptation", "boxed set", "box set",
    "trilogy", "collection", "omnibus", "abridged", "workbook", "review of",
    "conversation starters", "articles on",
)
JUNK_PENALTY = 0.35


def penalty(raw_title: str) -> float:
    """How much to dock a row for looking like a spin-off rather than the book."""
    low = (raw_title or "").lower()
    return JUNK_PENALTY if any(mark in low for mark in NOT_THE_BOOK) else 0.0


def score(want_title: str, want_author: str, row: dict[str, Any]) -> float:
    """
    How well a Goodreads row answers the book we are holding, 0-1.

    Title carries the weight; the author breaks ties and rescues a title that
    has been shortened or subtitled differently on one side. Spin-offs are
    docked, because they are worded to look exactly like the real thing.
    """
    raw = row.get("title", "")
    title = difflib.SequenceMatcher(
        None, normalise(want_title), normalise(raw)).ratio()
    # Only weigh the author when both sides have one. A shelf listing gives the
    # title alone, and docking it for an author it never carried pushed correct
    # matches below the floor.
    if want_author and (row.get("author") or "").strip():
        author = difflib.SequenceMatcher(
            None, normalise(want_author), normalise(row["author"])).ratio()
        base = title * 0.75 + author * 0.25
    else:
        base = title
    return round(max(0.0, base - penalty(raw)), 4)


def book_id_from(href: str) -> str:
    """'/book/show/68428.Mistborn?from_search=true' -> '68428'."""
    hit = re.search(r"/book/show/(\d+)", href or "")
    return hit.group(1) if hit else ""


# --------------------------------------------------------------------------- #
#  What the app remembers between syncs                                        #
# --------------------------------------------------------------------------- #

def load_map(path: Path) -> dict[str, Any]:
    """The confirmed book ids and what was last written for each."""
    import json
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"books": {}}
    books = data.get("books")
    return {"books": books if isinstance(books, dict) else {}}


def save_map(path: Path, data: dict[str, Any]) -> None:
    import json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def shelf_for(status: str, abandoned_shelf: str = "") -> str:
    """
    Which Goodreads shelf a KOReader status means. Empty means "leave alone".

    Unread is deliberately nothing: a book sitting on the reader unopened is not
    a statement of intent, and shelving every one would add dozens of books to a
    profile in a single press. Set aside has no standard shelf, so it is only
    written when the reader keeps a custom one.
    """
    if status == "reading":
        return SHELVES["reading"]
    if status == "finished":
        return SHELVES["finished"]
    if status == "abandoned":
        return abandoned_shelf or ""
    return ""


def what_to_do(status: str, percent: float, shelf_now: str,
               last_percent: float | None = None,
               abandoned_shelf: str = "") -> dict[str, Any]:
    """
    What one book needs on Goodreads - or nothing at all.

    Compares where the book actually sits on Goodreads with where the reader
    says it should be, so a book already on the right shelf at the right place
    is left alone rather than posted about again.
    """
    want = shelf_for(status, abandoned_shelf)
    out: dict[str, Any] = {"shelf": "", "progress": None, "why": "",
                           "nothing": False}
    if not want:
        out["nothing"] = True
        out["why"] = ("not started" if status == "unread"
                      else "no Goodreads shelf for “set aside”")
        return out

    said = []
    if shelf_slug(shelf_now) != want:
        out["shelf"] = want
        said.append("shelve as " + want)

    # a finished book needs no percentage: Goodreads takes "read" to mean the end
    if status == "reading":
        moved = last_percent is None or abs(last_percent - percent) >= PROGRESS_EPSILON
        if moved and percent > 0:
            out["progress"] = percent
            said.append(f"progress {round(percent * 100)}%")

    out["why"] = " and ".join(said)
    out["nothing"] = not said
    if out["nothing"]:
        out["why"] = "already up to date"
    return out


# Two of the three built-in shelves are filed under the name they show; this one
# is not, and matching a menu item by its label would quietly never fire.
SHELF_ALIASES = {"want-to-read": "to-read"}


def shelf_slug(display: str) -> str:
    """
    Turn a shelf as it is shown into the name Goodreads files it under.

        "Did Not Finish ‎(0)"  ->  "did-not-finish"

    The list on My Books carries the book count and an invisible left-to-right
    mark, neither of which is part of the shelf's name.
    """
    text = (display or "")
    text = text.replace("\u200e", "").replace("\u200f", "")   # direction marks (LRM, RLM)
    text = re.sub(r"\s*\(\d+\)\s*$", "", text)                # the book count
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return SHELF_ALIASES.get(text, text)


def pick_abandoned_shelf(shelves: list[str]) -> str:
    """
    The reader's own did-not-finish shelf, if they keep one, as its slug.

    Takes shelves however they are written - "Did Not Finish (0)" off the page,
    or "did-not-finish" already tidied - because both turn up.
    """
    for shelf in shelves or []:
        slug = shelf_slug(shelf)
        if slug and (slug in ABANDONED_NAMES or slug.replace("-", " ") in ABANDONED_NAMES):
            return slug
    return ""


class Goodreads:
    """
    A signed-in Goodreads window.

    Use as a context manager - the browser is opened once and every call reuses
    it, because opening a window per book would be unbearable.
    """

    def __init__(self, profile_dir: Path,
                 on_status: Callable[[str], None] | None = None,
                 show_window: bool = True):
        self.profile_dir = Path(profile_dir)
        self.on_status = on_status
        # whether the window may ever come forward. Not named
        # show_window: that is the method that does it, and an
        # attribute of the same name would quietly shadow it.
        self.allow_window = show_window
        self._pw = None
        self._ctx = None
        self._page = None
        self._hwnds: list[int] = []
        self._shown = False

    # ---------------------------------------------------------------- setup --
    def __enter__(self) -> "Goodreads":
        self._start(visible=getattr(slow_lib, "WATCH_BROWSER", False))
        return self

    def _start(self, visible: bool) -> None:
        """
        Open the browser, either where you can see it or well out of the way.

        Whether the window is visible is decided here, at launch, and never
        changed afterwards. Moving a window that started off-screen does not
        work: Chromium stops painting a window nobody can see, so it arrives
        frozen mid-render however carefully it is placed. Being born on screen
        is the only way it is reliably alive.
        """
        from playwright.sync_api import sync_playwright
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        before = slow_lib._edge_pids()
        self._pw = sync_playwright().start()
        where = slow_lib.ON_SCREEN if visible else slow_lib.OFF_SCREEN
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(self.profile_dir),
            channel="msedge",
            # Never headless. Measured: Goodreads refuses a headless browser
            # outright - 403, and it will not even see its own saved sign-in.
            headless=False,
            chromium_sandbox=True,
            viewport={"width": 1280, "height": 900},
            args=[f"--window-position={where[0]},{where[1]}",
                  f"--window-size={slow_lib.WINDOW_SIZE[0]},"
                  f"{slow_lib.WINDOW_SIZE[1]}",
                  "--disable-features=CalculateNativeWinOcclusion"],
        )
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        time.sleep(1.5)
        self._hwnds = slow_lib._windows_of(slow_lib._edge_pids() - before)
        self._shown = visible
        # A visible window is left completely alone. It was launched where it
        # should be, and Chromium gives it out normal and interactive; pushing
        # it about with SetWindowPos, topmost toggles and flashes afterwards is
        # what left it looking alive but refusing every click.
        #
        # A hidden one does need moving: Windows will not honour a launch
        # position that far off the desktop and clamps it back onto a monitor.
        if not visible:
            slow_lib._place(self._hwnds, *slow_lib.OFF_SCREEN, front=False)

    def _shutdown(self) -> None:
        """Close the browser but keep the session usable - the profile persists."""
        for stop in (getattr(self._ctx, "close", None),
                     getattr(self._pw, "stop", None)):
            try:
                if stop:
                    stop()
            except Exception:
                pass
        self._ctx = self._page = self._pw = None
        self._hwnds = []

    def _reopen(self, visible: bool) -> None:
        """
        Swap the browser for one launched the other way round.

        Cheap, because the profile folder carries everything across - including
        a sign-in that has just been completed.
        """
        self._shutdown()
        time.sleep(0.8)                 # let the old process let go of the profile
        self._start(visible=visible)

    # -- being seen, or not ------------------------------------------------ #

    def show_window(self, why: str) -> None:
        """Bring the window forward, because only a person can do this bit."""
        if not self._shown:
            slow_lib._place(self._hwnds, *slow_lib.ON_SCREEN, front=True)
            self._shown = True
        self._say(f"waiting for you - {why}")

    def hide_window(self) -> None:
        """Put it back out of sight - unless we are watching it work."""
        if getattr(slow_lib, "WATCH_BROWSER", False):
            return
        slow_lib._place(self._hwnds, *slow_lib.OFF_SCREEN, front=False)
        self._shown = False

    def __exit__(self, *exc: Any) -> None:
        for close in (getattr(self._ctx, "close", None),
                      getattr(self._pw, "stop", None)):
            try:
                if close:
                    close()
            except Exception:
                pass                       # closing a dead browser is not an error
        self._ctx = self._pw = self._page = None

    def _say(self, text: str) -> None:
        if self.on_status:
            self.on_status(text)

    # ----------------------------------------------------------- navigation --
    def _open(self, url: str, saying: str = "", tries: int = 3) -> str:
        """
        Go to a page and wait out the holding page.

        Returns the URL actually landed on, which is how a redirect to the
        sign-in page is noticed.
        """
        page = self._page
        if page is None:
            raise GoodreadsError("the browser is not open")
        last = ""
        for attempt in range(1, tries + 1):
            if saying:
                self._say(saying + (f" (try {attempt} of {tries})" if attempt > 1 else ""))
            try:
                resp = page.goto(url, wait_until="domcontentloaded",
                                 timeout=WAIT_FOR_PAGE)
            except Exception as exc:
                last = f"{type(exc).__name__}"
                continue
            code = resp.status if resp else 0
            # being bounced to sign-in is a real answer, not a page that failed
            # to load - retrying it just costs half a minute to learn the same
            if self._is_sign_in_page(page.url):
                return page.url
            if self._settle():
                return page.url
            last = f"HTTP {code}"
            if code and code not in WALL_CODES and code >= 400:
                raise GoodreadsError(f"Goodreads answered {code} for that page")
            time.sleep(2 * attempt)        # give it room before trying again
        raise Walled(f"Goodreads did not serve that page ({last or 'no answer'}). "
                     "It usually means it is asking the browser to prove itself - "
                     "try again in a minute.")

    def _settle(self, seconds: int = SETTLE_SECONDS) -> bool:
        """True once a real page is on screen rather than the holding page."""
        page = self._page
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                title = page.title()
                body = page.inner_text("body") if page.query_selector("body") else ""
            except Exception:
                time.sleep(1)
                continue
            if title and len(body) > 300 and "unexpected error" not in title.lower():
                return True
            time.sleep(1)
        return False

    # -------------------------------------------------------------- sign in --
    def signed_in(self) -> bool:
        """
        Are we signed in?

        Asked by going somewhere that only a signed-in visitor may see: the
        shelf list. Signed out, Goodreads redirects to its sign-in/sign-up page,
        which is exactly what we look for.
        """
        try:
            landed = self._open(f"{HOME}/review/list", "checking your sign-in")
        except GoodreadsError:
            return False
        return not self._is_sign_in_page(landed)

    @staticmethod
    def _is_sign_in_page(url: str) -> bool:
        """
        Are we still somewhere in the business of signing in?

        Goodreads hands off to Google, Amazon, Apple or Facebook, so the wait
        has to count those as "not finished yet" - otherwise it decides you are
        done the moment you leave goodreads.com and navigates away while you are
        still typing your password.
        """
        return any(mark in (url or "") for mark in (
            "/user/new", "/user/sign_in", "/sign_in",
            "accounts.google.com", "appleid.apple.com",
            "facebook.com", "amazon.com/ap/", "/ap/signin",
        ))

    def _looks_signed_in_now(self) -> bool:
        """
        Does the page we are already on show a signed-in visitor?

        Read off whatever is on screen - this must never navigate, because it is
        called while someone is part-way through typing a password.
        """
        try:
            if "goodreads.com" not in (self._page.url or ""):
                return False
            return bool(self._page.query_selector(
                "a[href*='/user/show/'], #userSignOut, a[href*='/user/sign_out'], "
                "[class*='siteHeader__personal'], [class*='dropdown__trigger']"))
        except Exception:
            return False                   # mid-navigation; ask again shortly

    def sign_in(self) -> bool:
        """
        Put the sign-in page on screen and wait for the person to finish.

        Deliberately hands over rather than typing anything: the password is
        yours, this app never sees it, and Goodreads may ask for a code.
        """
        if not self.allow_window:
            raise GoodreadsError("signing in needs the browser window on screen")

        # Reopen the browser on screen rather than dragging the hidden one into
        # view. A window that started off-screen comes back frozen; one that
        # starts on screen is simply alive. The profile carries everything over,
        # so nothing is lost by swapping it.
        self._say("opening a window for you to sign in")
        self._reopen(visible=True)
        self._open(f"{HOME}/user/sign_in", "opening the Goodreads sign-in page")
        self._say("waiting for you - sign in to Goodreads")

        deadline = time.monotonic() + WAIT_FOR_SIGN_IN / 1000
        while time.monotonic() < deadline:
            # watch only - never navigate here. Loading a page of our own would
            # throw away a half-finished sign-in, which is exactly what it did
            # when someone signed in through Google.
            if self._looks_signed_in_now():
                self._say("signed in to Goodreads - carrying on")
                self._reopen(visible=False)     # out of the way for the real work
                return True
            time.sleep(2)
        self._reopen(visible=False)
        raise NotSignedIn("gave up waiting for the Goodreads sign-in")

    def _require_sign_in(self) -> None:
        if not self.signed_in():
            raise NotSignedIn("Not signed in to Goodreads")

    def ensure_signed_in(self) -> bool:
        """
        Make sure we are signed in, asking only if we are not.

        This is the whole sign-in story: there is no separate Connect step, so
        the first book you sync puts the sign-in page on screen, waits for you,
        and then carries on. Returns True if you had to sign in.
        """
        if self.signed_in():
            return False
        self.sign_in()
        return True

    # --------------------------------------------------------------- readers --
    def search(self, title: str, author: str = "", limit: int = 8
               ) -> list[dict[str, Any]]:
        """Find candidate editions. Works signed out; nothing is written."""
        query = " ".join(part for part in (title, author) if part).strip()
        if not query:
            return []
        from urllib.parse import quote_plus
        self._open(f"{HOME}/search?q={quote_plus(query)}", f"searching for {title}")

        rows = self._page.query_selector_all("tr[itemtype='http://schema.org/Book']")
        found: list[dict[str, Any]] = []
        for row in rows[:limit]:
            link = row.query_selector("a.bookTitle")
            who = row.query_selector("a.authorName")
            if not link:
                continue
            href = link.get_attribute("href") or ""
            book_id = book_id_from(href)
            if not book_id:
                continue
            found.append({
                "book_id": book_id,
                "title": " ".join(link.inner_text().split()),
                "author": " ".join(who.inner_text().split()) if who else "",
                "url": f"{HOME}/book/show/{book_id}",
            })
        if not found and rows:
            raise GoodreadsError("the Goodreads results did not look as expected")
        return found

    def best_match(self, title: str, author: str = "", floor: float = 0.72
                   ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """
        The strongest candidate and the full list.

        The title alone is searched first: adding the author pushes cash-in
        summaries up, because they are titled "Summary of <book> by <author>"
        and so match the author words twice. The author still decides the
        scoring. Only if nothing clears the floor is the wordier query tried.

        Returns (None, rows) when nothing clears the floor, so the caller can ask
        rather than guess - a wrong guess ends up on a public profile.
        """
        seen: dict[str, dict[str, Any]] = {}
        best: dict[str, Any] | None = None

        for query_author in ("", author):
            if query_author and best:
                break                      # the plain title already answered it
            try:
                rows = self.search(title, query_author)
            except GoodreadsError:
                if query_author:
                    break                  # the first pass is the one that matters
                raise
            for rank, row in enumerate(rows):
                row["score"] = score(title, author, row)
                # keep the better sighting, and remember where it ranked
                if row["book_id"] not in seen or row["score"] > seen[row["book_id"]]["score"]:
                    seen[row["book_id"]] = {**row, "rank": rank}
            ordered = sorted(seen.values(),
                             key=lambda r: (-r["score"], r.get("rank", 99)))
            best = ordered[0] if ordered and ordered[0]["score"] >= floor else None

        ordered = sorted(seen.values(), key=lambda r: (-r["score"], r.get("rank", 99)))
        return best, ordered

    def my_shelves(self) -> list[str]:
        """Your shelf names, as slugs, read off My Books."""
        self._open(f"{HOME}/review/list", "reading your shelves")
        shown = self._page.eval_on_selector_all(
            "a[href*='shelf=']",
            "els => [...new Set(els.map(e => (e.innerText||'').trim()))].filter(Boolean)")
        slugs = []
        for name in shown:
            slug = shelf_slug(name)
            if slug and slug not in slugs and slug not in ("all", "select-all"):
                slugs.append(slug)
        return slugs

    def shelf_books(self, shelf: str = "currently-reading") -> list[dict[str, Any]]:
        """
        What is on one of your shelves.

        Reading a shelf is one page load; searching is a page load plus picking
        the right edition out of summaries and adaptations. For a book you are
        part-way through, the shelf almost always already holds the exact
        edition - so looking here first is both quicker and more certain.
        """
        self._open(f"{HOME}/review/list?shelf={shelf}", f"reading your {shelf} shelf")
        rows = self._page.eval_on_selector_all(
            "a[href*='/book/show/']",
            """els => els.map(e => ({
                 href: e.getAttribute('href') || '',
                 title: (e.getAttribute('title') || e.innerText || '').trim()
               })).filter(r => r.title)""")
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            book_id = book_id_from(row["href"])
            if not book_id or book_id in seen:
                continue
            seen.add(book_id)
            out.append({"book_id": book_id, "title": row["title"], "author": "",
                        "url": f"{HOME}/book/show/{book_id}"})
        return out

    def find_on_shelf(self, title: str, author: str = "",
                      shelf: str = "currently-reading",
                      floor: float = 0.72) -> dict[str, Any] | None:
        """The book on that shelf, if it is there. None means 'go and search'."""
        best, top = None, 0.0
        for row in self.shelf_books(shelf):
            got = score(title, author, row)
            if got > top:
                best, top = row, got
        if best and top >= floor:
            return {**best, "score": round(top, 4), "from_shelf": shelf}
        return None

    def remove_from_shelves(self, book_id: str) -> bool:
        """
        Take a book off your shelves entirely - the undo for a test run.

        Returns False if it was not on a shelf to begin with.
        """
        self._require_sign_in()
        if not self.current_shelf(book_id):
            return False
        page = self._page
        menu = self._open_shelf_menu(book_id)
        item = self._menu_button(menu, "Remove from my shelf")
        if item is None:
            page.keyboard.press("Escape")
            raise GoodreadsError("no “Remove from my shelf” option was offered")
        self._say("taking it off your shelves")
        item.click()
        page.wait_for_timeout(2500)

        # Removing asks first - it also clears any rating and review - so the
        # menu click alone changes nothing until this is answered
        dialog = page.query_selector("[role='dialog']")
        if dialog is not None:
            confirm = None
            for btn in dialog.query_selector_all("button"):
                if " ".join((btn.inner_text() or "").split()).lower() == "remove":
                    confirm = btn
                    break
            if confirm is None:
                page.keyboard.press("Escape")
                raise GoodreadsError("the confirmation offered no Remove button")
            confirm.click()
            page.wait_for_timeout(3000)

        left = self.current_shelf(book_id)
        if left:
            raise GoodreadsError(
                f"asked to remove it but Goodreads still has it on “{left}”")
        return True

    # The shelf options are plain buttons carrying nothing but their label - no
    # role, no test id - and the page has many other buttons ("Read" turns up in
    # plenty of places). So the menu is found as the one element containing
    # several shelf names at once, and only its own buttons are ever clicked.
    # Anchored on "Remove from my shelf": that wording exists only inside an open
    # shelving menu, whereas "Want to Read" is on every card in the
    # recommendations carousel further down the page. Walking up from it stops at
    # the first ancestor that also holds the shelf names, which is the menu.
    _FIND_MENU = """() => {
        const names = ['Want to Read', 'Currently Reading', 'Read',
                       'Did Not Finish'];
        const buttons = [...document.querySelectorAll('button')];
        const text = b => (b.innerText || '').trim();
        const anchor = buttons.find(b => text(b) === 'Remove from my shelf');
        if (!anchor) return null;
        let node = anchor.parentElement;
        while (node) {
            const inside = [...node.querySelectorAll('button')]
                .filter(b => names.includes(text(b))).length;
            if (inside >= 2) return node;
            if (node === document.body) break;
            node = node.parentElement;
        }
        return null;
    }"""

    def _open_shelf_menu(self, book_id: str) -> Any:
        """
        Put the shelving menu on screen and hand back the menu itself.

        Opened through the "Shelving menu" control, never the shelf button beside
        it: that button is itself an action, and pressing it files the book under
        Want to Read before you have chosen anything.
        """
        page = self._page
        self._open(f"{HOME}/book/show/{book_id}", "opening the book page")

        # Strictly within this book's own controls. The page also carries a
        # recommendations carousel where every card has its own shelving menu,
        # and an unscoped search happily finds one of those instead.
        actions = page.query_selector("[data-testid='book-actions']")
        if actions is None:
            raise GoodreadsError("could not find the shelf controls on that page")

        toggle = None
        for btn in actions.query_selector_all("button"):
            label = (btn.get_attribute("aria-label") or "").lower()
            if "edit shelf" in label or "shelving menu" in label:
                toggle = btn
                break

        if toggle is None:
            # Nothing to edit yet, so the book is on no shelf at all. The only
            # control is the action button, and pressing it files the book under
            # Want to Read - so press it deliberately, then edit that to what was
            # actually asked for rather than leaving it where it landed.
            first = actions.query_selector("button")
            if first is None:
                raise GoodreadsError("could not find the shelf button on that page")
            first.click()
            page.wait_for_timeout(3000)
            for btn in (page.query_selector("[data-testid='book-actions']")
                        or actions).query_selector_all("button"):
                label = (btn.get_attribute("aria-label") or "").lower()
                if "edit shelf" in label or "shelving menu" in label:
                    toggle = btn
                    break
            if toggle is None:
                raise GoodreadsError("could not open the shelving menu")

        toggle.click()
        page.wait_for_timeout(2500)
        menu = page.evaluate_handle(self._FIND_MENU).as_element()
        if menu is None:
            page.keyboard.press("Escape")
            raise GoodreadsError("the shelving menu did not open as expected")
        return menu

    def _menu_button(self, menu: Any, wanted: str) -> Any:
        for item in menu.query_selector_all("button"):
            if " ".join((item.inner_text() or "").split()).lower() == wanted.lower():
                return item
        return None

    def current_shelf(self, book_id: str) -> str:
        """
        Which shelf a book is on now, without touching anything.

        Read off the button's own label - "Shelved as 'Currently Reading'" -
        which is there precisely so a screen reader can say it, and costs no
        click. An unshelved book's button just reads "Want to Read".
        """
        self._open(f"{HOME}/book/show/{book_id}", "checking its shelf")
        btn = self._page.query_selector("[data-testid='book-actions'] button")
        label = (btn.get_attribute("aria-label") or "") if btn else ""
        hit = re.search(r"Shelved as ['\"]([^'\"]+)['\"]", label)
        return shelf_slug(hit.group(1)) if hit else ""

    # ---------------------------------------------------------------- writes --
    def set_shelf(self, book_id: str, shelf: str) -> str:
        """
        Put a book on a shelf, and confirm it landed there.

        Driven through the book page's own shelving menu, which is the only
        surface that works for a book on any shelf or none. The result is read
        back afterwards: a shelf that did not change is reported as a failure
        rather than quietly assumed.
        """
        self._require_sign_in()
        want = shelf_slug(shelf)
        if not want:
            raise GoodreadsError("no shelf given")

        now = self.current_shelf(book_id)
        if now == want:
            return now                     # already there; nothing to announce

        page = self._page
        self._say(f"shelving as {want}")
        menu = self._open_shelf_menu(book_id)

        # the menu lists shelves by their shown name, so match on the slug -
        # "Want to Read" is filed as to-read, and a shelf of your own can be
        # called anything at all
        chosen = None
        for item in menu.query_selector_all("button"):
            if shelf_slug(item.inner_text() or "") == want:
                chosen = item
                break
        if chosen is None:
            page.keyboard.press("Escape")
            raise GoodreadsError(
                f"Goodreads has no shelf called “{shelf}” - make it there first")
        chosen.click()
        page.wait_for_timeout(2500)

        landed = self.current_shelf(book_id)
        if landed != want:
            raise GoodreadsError(
                f"asked for “{want}” but Goodreads still says “{landed or 'nothing'}”")
        return landed

    def set_progress(self, book_id: str, percent: float) -> int:
        """
        Say how far through a book you are, as a percentage.

        The only place Goodreads still offers this is the Currently Reading box
        on the home page, so the book has to be on that shelf first - which is
        why a sync shelves before it reports progress. Returns the percentage
        that was actually entered.
        """
        self._require_sign_in()
        whole = max(0, min(100, int(round(percent * 100 if percent <= 1 else percent))))
        self._open(f"{HOME}/", "opening your home page")
        page = self._page

        # Everything below is scoped to this book's own card. The home page
        # carries one of these forms per book you are reading, and the others are
        # present but hidden - a page-wide search finds a hidden Save and waits
        # thirty seconds for it to become clickable.
        box = self._reading_box(book_id)
        opener = self._box_button(box, "Update progress")
        if opener is None:
            raise GoodreadsError("no “Update progress” button for that book")
        self._say(f"recording {whole}%")
        opener.click()
        page.wait_for_timeout(2000)

        # Which mode the form opened in is written on the input: "p. 0" means it
        # wants a page number, anything else means a percentage. A book already
        # tracked by percent reopens in percent - and pressing the % toggle then
        # is not merely pointless, it is the click that used to hang, because
        # React swaps the node out from under it.
        def field_now() -> Any:
            found = self._reading_box(book_id).query_selector(
                "input.updateReadingProgress, input[type='text'], "
                "input[type='tel'], input[type='number']")
            if found is None:
                raise GoodreadsError("could not find the progress box to type into")
            return found

        field = field_now()
        wants_pages = (field.get_attribute("placeholder") or "").strip().lower()
        if wants_pages.startswith("p."):
            pct = self._box_button(self._reading_box(book_id), "%")
            if pct is None:
                raise GoodreadsError("the progress form did not offer a % option")
            pct.click()
            page.wait_for_timeout(1000)
            field = field_now()
            if (field.get_attribute("placeholder") or "").strip().lower().startswith("p."):
                raise GoodreadsError("could not switch the form to percentages")
        field.fill(str(whole))
        page.wait_for_timeout(400)

        # The form is submitted by a second button also labelled "Update
        # progress" - the same words as the one that opened it - so it is picked
        # out by its class instead. (There is a "Save" on the page, but it is
        # hidden and belongs to something else entirely.)
        box = self._reading_box(book_id)
        submit = box.query_selector("button[class*='longTextPopupForm__submit']")
        if submit is None:
            hits = [b for b in box.query_selector_all("button")
                    if " ".join((b.inner_text() or "").split()) == "Update progress"]
            submit = hits[-1] if hits else None      # the opener is the first
        if submit is None:
            raise GoodreadsError("the progress form had nothing to submit it with")
        submit.click()
        page.wait_for_timeout(3000)
        return whole

    def _reading_box(self, book_id: str) -> Any:
        """This book's card in the Currently Reading list on the home page."""
        box = self._page.query_selector(
            f"div.gr-mediaBox:has(a[href*='/book/show/{book_id}'])")
        if box is None:
            raise GoodreadsError(
                "that book is not in your Currently Reading list, so Goodreads "
                "offers nowhere to record progress")
        return box

    @staticmethod
    def _box_button(box: Any, wanted: str) -> Any:
        """
        A control inside one card, matched on its exact label.

        Not every one is a <button>: Save is an input, whose label lives in its
        value rather than its text.
        """
        for el in box.query_selector_all(
                "button, input[type='submit'], input[type='button'], a[role='button']"):
            label = " ".join((el.inner_text() or "").split())
            if not label:
                label = " ".join((el.get_attribute("value") or "").split())
            if label == wanted:
                return el
        return None

    def rating_of(self, book_id: str, reload: bool = True) -> int:
        """
        The stars you have given this book, 0 if none.

        Your rating is the one marked selectable - the other "out of 5" on the
        page is everybody's average, which is a decimal and not yours to read.
        Nothing is marked checked or pressed, so those attributes are no help.
        """
        if reload:
            self._open(f"{HOME}/book/show/{book_id}", "checking its rating")
        for span in self._page.query_selector_all("span[aria-label*='out of 5']"):
            if "selectable" not in (span.get_attribute("class") or "").lower():
                continue                   # the community average
            hit = re.search(r"Rating\s+(\d+)(?:\.\d+)?\s+out of 5",
                            span.get_attribute("aria-label") or "")
            if hit:
                return int(hit.group(1))
        return 0

    def set_rating(self, book_id: str, stars: int) -> int:
        """
        Give a book a rating out of five.

        The stars are ordinary buttons labelled "Rate N out of 5", which is what
        a screen reader announces, so they can be picked out by meaning rather
        than by counting elements.
        """
        self._require_sign_in()
        stars = int(stars)
        if not 1 <= stars <= 5:
            raise GoodreadsError("a rating has to be between 1 and 5 stars")
        self._open(f"{HOME}/book/show/{book_id}", "opening the book page")
        star = self._page.query_selector(f"[aria-label='Rate {stars} out of 5']")
        if star is None:
            raise GoodreadsError("could not find the rating stars on that page")
        self._say(f"rating it {stars} out of 5")
        star.click()
        self._page.wait_for_timeout(3000)

        # read it back rather than repeating what was asked for. Note that rating
        # a book puts it on your Read shelf, whether or not it was on one before.
        landed = self.rating_of(book_id)
        if landed != stars:
            raise GoodreadsError(
                f"asked for {stars} stars but Goodreads shows "
                + (f"{landed}" if landed else "none"))
        return landed

    def read_dates(self, book_id: str) -> dict[str, str]:
        """The dates Goodreads already holds, as YYYY-MM-DD (blank where unset)."""
        self._open(f"{HOME}/review/edit/{book_id}", "reading its dates")
        return {"started": self._picker_value("startedAt"),
                "read": self._picker_value("endedAt")}

    def _picker_value(self, which: str) -> str:
        parts = []
        for bit in ("Year", "Month", "Day"):
            el = self._page.query_selector(f"select.{which}{bit}")
            value = (el.get_attribute("value") or el.input_value()) if el else ""
            if not value or not str(value).strip().isdigit():
                return ""                  # any part unset means no date
            parts.append(int(value))
        return f"{parts[0]:04d}-{parts[1]:02d}-{parts[2]:02d}"

    def set_dates(self, book_id: str, started: str = "", read: str = "") -> dict[str, str]:
        """
        Set when a book was started and finished.

        Driven through the classic review form, whose date pickers carry stable
        class names. The review text and rating already on the page are left
        exactly as they are and resubmitted untouched, so filling in a date
        cannot quietly wipe a review.
        """
        self._require_sign_in()
        if not started and not read:
            return {}
        self._open(f"{HOME}/review/edit/{book_id}", "opening the review editor")
        page = self._page

        for value, which in ((started, "startedAt"), (read, "endedAt")):
            if not value:
                continue
            try:
                year, month, day = (int(p) for p in value.split("-")[:3])
            except (TypeError, ValueError):
                raise GoodreadsError(f"“{value}” is not a date I understand") from None
            for bit, chosen in (("Year", year), ("Month", month), ("Day", day)):
                el = page.query_selector(f"select.{which}{bit}")
                if el is None:
                    raise GoodreadsError("the date pickers were not where expected")
                el.select_option(str(chosen))
                page.wait_for_timeout(250)   # month/day repopulate off the year

        self._say("saving the dates")
        submit = page.query_selector("form[action*='/review/update/'] input[name='next']")
        if submit is None:
            raise GoodreadsError("could not find the Save button on the review form")
        submit.click()
        page.wait_for_timeout(3000)
        return self.read_dates(book_id)

    def book_details(self, book_id: str) -> dict[str, Any]:
        """Title, author and page count - the page count turns % into a page."""
        self._open(f"{HOME}/book/show/{book_id}", "reading the book page")
        page = self._page

        def text_of(selector: str) -> str:
            el = page.query_selector(selector)
            return " ".join(el.inner_text().split()) if el else ""

        pages_text = text_of("[data-testid='pagesFormat']")
        hit = re.search(r"(\d[\d,]*)\s*pages", pages_text, re.I)
        return {
            "book_id": book_id,
            "title": text_of("[data-testid='bookTitle']") or text_of("h1"),
            "author": text_of("[data-testid='name']") or text_of(".ContributorLink__name"),
            "pages": int(hit.group(1).replace(",", "")) if hit else 0,
            "url": f"{HOME}/book/show/{book_id}",
        }
