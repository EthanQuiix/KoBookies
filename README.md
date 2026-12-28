<div align="center">

<img src="assets/kobookies.svg" alt="" width="72">

# KoBookies

**Find a book, name it properly, and get it onto your reader - Kobo included.**

Give your books sensible names, file them into author and series folders, and send them
where you read: a Kobo over USB or WiFi, Calibre, KOReader, or Dropbox - then push what
you have read back to Goodreads.

<sub>Windows · MIT licensed · runs entirely on your own computer · no logs</sub>

</div>

> [!CAUTION]
> **Anna's Archive shut down on 16 December 2026**, and its team does not expect it to
> come back. Since **KoBookies 0.1.1**, search and downloads are switched off and the app
> no longer contacts any Anna's Archive domain, whatever is set in Settings: those domains
> can now be bought by anyone, and a look-alike site is already selling fake
> memberships. **Do not enter your key or pay on any site claiming to be Anna's Archive.**
>
> Everything else keeps working: Kobo by USB and over WiFi, Calibre, KOReader, the
> Dropbox library and Goodreads. If you are on 0.1.0, update.

---

It runs in a window of its own. Nothing runs on anyone else's server: the app is a small
web page served to itself on `127.0.0.1:8765`, and your keys stay in a `config.json` file
beside the program.

KoBookies hosts no books and ships with no content. It automates the same steps you
would otherwise do by hand in a browser, using your own accounts.

## About this fork

