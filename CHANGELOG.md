# Changelog

What changed in each version of KoBookies. The release workflow publishes the section of
the version being released as its release notes.

## [0.1.1] - 2026-12-28

Security update. **Anna's Archive shut down on 16 December 2026**; please update from
0.1.0.

### Security

- KoBookies no longer contacts Anna's Archive at all - no search, no sign-in, no key sent,
  no browser window - whatever domain is set. Its domains can now be bought by anyone and
  a look-alike site is selling fake memberships, so 0.1.0 could have sent your searches
  and key to whoever holds the address next.
- The donation and mirror links to Anna's Archive domains are removed from the README.

### Changed

- Search and downloads are switched off, with a notice saying why and a warning about
  look-alike sites. Everything else keeps working: Kobo by USB and over WiFi, Calibre,
  KOReader, the Dropbox library and Goodreads.
- A button to forget the Anna's Archive key, which is of no use any more.
- The first-launch walkthrough, which was about the account and the first search, is no
  longer shown.

### Added

- **Check for a new version** (Settings → Privacy), off by default: one request to
  GitHub's public list of releases, at launch or when you press *Check now*. It only says
  that a new version exists and links to it - nothing is downloaded or installed.

## [0.1.0] - 2026-12-13

First release of KoBookies, a fork of
[Shelfwright](https://github.com/Shelfwright/shelfwright) (upstream commit `fb536b6`,
"Say when covers are not loading"), with thanks to the Shelfwright contributors.

### Added

- **Kobo over USB** - send books straight to a Kobo plugged into the computer: a 📘 Kobo
  button on every finished download, *Send books…* for files already on the computer,
  or automatic sending while the Kobo is plugged in. Optional KEPUB conversion with
  kepubify.
- **Kobo over WiFi** - a temporary share, protected by a code, that the Kobo's own web
  browser downloads books from. No cable, no account, nothing through the internet.
- **Calibre** - every download can be added to your Calibre library, with author, title,
  series and a tag; falls back to Calibre's auto-add folder while Calibre is open.
- **Privacy tab** - what is kept and what is sent where, an optional diagnostic log, and
  **Erase my traces**.
- The version is shown at the bottom of Settings, and `--version` on the command line.
- An automated test suite, and a release workflow that tests, builds and publishes.

### Security

- The local server only answers its own page: Host and Origin checks and a per-launch
  token on every change (closes cross-site request forgery and DNS rebinding).
- Keys and passwords are encrypted at rest with Windows DPAPI, and blanked in errors,
  responses and logs - including the account key the fast-download API puts in its URL.
- The reader's SSH host key is checked before the password is sent.
- The cover proxy only fetches https from the public internet, checked at every redirect.
- Every dependency is pinned to an exact version and hash, and audited.
- PowerShell is started by full path; Dropbox uploads can no longer hang for ever;
  invisible direction characters removed from the source.

### Changed

- Renamed from Shelfwright to KoBookies, with a new logo, icon and colours.
- No log is kept by default; the per-request log is gone.
- The app window runs in private mode (no cache, cookies or history on disk).
- Windows reserved names (`CON`, `NUL`…) and odd extensions can no longer break a
  download's file name.
- The WiFi share streams large books instead of loading them whole.

### Upgrading from Shelfwright

Settings are kept: copy `config.json` across, or use **Bring settings…** in the
installer. Keys and passwords are encrypted for the Windows account that saves them, so on
another computer the app asks for them again.
