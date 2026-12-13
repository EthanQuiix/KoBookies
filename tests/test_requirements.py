"""The pinned requirement files stay pinned: exact versions, hashes, in step."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


def name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def pins(path: Path) -> dict[str, tuple[str, int]]:
    """package -> (version, number of hashes), from a pip-compile output."""
    out: dict[str, tuple[str, int]] = {}
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("--hash=sha256:"):
            assert current, f"hash with no package in {path.name}"
            version, count = out[current]
            out[current] = (version, count + 1)
            continue
        match = PIN.match(stripped)
        assert match, f"{path.name}: not an exact pin: {stripped!r}"
        current = name(match.group(1))
        out[current] = (match.group(2), 0)
    return out


def direct(path: Path) -> set[str]:
    found = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            found.add(name(re.split(r"[<>=!~;\[\s]", line, maxsplit=1)[0]))
    return found


@pytest.mark.parametrize("filename", ["requirements.txt", "requirements-build.txt"])
def test_every_package_is_pinned_and_hashed(filename):
    found = pins(ROOT / filename)
    assert found
    for package, (_version, hashes) in found.items():
        assert hashes >= 1, f"{filename}: {package} has no hash"


def test_everything_asked_for_is_locked():
    assert direct(ROOT / "requirements.in") <= set(pins(ROOT / "requirements.txt"))
    assert direct(ROOT / "requirements-build.in") <= set(pins(ROOT / "requirements-build.txt"))


def test_build_uses_the_app_versions():
    app = pins(ROOT / "requirements.txt")
    build = pins(ROOT / "requirements-build.txt")
    for package, (version, _) in app.items():
        assert build.get(package, (None,))[0] == version, \
            f"{package}: app pins {version}, build pins {build.get(package)}"


def test_no_local_paths_leak_into_the_files():
    for filename in ("requirements.txt", "requirements-build.txt"):
        text = (ROOT / filename).read_text(encoding="utf-8")
        assert ":\\" not in text and ":/" not in text.replace("https:/", ""), filename


def test_this_version_has_release_notes():
    """The release workflow publishes this section; it must exist before tagging."""
    import sys
    sys.path.insert(0, str(ROOT))
    import version
    sys.path.insert(0, str(ROOT / "tools"))
    import release_notes
    assert "Kobo" in release_notes.section(version.__version__)
    with pytest.raises(SystemExit):
        release_notes.section("99.99.99")
