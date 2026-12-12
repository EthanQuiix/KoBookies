"""
Guards for a web server that only its own window should talk to.

The app is a Flask server on 127.0.0.1, and "only listening on localhost" is
not the same as "only reachable by this app": every web page open in any
browser on the machine can send requests to 127.0.0.1 too. Two attacks follow
from that, and this module closes both.

- Cross-site requests. A page elsewhere can POST to 127.0.0.1:8765 without
  being able to read the answer - enough to sign you out, disconnect Dropbox or
  clear the queue, since those take no body. Every state-changing request must
  therefore carry a per-launch token that only the app's own page knows.

- DNS rebinding. A page on evil.example re-points its own name at 127.0.0.1
  and is then, as far as the browser is concerned, same-origin with this
  server: it can read every answer and send JSON. What gives it away is the
  Host header, which still says evil.example - so only our own names are
  accepted.

Kept free of Flask and of the rest of the app so it can be tested on its own.
"""

from __future__ import annotations

import hmac
import ipaddress
import socket
from collections.abc import Mapping
from urllib.parse import urlsplit

TOKEN_HEADER = "X-Shelfwright-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")


def allowed_hosts(bind_host: str, port: int) -> frozenset[str]:
    """Every Host header value our own window or browser tab could send."""
    names = set(LOOPBACK_NAMES)
    if bind_host and bind_host not in ("0.0.0.0", "::", ""):
        names.add(f"[{bind_host}]" if ":" in bind_host else bind_host)
    hosts = {f"{name}:{port}" for name in names}
    if port == 80:
        hosts |= names
    return frozenset(h.lower() for h in hosts)


def allowed_origins(hosts: frozenset[str]) -> frozenset[str]:
    return frozenset(f"http://{h}" for h in hosts)


def check_request(method: str, headers: Mapping[str, str],
                  hosts: frozenset[str], token: str) -> str | None:
    """
    Why a request must be refused, or None when it may go ahead.

    `headers` is anything with a case-insensitive .get(), such as Flask's.
    """
    host = (headers.get("Host") or "").strip().lower()
    if host not in hosts:
        return "unexpected Host header"

    # Chromium-based browsers (WebView2 and Edge included) say outright where a
    # request came from. Anything from another site is refused, reads included:
    # the cover proxy is a GET, and an <img> on any page could otherwise use it.
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return "cross-site request"

    origin = (headers.get("Origin") or "").strip().lower()
    # "null" is what a sandboxed iframe sends, so it is refused like any other
    if origin and origin not in allowed_origins(hosts):
        return "unexpected Origin"

    if method.upper() not in SAFE_METHODS:
        sent = headers.get(TOKEN_HEADER) or ""
        if not token or not hmac.compare_digest(sent.encode(), token.encode()):
            return "missing or wrong request token"
    return None


# --------------------------------------------------------------------------- #
# outbound URLs (the cover proxy)
# --------------------------------------------------------------------------- #

def _is_public(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def public_https_url(url: str, resolve=socket.getaddrinfo) -> bool:
    """
    True when `url` is https and every address its host resolves to is on the
    public internet.

    The cover proxy fetches whatever URL the page hands it, so without this it
    would fetch https://192.168.1.1/ or https://localhost:9200/ just as happily.
    The check is repeated for every redirect hop by the caller.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return False
    try:
        infos = resolve(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    addrs = {info[4][0] for info in infos}
    try:
        return bool(addrs) and all(_is_public(a) for a in addrs)
    except ValueError:
        return False