KoBookies is a fork of [Shelfwright](https://github.com/Shelfwright/shelfwright), by the
Shelfwright contributors, released under the MIT licence - thank you to them for the
original app, its careful design and its documentation. KoBookies builds on it with
significant changes, chiefly around security, privacy and getting books onto a Kobo:

- **Security** - the local server only answers its own page: requests are checked for
  the app's own address, cross-site requests are refused and every change needs a
  per-launch token, which closes cross-site request forgery and DNS rebinding. The
  reader's SSH identity is checked *before* the password is sent, the cover proxy can
  no longer be pointed at your own network, and file names from the web are defused.
- **Secrets encrypted** - keys and passwords are stored encrypted with Windows DPAPI, and
  blanked everywhere they could be shown or logged.
- **No logs** - nothing is logged by default; an optional diagnostic log, and
  **Erase my traces** for everything the app keeps.
- **Pinned dependencies** - every package at an exact version and hash, audited for
  known vulnerabilities, so a build installs exactly what was tested.
- **Kobo** - send books over **USB** (optionally as KEPUB) or over **WiFi** to the Kobo's
  own web browser, with no cable and no account.
- **Calibre** - every download can be added to your Calibre library, with series.
- **Tests** - an automated test suite covering all of the above.

KoBookies is not affiliated with or endorsed by the Shelfwright project. Bugs in this
fork are ours - please report them here, not upstream.

**Contents** - [About this fork](#about-this-fork) · [Please buy the books](#please-buy-the-books) · [Installing](#installing) ·
[How it works](#how-it-works) · [Under the hood](#under-the-hood) ·
[Supporting this](#supporting-this) · [Disclaimer](#disclaimer) ·
[Building it yourself](#building-it-yourself) · [Your data](#your-data) ·
[Issues and contributions](#issues-and-contributions) · [License](#license)

---

## Please buy the books

KoBookies makes it trivially easy to acquire more books than you will ever read. That is
the one thing wrong with it.

Someone spent a year of their life - sometimes five - on the file you just got in four
seconds, and for most writers whether they get to do it again at all depends on whether
the last one sold. A download is not a sale. It is not a review, a library request, or a
book pressed into a friend's hands either.

So use this for what an archive is genuinely good at: the out of print, the untranslated,
the book no shop within a hundred miles stocks, the twelfth in a series nobody is
reprinting. And when one turns out to matter to you - **buy it.** New, where the writer is
actually paid. Ask your library to order it when you cannot. Buy it for somebody else.

An archive keeps books alive after the fact. It does not pay anyone to write the next one.
If a book was worth reading, the person who wrote it is worth paying, and a shelf you can
hand to someone is worth having.

---

## Installing

**What you need**

- **Windows 10 or 11.** There is no macOS or Linux build.
- **Microsoft Edge**, which Windows ships with. It is never opened in front of you, but
  the free downloads and the Goodreads features drive it - see
  [Under the hood](#under-the-hood).
- **WebView2**, which Windows 11 and current Windows 10 also ship with. Without it the app
  opens in your ordinary browser instead of its own window and works exactly the same.

Nothing else. No Python, no runtime, no account.

**[⬇ Download the latest installer](../../releases/latest)** - grab
`KoBookiesSetup.exe` from the newest release and run it.

Windows will warn you that it is from an unknown publisher, because it is not code-signed
(a certificate costs a few hundred a year). Click **More info → Run anyway**.

The installer asks where to put the app - `%LOCALAPPDATA%\Programs\KoBookies` unless
you change it - and offers two tick boxes, both on by default: a Desktop shortcut, and
starting the app when it finishes. There is also a **Bring settings…** box: point it at a
`config.json` from another machine and you arrive with everything already set up -
except keys and passwords, which are encrypted for the Windows account that saved them
(see [Your data](#your-data)). The app says which ones to enter again.

Nothing goes in the registry and there is no uninstaller - deleting the folder removes
the program, its settings and its downloads. (The Desktop shortcut lives outside that
folder, so delete it separately.)

Everything else lives in that one folder: the program, your settings, your queue, the
log, and unless you choose otherwise your downloads. Copy the folder to another computer
and everything comes with it.

First time you run it, a nine-step walkthrough explains the basics, then Settings opens
so you can fill in what you want to use. **You do not need an account** - without one,
books come down the free route instead.

---

## How it works

### Searching

Type a title, an author, or an ISBN. Filter by type and language, pick a sort order, and
choose how many results to show at a time. **Save to** decides where the download lands -
this computer, your cloud library, or both.

The header pill tells you where you stand at a glance: the domain in use, whether you are
signed in, and whether the next download will be fast or slow.

#### Filters take more than one answer

**Type** and **Language** are both tick lists, not single choices. Ask for EPUB *or* PDF,
English *or* Italian, and you get everything that matches any of them - which is how you
find the one edition that exists in your language without running the search four times.
The button wears what you have picked as chips - two of them, and then a count for the
rest, so the row does not shuffle about as you tick.

The language list runs to forty-odd, from Italiano and Română through to 日本語, so it has
a box at the top to narrow it down. Type either name - `italian` finds **Italiano**, and
`german` finds **Deutsch**. **Clear** puts a filter back to "any".

Everything picked here applies to the **List of titles** tab too.

#### Results come in pages

A search brings back everything the archive will give for it - fifty hits for a common
title, rather than the first five - and shows them a page at a time. **Results per page**
sets how big a page is; the numbered buttons under the last card turn to the next one, and
the header says which slice you are looking at.

Turning a page does not search again. The whole set is held for as long as it is on
screen, so paging back and forth is instant and costs the site nothing. Pressing
**Search** again is what asks it afresh. When there are pages, **⬇ Download all** becomes
**⬇ Download this page**, so it queues what you can see rather than fifty books at once.

**Why a search is sometimes instant and sometimes takes half a minute.** KoBookies
always tries an ordinary request first. When the site's anti-bot protection turns that
away - a 403 or a 503, demanding the visitor prove they are a real browser by running some
JavaScript - the same page is fetched through a real browser instead, which takes twenty
seconds or so.

That branch is decided by *the site's answer*, not by whether you have a key. Having a
membership makes it far less likely you are challenged, but a signed-in search can still
end up on the slow road, and a keyless one can sail straight through.

### Reading a result

Every card carries the cover, the format, the size, the language, the year, and how many
people have downloaded that particular copy. **That last number is usually the best guide
to which of five near-identical files is the good one.** A ★ count is the archive's
quality rating; a red ⚠ is the number of reported problems with the file.

Cards also tell you what you already have - `✓ already downloaded` if the file is in your
download folder, `☁ in your library` if it is in Dropbox - matched loosely enough that
punctuation, capitalisation and a `(2)` suffix do not fool it. The grey hash at the end
is the record's md5; click it to copy.

### Downloading

**Download** fetches one book. **＋ Add to queue** collects them, and **⬇ Download all**
queues everything on screen and starts - skipping anything already on disk. The queue
holds 15 books at a time and survives closing the app; books can be removed from it or
cleared, but not reordered.

There are two ways a book can arrive, and KoBookies picks for you.

**Fast downloads.** If you have an Anna's Archive membership, your key buys a number of
fast downloads. These come straight down over an ordinary connection: quick, no fuss. The
header shows how many you have left, read live off your account page rather than guessed
- the site reports downloads *used* over a rolling window, so the figure shown is that
subtraction.

**Slow downloads.** With no key, or once the allowance is spent, KoBookies uses the free
mirrors instead - the same ones you would use by hand: open the book's page, click through
to a partner server, wait out its countdown, then download.

This happens automatically. Running out of fast credits does not stop a queue or ask you
anything; it carries on the slow way and says so. Slow downloads take a few minutes per
book because of the countdown, and occasionally the mirror asks for a captcha.

### A list of titles

The **List of titles** tab takes one title per line and looks each one up, keeping **the
most-downloaded match** for each. Results appear as they arrive rather than all at the
end, with a count of how many are still to come.

Because the most-downloaded copy is not always the right one - a wrong edition, a bad
scan - each result keeps its runners-up. Press **⇄ other matches** on a card to see the
alternatives as full cards, same covers and same counts, and swap. A list is one card per
title and has nothing to page through, so the number in the filter row becomes **Number of
alternatives** here: how many runners-up each title keeps. Set it to 10 if you want plenty
to choose from.

### Where books go

Files are named `Author - Title.epub`, and with the AI naming pass on, a book in a series
becomes `Author - Series 04 - Title.epub`.

In your **download folder they sit flat**, all in one place. In the **cloud library and on
your reader** they are filed into folders - author at the top, series inside that - so a
shelf of forty books stays navigable. The filename keeps the whole name either way,
because a file called `04 - The Alloy of Law.epub` is only meaningful while it stays put,
and files do not stay put.

#### Tidy names (optional)

Book files often arrive named `Lord of chaos 6.epub`. KoBookies can ask Google's free
Gemini service to work out the real title, series and number, so that becomes
`Robert Jordan - The Wheel of Time 06 - Lord of Chaos.epub`.

It needs a free Google API key (**Settings → Names**). Only text about the book is sent -
title, author, publisher, the original filename and the record's id - never your keys and
never the file itself. The free tier is counted per model, so when one runs out
KoBookies moves to the next rather than giving up. If it fails or you leave it off,
files keep their ordinary `Author - Title` names.

### Cloud library (Dropbox)

Connect Dropbox in Settings and the **Library** tab becomes a folder browser over your
collection, with download and delete on every book, and folder deletion that tells you
how many books go with it. Books saved here are reachable from any computer.

Connecting takes one step you do on Dropbox's own site: create an app at
[dropbox.com/developers/apps](https://www.dropbox.com/developers/apps), choose **Scoped
access → App folder**, and paste its App key into Settings. KoBookies then hands you a
link to approve and a code to paste back - no password, and no local server listening for
a redirect.

Choosing *App folder* is what confines it: Dropbox gives the app its own folder and it can
see nothing else in your account. Uploads never overwrite.

### KOReader

If you read with KOReader - on a Kindle, a Kobo, a PocketBook, anything it runs on -
KoBookies can talk to your device over your WiFi - no cable. In KOReader open **Network → SSH server** and start it; it shows the
address and port to put in Settings.

The **Books folder** setting defaults to `/mnt/us/books`, which is where a Kindle keeps
them. On a Kobo, internal storage is `/mnt/onboard`, so use that, or a folder inside it.
Reading the stock Kobo software instead of KOReader? See [Calibre](#calibre-and-a-kobo).

The **KOReader** tab then browses your device like the library. It shows each book's
reading status - finished, in progress with a percentage, on hold, or not started - read
from KOReader's own sidecar files. Each folder carries a running tally beside it
(for example `✓ 8 ◐ 0 ○ 0`): finished, in progress, and not yet started, with on-hold books
counted among the last.

**Compare with library** shows what is on one side and not the other, and copies in either
direction in one go. **Nothing is ever deleted by a sync**; a missing book only ever means
copy.

You can also set a book's status from the app: mark it finished, put it on hold, or reset
it entirely. KOReader only notices these changes after it restarts.

### Calibre (and a Kobo)

Turn on **Settings → Calibre** and every book you download is added to your Calibre
library as soon as it lands, with the author, title, and - when the naming pass found
them - the series and its number already filled in. Each one gets a tag (`KoBookies`
unless you change it), so `tags:KoBookies` in Calibre's search bar lists them all.

This is the way to a Kobo, or any reader running its own software rather than
KOReader. Plug the reader in by USB, and send the books from Calibre: Calibre knows the
device, handles the format, and keeps track of what is on it. KoBookies does not try
to do that part itself.

**Find Calibre** fills the settings in for you: it looks for `calibredb`, Calibre's
command-line tool, where the installer puts it, and reads which library Calibre last
had open. **Check and save** makes sure both are really there before switching it on.

- **Calibre keeps its library to itself while it is open.** `calibredb` is refused
  while the Calibre window is running. If you set an **auto-add folder** - the same one
  as in Calibre under *Preferences → Adding books → Automatic adding* - the book is
  copied there instead, and Calibre imports it by itself. Otherwise the download still
  finishes; its line in the downloads panel says it was not added, and why.
- **Nothing is ever replaced.** A book Calibre already has (same title and author) is
  left alone, and the downloads panel says so.
- Adding to Calibre never costs a download: if it fails, the file is still in your
  download folder.

### Kobo by USB

For a Kobo running its own software, there are two ways to get books onto it from here:

- **Calibre** (above) - the recommended one if you have Calibre: it also manages what is
  on the device, the metadata and collections.
- **Straight over USB**, no Calibre needed: plug the Kobo in, and either press
  **📘 Kobo** on a finished download, use **Settings → Kobo → Send books…** for files
  already on your computer, or switch on sending every download automatically while
  the Kobo is plugged in.

Books go into a folder of their own on the Kobo (`KoBookies` unless you change it),
filed by author and series; the Kobo's library lists them all wherever they sit. Then
**eject the Kobo** before unplugging it - that is when it adds the new books. Nothing is
ever overwritten, and the Kobo's own files are never touched: this only copies books.

**KEPUB** is the Kobo's own flavour of EPUB - faster page turns and better reading
statistics. Tick *Send EPUBs as KEPUB* and EPUBs are converted on the way with
[kepubify](https://github.com/pgaskin/kepubify), a free open-source tool you download
once and point the setting at (or put on your `PATH`). PDFs and other formats go across
as they are.

#### Kobo over WiFi - no cable

A Kobo has a simple web browser, and a book it downloads goes straight into its library.
So **Settings → Kobo → Share this session's downloads** (or **Share files…**) shows the
books on a small page on your WiFi for 15 minutes, with an address and a 6-digit code.
On the Kobo: **More → Beta features → Web browser**, type the address, then the code,
and tap a book. Same WiFi for both; the first time, Windows may ask to let the app use
the network - allow it on *private* networks only.

It is a separate, deliberately small server - the app itself still only listens on
`127.0.0.1`:

- it listens on this computer's local-network address and answers only devices on a
  private network - nothing reaches it from the internet;
- it serves only the books chosen for this share, read-only;
- everything needs the code, which is new every time, and ten wrong codes end the share;
- it stops by itself after 15 minutes (or with **Stop sharing**), and keeps no log.

With *Send EPUBs as KEPUB* on, EPUBs are shared as KEPUB. Any reader or phone with a
browser on the same WiFi can use the page the same way.

A Kobo running **KOReader** is better served by the KOReader tab (over WiFi, with
reading progress); its books folder on a Kobo is `/mnt/onboard`.

### Goodreads

Every started book in the KOReader tab has a **📖** button. Press it and KoBookies finds
the book on Goodreads, shows you what it will do, and - once you confirm - moves it to
*Currently Reading* or *Read*, records how far through you are, and takes your rating.

Nothing is written when that dialog appears: it has found the book, worked out what
needs to change, and is waiting for you.

It asks which edition a book is only once and remembers the answer. Matching deliberately
pushes down summaries, study guides, boxed sets and dramatised adaptations: they carry the
real book's title and would otherwise score perfectly. Nothing is written until you press
the button, and nothing is ever removed from your shelves.

#### Signing in - use email, not Google

The first time, a browser window appears asking you to sign in to Goodreads. **Sign in
with an email address and password**, or with Amazon.

**"Continue with Google" will not work.** Google refuses to sign in from a browser it
detects as automated, and shows *"Couldn't sign you in - this browser or app may not be
secure."* That is a deliberate protection on Google's side and KoBookies does not try to
get around it. If your Goodreads account was created through Google, use *Forgot password*
on Goodreads once to set a password, and sign in with that from then on.

You are asked once. The sign-in is remembered, and afterwards everything happens with no
window at all.

### Settings

Nine tabs: **Account** (domain and secret key), **Downloads** (where files go), **Names**
(the AI tidying), **Library** (Dropbox), **KOReader** (your device), **Calibre** (adding
downloads to your Calibre library), **Kobo** (sending over USB), **Privacy** (what is kept and sent, the diagnostic
log, and erasing your traces), and **Advanced** (developer mode).

Some things save the moment you change them - the fast-downloads switch, developer mode,
the **Save to** destination, and the download folder, which is why that box is read-only
and changed with **Browse…** rather than typed into. The rest need the **Save settings**
button, the Calibre page is written by **Check and save**, and the KOReader page by
**Test connection**, so you find out it works
at the same moment it is stored.

Both collection tabs are always visible. If something is not set up yet, the tab explains
what it would do and offers to take you to the right settings - and a thing that *is* set
up but unreachable says so plainly, which is a different problem with a different answer.

---

## Under the hood

<sub>Skip this unless you are curious - none of it is needed to use the app.</sub>

**It is a local web app wearing a native frame.** Flask serves the page on
`127.0.0.1:8765` (or any free port if that one is taken) and a WebView2 window points at
it. Flask runs on a daemon thread, because the GUI toolkit insists on owning the main one,
and the launcher waits for the socket to answer before opening the window.

**The browser it drives is real - it is your own Microsoft Edge - and parked off the edge
of the screen.** Both the free downloads and the Goodreads features need a browser, because
the sites involved put a JavaScript challenge in front of anything else. That was measured
rather than assumed: even a Python client impersonating Chrome's exact TLS fingerprint is
refused, because the challenge has to actually *run*. Nothing is downloaded to satisfy
this; Playwright is pointed at the Edge that ships with Windows. Playwright fixes headless-or-not at launch, so a browser that might
need to be shown later can never start hidden - it starts visible and gets moved to
(-32000, -32000) instead. The window comes back into view for three reasons: a captcha
during a slow download, the first Goodreads sign-in, and a site check that could not be
satisfied on its own. If you would rather watch it work, `WATCH_BROWSER = True` at the top
of `slow_lib.py` leaves it on screen.

**The browser only finds the address; `requests` moves the bytes**, carrying the browser's
cookies into a resumable `.part` file - which frees the browser immediately for the next
book. Exactly one browser runs at a time, shared by downloads, walled searches and
Goodreads: a browser profile can only be opened once, and parallel searches used to lock
each other out and come back empty, which looked exactly like "no match for that title".

**Parsing the archive takes three non-obvious moves.** Half the result rows ship inside
HTML comments and are un-commented client-side, so the delimiters are stripped first. Row
boundaries are found by climbing from each `/md5/` link until an ancestor would swallow a
*different* record - never by CSS class, which changes on every restyle. And the download
counters are not in the search HTML at all; they are fetched per record from the endpoint
the site's own page uses.

**Paging is done here, not there.** One search of the archive answers with a page of about
fifty hits, and a multi-valued filter is repeated parameters rather than a comma-joined
one - `ext=epub&ext=pdf` is how the site's own checkboxes ask for "either". The whole
answer is kept server-side against the query it came from, and the page you are on is a
slice of that, which is why turning a page is instant. It also decides how many of those
per-record counter lookups happen: only the slice on screen is filled in, and remembered,
so a fifty-hit search does not fire fifty extra requests to show you ten books.

**Covers are proxied through `127.0.0.1`.** Edge's tracking prevention inside WebView2
blocks third-party image hosts before the page ever sees the request, so every cover fell
back to a placeholder while the identical URL fetched perfectly from Python. The proxy is
deliberately narrow - https only, `image/*` only, 4 MB cap - with a known-mirror fallback
for cover hosts that answer a plain request with a "checking your browser" page.

**Frozen builds split two ways on purpose.** The HTML template ships inside the `.exe` and
is read from PyInstaller's temp unpack directory, which is wiped on exit. Everything that
must survive a restart - `config.json`, `queue.json`, `app.log`, `downloads/`, the browser
profiles - resolves to the folder holding the `.exe` instead.

**The integrations are scoped so a bug cannot be catastrophic.** Dropbox is App Folder
only, and its sign-in uses PKCE with a pasted code, so there is no local server and no
port to open. Uploads never overwrite and syncs never delete. KOReader sidecars are edited
in place and re-parsed before upload, because the same file holds every highlight and
bookmark for that book. The Goodreads sign-in happens in a real window you drive yourself
- the app never sees the password - and a weak edition match is refused rather than
guessed, because a wrong guess lands on a public profile.

**The local server only answers its own page.** Listening on `127.0.0.1` keeps other
computers out, but not other web pages: any site open in any browser on the machine
can send requests to `127.0.0.1` too. So every request has to name one of the app's own
addresses in its `Host` header (which stops DNS rebinding), a request a browser marks
as coming from another site is refused, and anything that changes state must carry a
token that is new every launch and only ever appears inside the app's own page. See
`local_guard.py`. The same goes outward: the cover proxy only fetches https from the
public internet, checked again at every redirect, so it cannot be pointed at your
router or anything else on your network.

**The reader's SSH identity is checked before the password is sent.** The first
connection pins the device's host key, and a different key later is refused during the
handshake, before any login, so a machine pretending to be your reader never gets the
password.

| Module | What it is |
| --- | --- |
| `webapp.py` | the Flask server and every API route - the app itself |
| `annas_downloader.py` | searching, parsing, naming, and fast downloads |
| `slow_lib.py` | the off-screen browser: free downloads and walled pages |
| `dropbox_lib.py` | the cloud library |
| `koreader_lib.py` | SSH/SFTP to KOReader, and its reading-progress sidecars |
| `goodreads_lib.py` | shelf and rating updates, and edition matching |
| `calibre_lib.py` | adding downloads to your Calibre library |
| `kobo_lib.py` | finding a Kobo plugged in by USB, copying books, KEPUB through kepubify |
| `share_lib.py` | the temporary WiFi share a reader's web browser downloads books from |
| `local_guard.py` | who may talk to the local server, and where the cover proxy may go |
| `secret_store.py` | secrets encrypted at rest (DPAPI), and blanked in logs and errors |
| `title_ai.py` | the optional Gemini naming pass |
| `desktop_lib.py` | the native window |
| `templates/index.html` | the entire front end, in one file |

---

## Supporting this

### Anna's Archive

Anna's Archive has shut down (see the top of this file). Earlier versions of this README
linked to its donation page; those links are gone because its domains may now belong to
someone else. Anyone claiming to be Anna's Archive without a message signed with the
project's public key is not.

### And buy the books

That one is [at the top of this file](#please-buy-the-books), where it belongs.

---

## Disclaimer

> **This project is not affiliated with, endorsed by, or connected to Anna's Archive,
> nor to Rakuten Kobo.** Kobo is a trademark of Rakuten Kobo Inc.; it is named here only
> to say which e-readers this app can send books to.

It is an open-source project that talks to Anna's Archive's public site from your own
computer, the same way a browser does. Nobody there has reviewed it, nobody there is
aware of it, and any bug in it is ours - not theirs. Do not report KoBookies's problems
to them, nor to Kobo.

KoBookies hosts, stores and distributes nothing. You bring your own accounts, and what
you do with them is your business and your responsibility, under whatever laws apply where
you are.

**We do not condone or encourage copyright infringement.** This is a client: it automates
clicks a person could make in a browser, against a site it does not run. Whether a given
book is lawful for you to download depends on the book and on where you live, and that
judgement is yours to make - which is the other half of why the top of this file asks you
to buy the ones that matter.

The original Shelfwright was written with heavy use of AI coding tools, and so were the
changes in this fork: the decisions and the review are the maintainers', much of the
typing was not.

---

## Building it yourself

```powershell
python -m venv .venv; .venv\Scripts\activate
python -m pip install --require-hashes -r requirements-build.txt

python webapp.py                 # run from source
python -m pytest tests           # the tests: no network, no Calibre, no reader needed
python build.py --setup          # -> dist/KoBookies.exe AND dist/KoBookiesSetup.exe
```

There is no `playwright install` step. Playwright is used only to drive the copy of
Microsoft Edge already on the machine, so the browsers it would otherwise download are
several hundred megabytes of nothing.

That is the whole release build. The two halves can still be run on their own -
`python build.py` for just the app, `python build_installer.py` to wrap an app that is
already built - but `--setup` does both in one go, and stops before wrapping if the app
build failed, so the installer can never quietly hand out the previous `.exe`.

> [!IMPORTANT]
> **What ends up inside the `.exe` is whatever was installed when you built it.**
> PyInstaller can only bundle what it can import, so building from the wrong interpreter
> produces an app that is quietly missing pieces.
>
> `flask`, `requests` and `beautifulsoup4` are fatal - without them the app exits on its
> first line, and because the build is windowed there is no console to say so: it just
> appears not to start. `build.py` checks for those three and refuses to build rather than
> hand you an `.exe` that cannot open.
>
> `playwright`, `pywebview` and `paramiko` each cost a feature instead: no browser engine
> means no free downloads, no Goodreads and no searching at all when the site puts up its
> wall; no pywebview means the app opens in a browser rather than its own window; no
> paramiko means no KOReader. The build names each one it could not find and carries on -
> read those `!` lines, not just the last line.

The `.exe` is self-contained: Python, Flask, the HTML page and the window toolkit are all
inside it. Nothing secret is baked in - `config.json` is read at runtime from the folder
the program sits in.

### Dependencies are pinned

Every package that ends up in the `.exe` - and every package those depend on - is pinned
to an exact version **and** to the SHA-256 of its files, so a build installs exactly
what was tested, byte for byte. A new release published in the meantime, or a tampered
or look-alike package, is refused by pip instead of quietly ending up inside the app.

| File | What it is |
| --- | --- |
| `requirements.in` | what the app needs, loosely - **the one to edit** |
| `requirements.txt` | generated: the app's exact versions and hashes |
| `requirements-build.in` | what building and testing add (PyInstaller, Playwright, pytest) |
| `requirements-build.txt` | generated: all of the above, exact and hashed - **install this** |

`build.py` and `build_installer.py` only ever install from `requirements-build.txt`.
The pins were made with Python 3.14 on Windows, which is what the release is built with.

To update (check the result, run the tests, and rebuild):

```powershell
python -m pip install pip-tools pip-audit
pip-compile --generate-hashes --allow-unsafe --upgrade requirements.in
pip-compile --generate-hashes --allow-unsafe --upgrade requirements-build.in
pip-audit --require-hashes --disable-pip -r requirements-build.txt   # known vulnerabilities
```

`--upgrade-package flask` instead of `--upgrade` moves just one package.

---

## Your data

Everything is kept in the app's own folder, beside the `.exe`:

| File | What it holds |
| --- | --- |
| `config.json` | your settings, with keys and logins **encrypted** - still never share it |
| `queue.json` | what is waiting to download |
| `goodreads.json` | which Goodreads book each of yours is |
| `browser-profile/`, `goodreads-profile/` | the browsers' saved sessions |
| `app.log` | **only** while the diagnostic log is switched on |

### No logs

**Nothing reaches the makers of this app**: there is no server of ours, no analytics, no
crash reporting and no update check. And by default the app keeps no log on your
computer either - no record of what you searched, looked at or downloaded.

- **`app.log` is off by default.** *Settings → Privacy → Keep a diagnostic log* turns it
  on, to report a bug; keys and passwords are blanked in it, and switching it off deletes
  it. A log left by an older version is deleted at the next start.
- **No request log.** The local server does not record the requests the page makes
  (which covers you looked at, every poll) - only real errors, and only into a log you
  switched on.
- **The app window keeps no cache, cookies or history** on disk (private mode).
- **Settings → Privacy → Erase my traces** deletes the download queue and list, the
  Goodreads matches, both browser profiles - the history of pages visited for free
  downloads, and the Goodreads sign-in - and the log. Your settings and your books stay.

Run from source and output goes to your terminal; nothing is written to disk.

Everything stays on your computer. The only things sent anywhere are your books (to
Dropbox and your reader, if you set those up), your shelf updates (to Goodreads, if you
use it), book titles (to Google, if you turn on name tidying), and - only if you turn it
on in **Settings → Privacy**, or press *Check now* - one request to GitHub's public list
of releases to see whether a newer KoBookies exists. That check sends no identifier,
downloads nothing and installs nothing. Nothing goes to Anna's Archive any more.

**No secret is ever stored or shown in clear.**

- **In `config.json`**, the Anna's Archive key, the Gemini key, the Dropbox app key and
  token, and the reader's SSH password are encrypted with Windows DPAPI, tied to your
  Windows account on this computer: they read as `dpapi:v1:…`. Nothing has to be typed
  to unlock them - signing in to Windows does that - and anyone else, or the same file
  on another computer, gets bytes they cannot use. A `config.json` from an older version
  is encrypted the first time the app reads it. The rest of the file (domain, folders,
  reader address) stays readable, so it can still be checked and edited by hand.
- **Moving to another computer**: settings come across, secrets do not - the app lists
  which ones to enter again.
- **On screen and in `app.log`**: every secret the app knows is blanked to `***` in error
  messages, the downloads panel and the log - including the key the fast-download API
  takes in its URL, which an error message would otherwise repeat. Secret fields in
  Settings are never filled back in, only replaced.
- **Away from Windows** (running from source on Linux or macOS) there is no DPAPI, so
  secrets are kept for the session only and never written to disk.
- The `--key` option and the `AA_KEY` variable still work, but a command line can be
  read by other programs while it runs - Settings is the safer place.
- The browsers' saved sessions (`browser-profile/`, `goodreads-profile/`) are Edge
  profiles, whose cookies Edge itself encrypts with the same Windows protection.

---

## Issues and contributions

This is a hobby project maintained in spare time. Nothing here is
promised, and there is no support commitment.

**Bug reports are welcome**, and the useful ones say which version you are on and what you
were doing. If you can, switch on *Settings → Privacy → Keep a diagnostic log*, do the
same thing again, and include the relevant lines of `app.log` - read them first and take
out anything personal (keys and passwords are already blanked). Switch it off afterwards:
that deletes it. Expect the commonest
report by far to be *"search suddenly returns nothing"*: the archive restyles its pages
from time to time and the parser needs a nudge when it does.

**Pull requests are welcome but not guaranteed a merge.** Open an issue before writing
anything substantial, so nobody spends an evening on a direction the project was not going to take.

**Out of scope:** finding or requesting particular books, anything about how Anna's
Archive itself works, and anything that needs an account the maintainers would have to hold.

For a security problem, use GitHub's **private vulnerability reporting** on this repository
rather than a public issue.

---

## License

MIT - see [LICENSE](LICENSE). Do what you like with it, keeping the copyright notices.

KoBookies is a fork of [Shelfwright](https://github.com/Shelfwright/shelfwright),
copyright the Shelfwright contributors, also MIT; its notice is kept in
[LICENSE](LICENSE) alongside this fork's, as the licence requires.

The packaged `.exe` bundles Flask, requests, BeautifulSoup, paramiko and pywebview, each
under its own licence. Paramiko is LGPL-2.1 and is linked statically by PyInstaller; the
complete source for this program is the repository you are reading, and rebuilding it with
a modified paramiko is `python build.py --setup` away.

---

<div align="center">
<sub>MIT licensed. A fork of Shelfwright, with thanks to its contributors.</sub>
</div>
