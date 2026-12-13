# Changelog

What changed in each version of KoBookies. The release workflow publishes the section of
the version being released as its release notes.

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
