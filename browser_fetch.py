"""
Browser-header retry for ATS endpoints that 403 a plain scraper request.

Adapted from ai-job-search's tools/fetch_page.py + tools/robots_check.py
(MIT licensed). Trimmed down: no redirect-following SSRF hardening, no
proxy routing — your GitHub Actions runner doesn't need that threat model
since it's not accepting untrusted URLs from strangers. What's kept is the
part that actually matters for your problem: real browser headers, and a
robots.txt check so this never becomes "bypass a site that said no."

Honesty check before you reach for this: a plain 403 from a WAF default is
what this fixes. A Cloudflare/JS challenge page (look for "Checking your
browser" or a cf-mitigated cookie in the response) is NOT fixed by this —
curl can't run JavaScript. If Boston Children's Hospital is serving one of
those, this won't help and you'd need a real headless browser (Playwright),
which is a much bigger addition to a GitHub Actions pipeline (slower, needs
a browser binary in the runner image).

Usage:
    from browser_fetch import fetch_with_browser_headers, robots_allows

    if robots_allows(url):
        status, body = fetch_with_browser_headers(url)
        if status == 200:
            ...
    else:
        print(f"{url}: robots.txt disallows this path, not retrying")
"""

from __future__ import annotations

import urllib.request
import urllib.robotparser
from urllib.parse import urlsplit, urlunsplit

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)
ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
ACCEPT_LANGUAGE = "en-US,en;q=0.9"
TIMEOUT_SECONDS = 20
MAX_BYTES = 10 * 1024 * 1024


def robots_allows(url: str, user_agent: str = "*") -> bool:
    """True if the host's robots.txt permits fetching this path.

    Fails open on a 404 (no published policy = permission) and on any
    network error reading robots.txt itself (treated as unconfirmed ->
    allowed, since this is your own pipeline fetching career pages, not an
    untrusted mass-crawl). If you want the stricter fail-closed behavior
    the original tool uses, flip the except block to return False.
    """
    parts = urlsplit(url)
    robots_url = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
    rp = urllib.robotparser.RobotFileParser()
    rp.set_url(robots_url)
    try:
        rp.read()
    except Exception:
        return True
    return rp.can_fetch(user_agent, url)


def fetch_with_browser_headers(url: str) -> tuple[int, bytes]:
    """GET url with real browser headers. Returns (status_code, body_bytes).

    Raises urllib.error.URLError / HTTPError on transport failure -- catch
    those at the call site the same way you'd catch a requests exception.
    """
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": ACCEPT,
            "Accept-Language": ACCEPT_LANGUAGE,
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
        body = resp.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError(f"response exceeds {MAX_BYTES} bytes")
        return resp.status, body


def looks_like_js_challenge(body: bytes) -> bool:
    """Heuristic: is this a Cloudflare/bot-challenge page rather than real content?

    Not authoritative -- just enough to stop you debugging a "parser found
    nothing" bug when the real problem is "this isn't the page at all."
    """
    sample = body[:4000].lower()
    markers = (b"checking your browser", b"cf-mitigated", b"cf-chl", b"just a moment",
               b"enable javascript and cookies", b"challenge-platform")
    return any(m in sample for m in markers)
