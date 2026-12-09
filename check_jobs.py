"""
Job Alert Bot — checks company career pages for new postings.

Supported platforms (reliable, uses structured API):
  - Greenhouse  (boards-api.greenhouse.io)
  - Lever       (api.lever.co)
  - Workday     (*.myworkdayjobs.com, *.myworkdaysite.com)
  - Oracle Cloud / Fusion HCM (*.oraclecloud.com)
  - iCIMS       (*.icims.com)
  - Ashby       (jobs.ashbyhq.com)
  - Amazon      (amazon.jobs)

Also supported, but only when requested explicitly with
"type": "sitemap" in companies.json:
  - XML job sitemaps — for JS-rendered sites that still publish a
    sitemap of their postings (e.g. careers.flowserve.com).

Everything else falls back to an HTML scraper with strict junk
filtering. The fallback is better than nothing but will miss jobs
on JavaScript-rendered sites and may occasionally misidentify
non-job links. The Actions log prints which method was used for
each company so you can tell at a glance what's reliable vs not.
"""

import collections
import json
import os
import re
import sys
import time
from urllib.parse import (urlparse, parse_qs, urlencode, urlunparse,
                          quote, unquote)

import requests
from bs4 import BeautifulSoup

try:
    from sponsorship_filter import classify_sponsorship
except ImportError:
    classify_sponsorship = None

try:
    from rank_jobs import rank_posting
except ImportError:
    rank_posting = None

COMPANIES_FILE = "companies.json"
SEEN_FILE = "seen_jobs.json"
FILTERS_FILE = "filters.json"
STATE_FILE = "run_state.json"
PROFILE_FILE = "profile.json"

# Ceiling on Telegram messages per run. A company changing its URL, or a
# fetcher that starts seeing postings it previously truncated, can turn a
# routine run into thousands of "new" jobs — enough for Telegram to
# rate-limit the bot. Past this we send one summary instead; the full list
# is always in the Actions log, and state still updates so the next run
# is back to normal.
MAX_ALERTS_PER_RUN = 50

# A company that suddenly shows dozens of "new" postings has almost always
# just started working rather than having posted that many jobs since the
# last run. Past this many at once we record the board silently and send
# one summary instead.
RE_BASELINE_THRESHOLD = 30

# Workday and Oracle rate-limit by IP, and this bot now checks over a
# hundred boards per run. Without pacing, a burst earns a 429 and whole
# companies come back empty for the rest of the run.
REQUEST_GAP = 0.3            # minimum seconds between any two requests
SHARED_PROVIDER_GAP = 1.0    # Workday answers 429 to anything faster
# Stop starting new companies after this long, so a run always finishes
# (and commits its state) before the workflow timeout. Companies not
# reached are the stalest ones next run.
RUN_BUDGET_SECONDS = 40 * 60
RETRY_STATUSES = (429, 502, 503)
MAX_RETRIES = 3
RETRY_BACKOFF = 5            # seconds, doubled each attempt
_last_request = [0.0]

# Workday puts every tenant on its own subdomain (tenant.wd5.myworkdayjobs.com),
# but the 429s come from Workday's shared hosting, not the individual tenant —
# a block seen on one company's host says nothing about that one company, it
# says this run's source IP is being throttled by the provider as a whole.
# Once that's clear, retrying every other company on the same provider three
# times each just burns the run's time on a wall that isn't opening again
# this run. Give up on retries for that provider once, and go back to
# retrying it fresh next run.
_SHARED_PROVIDERS = ("myworkdayjobs.com", "myworkdaysite.com")
RATE_LIMIT_COOLDOWN = 240    # seconds to leave a provider alone after a 429 wall
RATE_LIMITED_UNTIL = {}      # provider -> time.monotonic() when we may retry


class ProviderCooling(Exception):
    """Provider is in its post-429 cooldown; try again later this run."""


def cooldown_left(url):
    return RATE_LIMITED_UNTIL.get(_provider_of(url), 0) - time.monotonic()


def _provider_of(url):
    host = urlparse(url).netloc
    for suffix in _SHARED_PROVIDERS:
        if host.endswith(suffix):
            return suffix
    return host
HEADERS = {
    # Keep this reasonably current. iCIMS (and likely others) reject
    # noticeably stale User-Agents with a bare 405 Method Not Allowed,
    # which looks like a broken endpoint rather than a blocked client.
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    # Deliberately no Accept-Encoding: requests advertises exactly what it
    # can decode. Hardcoding "br" without the brotli package installed makes
    # servers send brotli that we then hand to the parser as binary garbage.
    "Connection": "keep-alive",
}

# ── Known junk phrases the fallback scraper should always ignore ──
JUNK_TITLES = {
    "apply now", "see details", "see jobs", "view job", "view jobs",
    "view all jobs", "view job openings", "view all", "search jobs",
    "search", "log in", "log back in!", "sign in", "sign up",
    "job search", "saved jobs", "saved", "careers", "careers home",
    "careers overview", "welcome page", "read more", "learn more",
    "explore", "explore options", "explore benefits", "explore all opportunities",
    "join our talent community", "feel the difference", "ai at work",
    "here", "english", "back", "next", "previous", "home",
    "about us", "about", "contact", "contact us", "privacy", "privacy policy",
    "terms", "terms of use", "cookie policy", "sitemap", "faq",
    "manage application", "your career", "why work here",
    "job categories", "job category", "all categories", "all locations",
    "clear filters", "reset", "subscribe", "newsletter",
    "account security", "application status", "my applications",
    "india jobs", "job alerts", "job alert", "set up job alerts",
    "sign up for job alerts", "create alert", "email me jobs",
    "university & early career", "experienced professionals",
    "our satellite locations", "working at",
}

# Response markers that indicate a Cloudflare/bot-challenge page rather than
# a plain WAF 403 or a real error page. Distinguishes "send better headers"
# (fixable) from "needs a real browser" (not fixable by this bot at all).
_JS_CHALLENGE_MARKERS = (
    "checking your browser", "cf-mitigated", "cf-chl", "just a moment",
    "enable javascript and cookies", "challenge-platform",
)


def _diagnose_blocked_response(name, resp):
    """Log why a 403/503 happened, so a blocked company doesn't just look
    like a silent failure in the Actions log. Mirrors the existing Avature
    DIAG pattern below, generalized to any fetcher."""
    body_sample = (resp.text or "")[:2000].lower()
    is_challenge = any(m in body_sample for m in _JS_CHALLENGE_MARKERS)
    if is_challenge:
        print(f"  [BLOCKED] {name}: HTTP {resp.status_code} is a JS/Cloudflare "
              f"challenge page, not a plain WAF rule — browser headers alone "
              f"cannot pass this; it needs a real browser (Playwright) or "
              f"should be dropped from companies.json", file=sys.stderr)
    else:
        print(f"  [BLOCKED] {name}: HTTP {resp.status_code}, no challenge "
              f"markers found — may be a header/UA check worth tuning "
              f"(server: {resp.headers.get('Server', '?')})", file=sys.stderr)


def _request(method, url, **kwargs):
    """
    One outbound request, paced and retried.

    Every fetcher goes through here so the whole run shares a single
    request budget. On a rate-limit response we wait and try again rather
    than losing the company for the run — unless this provider has already
    used up a full retry cycle this run and lost, in which case we take
    the one-shot answer instead of waiting on a wall that isn't opening
    again this run.
    """
    provider = _provider_of(url)
    if cooldown_left(url) > 0:
        raise ProviderCooling(provider)
    retries = MAX_RETRIES
    r = None
    for attempt in range(retries + 1):
        min_gap = (SHARED_PROVIDER_GAP if provider in _SHARED_PROVIDERS
                   else REQUEST_GAP)
        gap = min_gap - (time.monotonic() - _last_request[0])
        if gap > 0:
            time.sleep(gap)
        _last_request[0] = time.monotonic()
        r = requests.request(method, url, **kwargs)
        if r.status_code not in RETRY_STATUSES or attempt == retries:
            if r.status_code in RETRY_STATUSES:
                print(f"  [RATE LIMIT] {provider} is throttling — pausing "
                      f"it for {RATE_LIMIT_COOLDOWN}s, other companies go "
                      f"on meanwhile", file=sys.stderr)
                RATE_LIMITED_UNTIL[provider] = (
                    time.monotonic() + RATE_LIMIT_COOLDOWN)
            return r
        try:
            retry_after = float(r.headers.get("Retry-After", 0))
        except ValueError:
            retry_after = 0
        wait = max(RETRY_BACKOFF * (2 ** attempt), min(retry_after, 60))
        print(f"  [RATE LIMIT] {r.status_code} from {urlparse(url).netloc}, "
              f"waiting {wait}s (attempt {attempt + 1}/{retries})",
              file=sys.stderr)
        time.sleep(wait)
    return r


def http_get(url, **kwargs):
    return _request("GET", url, **kwargs)


def http_post(url, **kwargs):
    return _request("POST", url, **kwargs)


def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def with_params(url, **overrides):
    """Return url with the given query params set (added or replaced)."""
    parts = urlparse(url)
    query = parse_qs(parts.query, keep_blank_values=True)
    for key, value in overrides.items():
        if value is None:
            query.pop(key, None)
        else:
            query[key] = [str(value)]
    return urlunparse(parts._replace(query=urlencode(query, doseq=True)))


# ═══════════════════════════════════════════════════════════════
# Filtering — location and role, applied to every company alike
# ═══════════════════════════════════════════════════════════════

US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC",
}

# State codes only count in a positional context — a bare "IN" or "OR"
# in free text is almost never Indiana or Oregon.
_STATE_CODES = "|".join(sorted(set(US_STATES.values())))
US_PATTERNS = [
    re.compile(r'\b(?:united states|usa|u\.s\.a?\.?)\b', re.I),
    re.compile(r'\bUS-[A-Z]{2}\b'),                      # iCIMS: US-CA-San Francisco
    re.compile(r',\s*(?:%s)\b' % _STATE_CODES),          # "Austin, TX"
    re.compile(r'^\s*(?:%s)\s*[-–]' % _STATE_CODES),     # "NY - Work from home"
    re.compile(r'[-–]\s*(?:%s)\s*$' % _STATE_CODES),     # "Chelmsford-MA"
    re.compile(r'\b(?:%s)\b' % "|".join(US_STATES), re.I),   # "Work At Home-Texas"
]

# Checked only after the US patterns, so "Birmingham, AL" stays a US hit.
NON_US_SIGNALS = [
    "india", "bengaluru", "bangalore", "hyderabad", "mumbai", "pune", "chennai",
    "gurgaon", "gurugram", "noida", "kolkata", "united kingdom", "england",
    "london", "manchester, uk", "edinburgh", "glasgow", "belfast", "dublin",
    "ireland", "france", "paris", "germany", "berlin", "munich", "frankfurt",
    "hamburg", "spain", "madrid", "barcelona", "italy", "milan", "rome",
    "netherlands", "amsterdam", "belgium", "brussels", "luxembourg",
    "switzerland", "zurich", "geneva", "austria", "vienna", "sweden",
    "stockholm", "norway", "oslo", "denmark", "copenhagen", "finland",
    "helsinki", "poland", "warsaw", "krakow", "czechia", "czech republic",
    "prague", "hungary", "budapest", "romania", "bucharest", "portugal",
    "lisbon", "greece", "athens", "turkey", "türkiye", "istanbul", "russia",
    "china", "shanghai", "beijing", "shenzhen", "hong kong", "taiwan",
    "taipei", "japan", "tokyo", "osaka", "korea", "seoul", "singapore",
    "malaysia", "kuala lumpur", "indonesia", "jakarta", "thailand",
    "bangkok", "vietnam", "philippines", "manila", "australia", "sydney",
    "melbourne", "brisbane", "perth", "new zealand", "auckland", "canada",
    "toronto", "vancouver", "montreal", "ottawa", "calgary", "mexico",
    "brazil", "sao paulo", "são paulo", "argentina", "buenos aires", "chile",
    "colombia", "bogota", "peru", "costa rica", "uae", "dubai", "abu dhabi",
    "saudi arabia", "riyadh", "qatar", "doha", "israel", "tel aviv", "egypt",
    "south africa", "johannesburg", "nigeria", "kenya", "morocco",
]


def load_filters():
    raw = load_json(FILTERS_FILE, {})
    loc = raw.get("location", {})
    roles = raw.get("roles", {})
    return {
        "location_enabled": loc.get("enabled", False),
        "countries": {c.upper() for c in loc.get("countries", [])},
        "include_unknown": loc.get("include_unknown", True),
        "roles_enabled": roles.get("enabled", False),
        "include": [s.lower() for s in roles.get("include", [])],
        "exclude": [s.lower() for s in roles.get("exclude", [])],
        "search_keywords": raw.get("search_keywords", []),
    }


def classify_location(text, country_code=None):
    """
    Return "US", "OTHER", or "UNKNOWN".

    Prefers an explicit country code where the platform gives us one
    (Oracle and Amazon do); otherwise reads the human-readable location
    string, checking US signals before foreign ones so that genuinely
    ambiguous city names like Birmingham resolve correctly when the
    state is present.
    """
    if country_code:
        code = country_code.strip().upper()
        if code in ("US", "USA", "UNITED STATES"):
            return "US"
        if code:
            return "OTHER"

    if not text:
        return "UNKNOWN"
    text = text.strip()
    if not text:
        return "UNKNOWN"

    for pattern in US_PATTERNS:
        if pattern.search(text):
            return "US"

    lowered = text.lower()
    for signal in NON_US_SIGNALS:
        if signal in lowered:
            return "OTHER"

    return "UNKNOWN"


def location_allowed(job, filters):
    if not filters["location_enabled"] or not filters["countries"]:
        return True
    verdict = classify_location(job.get("location"), job.get("country_code"))
    if verdict == "UNKNOWN":
        return filters["include_unknown"]
    return verdict in filters["countries"]


def role_allowed(title, filters):
    if not filters["roles_enabled"]:
        return True
    lowered = (title or "").lower()
    if filters["include"] and not any(k in lowered for k in filters["include"]):
        return False
    if any(k in lowered for k in filters["exclude"]):
        return False
    return True


def apply_filters(jobs, filters):
    """Drop jobs that fail the role or location rules. Returns (kept, stats)."""
    kept = {}
    dropped_role = dropped_location = 0
    for job_id, job in jobs.items():
        if not role_allowed(job.get("title"), filters):
            dropped_role += 1
            continue
        if not location_allowed(job, filters):
            dropped_location += 1
            continue
        kept[job_id] = job
    return kept, {"role": dropped_role, "location": dropped_location}


# ═══════════════════════════════════════════════════════════════
# Platform detection — each returns parsed parts or None
# ═══════════════════════════════════════════════════════════════

def get_greenhouse_slug(url):
    m = re.search(r"greenhouse\.io/([a-zA-Z0-9\-_]+)", url)
    return m.group(1) if m else None


def get_lever_slug(url):
    m = re.search(r"lever\.co/([a-zA-Z0-9\-_]+)", url)
    return m.group(1) if m else None


def get_workday_parts(url):
    """
    Workday URLs:
      https://{tenant}.wd{N}.myworkdayjobs.com/{site}
      https://{tenant}.wd{N}.myworkdayjobs.com/en-US/{site}
      https://wd{N}.myworkdaysite.com/recruiting/{tenant}/{site}
    """
    m = re.search(
        r'https?://([a-zA-Z0-9\-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}(?:-[A-Z]{2})?/)?([a-zA-Z0-9\-_]+)',
        url
    )
    if m:
        return m.group(1), m.group(2), m.group(3)
    m = re.search(
        r'https?://(wd\d+)\.myworkdaysite\.com/recruiting/([a-zA-Z0-9\-_]+)/([a-zA-Z0-9\-_]+)',
        url
    )
    if m:
        dc, tenant, site = m.group(1), m.group(2), m.group(3)
        return tenant, dc, site
    return None


def get_oracle_cloud_parts(url):
    """Oracle Cloud (Fusion HCM): *.oraclecloud.com with /sites/{SITE}/"""
    m = re.search(r'https?://([a-zA-Z0-9\-]+)\.fa\.(?:[a-zA-Z0-9]+\.)?oraclecloud\.com', url)
    site_m = re.search(r'sites/([A-Za-z0-9_\-]+)', url)
    if not m or not site_m:
        return None
    host = re.search(r'https?://([a-zA-Z0-9\-\.]+\.oraclecloud\.com)', url).group(1)
    return host, site_m.group(1)


def get_icims_parts(url):
    """
    iCIMS URLs:
      https://{company}.icims.com/jobs/search?ss=1
      https://careers-{company}.icims.com/jobs/search?ss=1
    Returns the base URL (everything before /jobs/) or None.
    """
    if "icims.com" not in url:
        return None
    m = re.search(r'(https?://[a-zA-Z0-9\-\.]+\.icims\.com)', url)
    return m.group(1) if m else None


def get_ashby_slug(url):
    """Ashby: https://jobs.ashbyhq.com/{company}"""
    m = re.search(r'jobs\.ashbyhq\.com/([a-zA-Z0-9\-_]+)', url)
    return m.group(1) if m else None


def get_avature_parts(url):
    """
    Avature career portals. Tenants name the middle path segment
    differently (careers, externaljobs, careersmarketplace), so only
    /SearchJobs or /AllJobs is treated as fixed.
    """
    m = re.match(r'^(https?://[^/]+(?:/[a-z]{2}_[A-Z]{2})?/[A-Za-z]+/SearchJobs)'
                 r'(?:/([^/?#]+))?/?(?:\?(.*))?$', url)
    if m:
        return m.group(1), m.group(2), m.group(3) or "", "searchjobs"
    m = re.match(r'^(https?://[^/]+/careersmarketplace/[A-Za-z]+)/?(?:\?(.*))?$', url)
    if m:
        return m.group(1), None, m.group(2) or "", "marketplace"
    return None


def get_phenom_base(url):
    """
    Phenom People sites render their job list with JavaScript, so scraping
    the HTML returns nothing. The page itself fetches the list from a
    public JSON endpoint at /widgets on the same host, which we call
    directly. Override with "type": "phenom" for one this misses.
    """
    if not re.search(r'/job-search-results|/us/en/search-results'
                     r'|/search-jobs|[?&]pid=\d+', url):
        return None
    m = re.match(r'(https?://[^/]+)', url)
    return m.group(1) if m else None


def is_amazon(url):
    """Amazon runs its own job board with a public search.json endpoint."""
    return bool(re.search(r'(^|\.)amazon\.jobs', urlparse(url).netloc))


# ═══════════════════════════════════════════════════════════════
# Fetchers — one per platform
# ═══════════════════════════════════════════════════════════════

def fetch_greenhouse(slug):
    api = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    r = http_get(api, headers=HEADERS, timeout=20)
    r.raise_for_status()
    jobs = r.json().get("jobs", [])
    return {str(j["id"]): {"title": j["title"], "url": j["absolute_url"],
                           "location": (j.get("location") or {}).get("name")}
            for j in jobs}


def fetch_lever(slug):
    api = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    r = http_get(api, headers=HEADERS, timeout=20)
    r.raise_for_status()
    jobs = r.json()
    return {j["id"]: {"title": j["text"], "url": j["hostedUrl"],
                      "location": (j.get("categories") or {}).get("location")}
            for j in jobs}


def workday_us_facet(api, country_names):
    """
    Workday exposes a locationCountry facet whose IDs are tenant-specific,
    but they're listed in any search response, so we can look ours up at
    runtime. Not every tenant publishes it (US-only employers generally
    don't) — returns None there and we fall back to filtering on the
    location text.
    """
    r = http_post(
        api,
        json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""},
        headers={**HEADERS, "Content-Type": "application/json"},
        timeout=30,
    )
    r.raise_for_status()
    stack = list(r.json().get("facets", []))
    while stack:
        node = stack.pop()
        values = node.get("values") or []
        if node.get("facetParameter") == "locationCountry":
            for v in values:
                if any(n.lower() in v.get("descriptor", "").lower() for n in country_names):
                    return v.get("id")
        stack.extend(v for v in values if isinstance(v, dict) and v.get("values"))
    return None


def _workday_page(api, facets, search_text, offset, limit):
    r = http_post(
        api,
        json={"appliedFacets": facets, "limit": limit, "offset": offset,
              "searchText": search_text},
        headers={**HEADERS, "Content-Type": "application/json",
                 "Accept": "application/json"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def fetch_workday(tenant, dc, site, base_url, filters=None, max_jobs=4000):
    """
    Workday's cxs endpoint reports `total` only on the first response —
    later pages come back with total=0. Capture it once, or the
    `offset >= total` check trips on page two and silently truncates
    every company to the first 40 postings.

    Rather than pull every posting and filter afterwards, we run one
    search per configured keyword and union the results — CVS Health is
    19,000 postings unfiltered but a few hundred across the analyst
    keywords. A `?q=` on the career-page URL still wins if present.
    """
    filters = filters or {}
    api = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"

    url_q = parse_qs(urlparse(base_url).query).get("q", [""])[0]
    searches = [url_q] if url_q else (filters.get("search_keywords") or [""])

    applied = {}
    if filters.get("location_enabled") and "US" in filters.get("countries", set()):
        facet_id = workday_us_facet(api, ["United States"])
        if facet_id:
            applied["locationCountry"] = [facet_id]

    jobs = {}
    for search_text in searches:
        offset = 0
        limit = 20
        total = None
        while True:
            data = _workday_page(api, applied, search_text, offset, limit)
            postings = data.get("jobPostings", [])
            if not postings:
                break
            if total is None:
                total = data.get("total", 0)
            for p in postings:
                path = p.get("externalPath", "")
                job_id = path or p.get("title", "")
                jobs[job_id] = {
                    "title": p.get("title", "Untitled"),
                    # externalPath is "/job/Location/Title_R123" — relative to
                    # the career *site*, not the host. Without the site segment
                    # every link 404s.
                    "url": f"https://{tenant}.{dc}.myworkdayjobs.com/{site}{path}",
                    "location": p.get("locationsText"),
                }
            offset += limit
            if offset >= total or len(postings) < limit:
                break
            if offset >= max_jobs:
                print(f"  [WARN] Workday: stopped at {max_jobs} of {total} for "
                      f"search {search_text!r}", file=sys.stderr)
                break
    return jobs


def fetch_oracle_cloud(host, site_number, filters=None, max_jobs=4000):
    """
    Oracle Fusion HCM ("Oracle Recruiting Cloud").

    Two things this endpoint is fussy about, both of which silently
    return an empty requisitionList if you get them wrong:
      - `expand` must be present, otherwise the response comes back
        with the search metadata but no jobs attached.
      - The job page is keyed on `Id`, NOT `RequisitionNumber` —
        several tenants (JPMorgan among them) don't populate
        RequisitionNumber at all, which yields .../job/ links.
    """
    filters = filters or {}
    api = f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    searches = filters.get("search_keywords") or [None]
    jobs = {}
    for keyword in searches:
        offset = 0
        limit = 200
        total = None
        while True:
            finder = f"findReqs;siteNumber={site_number}"
            if keyword:
                finder += f",keyword={keyword}"
            finder += f",limit={limit},offset={offset},sortBy=POSTING_DATES_DESC"
            params = {
                "onlyData": "true",
                "expand": "requisitionList.secondaryLocations,flexFieldsFacet.values",
                "finder": finder,
            }
            r = http_get(api, params=params, headers=HEADERS, timeout=30)
            r.raise_for_status()
            items = r.json().get("items", [])
            if not items:
                break
            if total is None:
                total = items[0].get("TotalJobsCount")
            reqs = items[0].get("requisitionList", [])
            if not reqs:
                break
            for job in reqs:
                job_id = job.get("Id") or job.get("RequisitionNumber")
                if not job_id:
                    continue
                jobs[str(job_id)] = {
                    "title": job.get("Title", "Untitled"),
                    "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site_number}/job/{job_id}",
                    "location": job.get("PrimaryLocation"),
                    "country_code": job.get("PrimaryLocationCountry"),
                }
            offset += limit
            if len(reqs) < limit:
                break
            if offset >= max_jobs:
                print(f"  [WARN] Oracle Cloud: stopped at {max_jobs} of {total} for "
                      f"keyword {keyword!r}", file=sys.stderr)
                break
    return jobs


def icims_row_location(anchor):
    """
    iCIMS listings carry per-row metadata as <dt>label</dt><dd>value</dd>
    pairs — commonly "Job Locations" (US-CA-San Francisco) and "Country".
    Not every portal enables them; returns {} when absent, which leaves
    the job's location unknown rather than guessing.
    """
    row = anchor
    for _ in range(6):
        row = row.parent
        if row is None:
            return {}
        classes = " ".join(row.get("class") or [])
        if "row" in classes.split() or "iCIMS_JobsTable" in classes:
            break
    else:
        return {}

    found = {}
    for tag in row.find_all("div", class_="iCIMS_JobHeaderTag"):
        label = tag.find("dt")
        value = tag.find("dd")
        if not label or not value:
            continue
        key = label.get_text(strip=True).lower()
        text = value.get_text(" ", strip=True)
        if "location" in key:
            found["location"] = text
        elif "country" in key:
            found["country_code"] = text
    return found


def fetch_icims(base_url, original_url, max_pages=40):
    """
    iCIMS career portals have job links that follow a consistent
    pattern: /jobs/{job_id}/job — much more reliable than the generic
    fallback since we can filter on URL structure instead of guessing
    from link text. Uses the original user-provided URL directly,
    since different iCIMS instances reject constructed search URLs.

    Two portal quirks worth knowing:
      - `in_iframe=1` is required. Without it many instances answer
        the search URL with a bare 405 Method Not Allowed.
      - Results are 20 per page, paged with `pr=0,1,2...`. Paging past
        the end returns 200 with no job links, which is how we stop.
    """
    jobs = {}
    seen_ids = set()
    for page in range(max_pages):
        url = with_params(original_url, ss=1, in_iframe=1, pr=page)
        r = http_get(url, headers=HEADERS, timeout=20)
        if r.status_code in (403, 503):
            _diagnose_blocked_response(original_url, r)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        page_ids = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            # iCIMS job links look like /jobs/1234/job or /jobs/1234/title
            m = re.search(r'/jobs/(\d+)/', href)
            if not m:
                continue
            job_id = m.group(1)
            page_ids.add(job_id)
            if job_id in jobs:  # first link text for this ID wins
                continue
            text = a.get_text(strip=True)
            # Clean up iCIMS's "TitleActual Job Name" prefix pattern
            text = re.sub(r'^(Job\s*)?Title', '', text).strip()
            if not text or len(text) < 4 or text.lower() in JUNK_TITLES:
                continue
            full_url = href if href.startswith("http") else requests.compat.urljoin(base_url, href)
            # Drop in_iframe so the link opens as a normal page in Telegram
            jobs[job_id] = {"title": text, "url": with_params(full_url, in_iframe=None)}
            jobs[job_id].update(icims_row_location(a))

        # Empty page = past the end. A page with no IDs we haven't already
        # seen means the portal ignored `pr` and re-served an earlier page;
        # stop in either case rather than loop to max_pages.
        if not page_ids - seen_ids:
            break
        seen_ids |= page_ids
    else:
        print(f"  [WARN] iCIMS: stopped at max_pages={max_pages} "
              f"({len(jobs)} postings) — listing may be truncated", file=sys.stderr)
    return jobs


def fetch_ashby(slug):
    """Ashby has a proper public JSON API, same category as Greenhouse/Lever."""
    api = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    r = http_get(api, headers=HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()
    jobs = {}
    for job in data.get("jobs", []):
        job_id = job.get("id", "")
        title = job.get("title", "Untitled")
        job_url = f"https://jobs.ashbyhq.com/{slug}/{job_id}"
        jobs[job_id] = {"title": title, "url": job_url,
                        "location": job.get("location")}
    return jobs


def fetch_avature(url, filters=None, max_pages=60):
    """
    Avature renders its results server-side, so this scrapes the search
    page rather than calling an API. Query params already on the
    companies.json URL are kept, so any location facet set in the browser
    keeps filtering server-side.
    """
    filters = filters or {}
    parts = get_avature_parts(url)
    if not parts:
        return {}
    prefix, url_keyword, query, style = parts
    host = re.match(r'(https?://[^/]+)', url).group(1)

    # Tenants name the paging params differently: jobRecordsPerPage,
    # folderRecordsPerPage, pipelineRecordsPerPage. Read the prefix out of
    # the URL rather than guessing it.
    named = re.search(r'([A-Za-z]+)RecordsPerPage', query)
    if style == "marketplace":
        per_page, offset_key = "pipelineRecordsPerPage", "pipelineOffset"
        searches = [None]
    else:
        per_page, offset_key = "jobRecordsPerPage", "jobOffset"
        searches = ([url_keyword] if url_keyword
                    else (filters.get("search_keywords") or [None]))
    if named:
        per_page = f"{named.group(1)}RecordsPerPage"
        offset_key = f"{named.group(1)}Offset"

    # Tenants cap records-per-page and return nothing when asked for more.
    # A silent cap would sample rather than page if the offset step did not
    # match, so keep the two equal. 25 is the value seen working live.
    page_size = 25
    jobs = {}
    probe = None
    for keyword in searches:
        target = f"{prefix}/{quote(keyword)}" if keyword else prefix
        base = f"{target}?{query}" if query else target
        seen_ids = set()
        for page in range(max_pages):
            page_url = with_params(base, listFilterMode=1,
                                   **{per_page: page_size,
                                      offset_key: page * page_size})
            r = http_get(page_url, headers=HEADERS, timeout=30)
            r.raise_for_status()
            if probe is None:
                probe = (page_url, r.status_code, r.text)
            soup = BeautifulSoup(r.text, "html.parser")

            page_ids = set()
            for a in soup.find_all("a", href=True):
                # Anchored so the social-share links in each row cannot
                # match the job they point at. The title slug is optional:
                # CBRE uses /JobDetail/{slug}/{id}, Siemens /JobDetail/{id}.
                m = re.match(
                    r'^(?:https?://[^/]+)?/(?:[a-z]{2}_[A-Z]{2}/)?'
                    r'[A-Za-z]+/JobDetail/(?:([^/?#]+)/)?(\d+)',
                    a["href"])
                if not m:
                    continue
                slug, job_id = m.group(1), m.group(2)
                page_ids.add(job_id)
                if job_id in jobs:
                    continue
                text = a.get_text(" ", strip=True)
                if len(text) > 3:
                    title = text
                elif slug:
                    title = unquote(slug).replace("-", " ")
                else:
                    title = f"Job {job_id}"
                jobs[job_id] = {
                    "title": title,
                    "url": (a["href"] if a["href"].startswith("http")
                            else requests.compat.urljoin(host, a["href"])),
                }

            # Empty page = past the end. No new IDs = the portal ignored
            # our offset and re-served an earlier page; stop either way.
            if not page_ids - seen_ids:
                break
            seen_ids |= page_ids
        else:
            print(f"  [WARN] Avature: stopped at max_pages={max_pages} for "
                  f"keyword {keyword!r} — may be truncated", file=sys.stderr)

    if not jobs and probe is not None:
        purl, status, body = probe
        low = body.lower()
        print(f"  [Avature] DIAG HTTP {status}, {len(body)} bytes, "
              f"JobDetail x{body.count('JobDetail')}, "
              f"captcha x{low.count('captcha')}, "
              f"cloudflare x{low.count('cloudflare')}", file=sys.stderr)
        t = re.search(r'<title[^>]*>(.*?)</title>', body, re.S | re.I)
        print(f"  [Avature] DIAG title: "
              f"{t.group(1).strip()[:110] if t else '(none)'}", file=sys.stderr)
        print(f"  [Avature] DIAG url: {purl}", file=sys.stderr)
    return jobs


def fetch_phenom(base, filters=None, max_jobs=3000):
    """
    Phenom's own front-end calls this endpoint, so we call it the same way:
    one POST per page to {host}/widgets, no key and no login. Without
    jobs=true the response carries totalHits but no records. Sorting on
    dateCreated puts the newest first, so a truncated run still sees
    everything recent.
    """
    api = f"{base}/widgets"
    page_size = 100
    jobs = {}
    reported = False
    for offset in range(0, max_jobs, page_size):
        payload = {"ddoKey": "refineSearch", "jobs": True,
                   "from": offset, "size": page_size,
                   "sort": {"order": "desc", "field": "dateCreated"}}
        r = http_post(api, json=payload,
                      headers={**HEADERS, "Content-Type": "application/json"},
                      timeout=30)
        r.raise_for_status()
        data = (r.json().get("refineSearch") or {}).get("data") or {}
        batch = data.get("jobs") or []
        if not batch:
            break
        if not reported:
            # Tenants vary in what they call these fields; print the real
            # key names once so they can be pinned down from the log.
            print(f"  [Phenom] first record fields: {sorted(batch[0].keys())}",
                  file=sys.stderr)
            reported = True
        for j in batch:
            job_id = str(j.get("jobSeqNo") or j.get("jobId")
                         or j.get("reqId") or j.get("id") or "")
            if not job_id:
                continue
            loc = (j.get("cityStateCountry") or j.get("location")
                   or ", ".join(x for x in (j.get("city"), j.get("state")) if x)
                   or None)
            href = (j.get("applyUrl") or j.get("jobUrl") or j.get("url")
                    or f"/job/{job_id}")
            jobs[job_id] = {
                "title": j.get("title") or j.get("jobTitle") or "Untitled",
                "url": (href if href.startswith("http")
                        else requests.compat.urljoin(base, href)),
                "location": loc,
                "country_code": j.get("country") or j.get("countryCode"),
            }
        if len(batch) < page_size:
            break
    else:
        print(f"  [WARN] Phenom: stopped at {max_jobs} — may be truncated",
              file=sys.stderr)
    return jobs


def fetch_amazon(url, filters=None, max_jobs=2000):
    """
    amazon.jobs backs its search page with a public JSON endpoint at
    /en/search.json. Any filters on the URL the user supplied
    (base_query, category, location, ...) are passed straight through,
    which matters here: unfiltered, Amazon returns 10,000+ postings.
    result_limit is capped at 100 by the server — asking for more
    returns a null job list rather than an error.
    """
    filters = filters or {}
    user_params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    api = "https://www.amazon.jobs/en/search.json"
    searches = ([user_params["base_query"]] if user_params.get("base_query")
                else (filters.get("search_keywords") or [""]))
    jobs = {}
    for keyword in searches:
        offset = 0
        limit = 100
        total = None
        while True:
            params = {**user_params, "base_query": keyword,
                      "result_limit": limit, "offset": offset, "sort": "recent"}
            r = http_get(api, params=params, headers=HEADERS, timeout=30)
            r.raise_for_status()
            data = r.json()
            batch = data.get("jobs") or []
            if not batch:
                break
            if total is None:
                total = data.get("hits")
            for job in batch:
                job_id = str(job.get("id_icims") or job.get("id") or "")
                if not job_id:
                    continue
                jobs[job_id] = {
                    "title": job.get("title", "Untitled"),
                    "url": "https://www.amazon.jobs" + job.get("job_path", ""),
                    "location": job.get("normalized_location"),
                    "country_code": job.get("country_code"),
                }
            offset += limit
            if len(batch) < limit:
                break
            if offset >= max_jobs:
                print(f"  [WARN] Amazon: stopped at {max_jobs} of {total} for "
                      f"query {keyword!r}", file=sys.stderr)
                break
    return jobs


def fetch_sitemap(url):
    """
    Last resort for JS-rendered career sites that still publish an XML
    sitemap of their postings (Flowserve is the case this was built for).

    Opt in per company with "type": "sitemap" — it can't be detected
    from the URL. Follows a sitemap index one level down into any child
    sitemap whose name mentions jobs. Titles come from the URL slug,
    since a sitemap carries no title field.
    """
    def read(target):
        resp = http_get(target, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "xml")

    root = url if url.rstrip("/").endswith(".xml") else requests.compat.urljoin(url, "/sitemap.xml")
    soup = read(root)
    locs = [loc.get_text(strip=True) for loc in soup.find_all("loc")]

    # A sitemap index points at child sitemaps; follow the job ones.
    if soup.find("sitemapindex"):
        children = [u for u in locs if "job" in u.lower()]
        if not children:
            print(f"  [WARN] sitemap: no job sitemap found in index {root}", file=sys.stderr)
            return {}
        locs = []
        for child in children:
            locs += [loc.get_text(strip=True) for loc in read(child).find_all("loc")]

    jobs = {}
    for job_url in locs:
        # e.g. /bridgeville-pa/manual-machinist/2AB5BF82.../job/
        m = re.search(r'/([^/]+)/([^/]+)/([0-9A-Fa-f]{16,})/job/?$', job_url)
        if not m:
            continue
        place_slug, title_slug, job_id = m.group(1), m.group(2), m.group(3)

        # The place slug ends in a region code: "bridgeville-pa" (US) or
        # "queretaro-mex" (not). A 2-letter US state code is the only thing
        # we treat as a positive match; anything else is a foreign posting.
        parts = place_slug.split("-")
        region = parts[-1].upper() if len(parts) > 1 else ""
        location = f"{' '.join(parts[:-1]).title()}, {region}" if region else place_slug.title()
        jobs[job_id] = {
            "title": title_slug.replace("-", " ").title(),
            "url": job_url,
            "location": location,
            "country_code": "US" if region in set(US_STATES.values()) else region,
        }
    return jobs


def is_junk_title(text):
    """Check if a scraped title is likely navigation junk, not a real job."""
    cleaned = text.strip().lower()
    # Exact match against known junk
    if cleaned in JUNK_TITLES:
        return True
    # Starts with known junk prefix
    for junk in JUNK_TITLES:
        if cleaned.startswith(junk):
            return True
    # Too short to be a real job title
    if len(cleaned) < 8:
        return True
    # All one word (real job titles are almost always 2+ words)
    if len(cleaned.split()) < 2:
        return True
    # Contains no letters (just symbols/numbers)
    if not re.search(r'[a-zA-Z]', cleaned):
        return True
    return False


def fetch_generic(url):
    """
    Best-effort fallback for unrecognized career sites.
    Now with much stricter filtering to reduce junk alerts.
    """
    r = http_get(url, headers=HEADERS, timeout=20)
    if r.status_code in (403, 503):
        _diagnose_blocked_response(url, r)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    jobs = {}
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True)
        href = a["href"]
        if not text or len(text) < 8 or len(text) > 120:
            continue
        # Clean up common prefixes iCIMS-style sites add
        text = re.sub(r'^(Job\s*)?Title\s*', '', text).strip()
        if is_junk_title(text):
            continue
        # Must have BOTH a title-like signal AND a link-like signal
        # (old version accepted either/or, which was too loose)
        title_signal = re.search(
            r"\b(analyst|manager|engineer|associate|specialist|coordinator|"
            r"director|lead|intern|consultant|scientist|developer|designer|"
            r"administrator|architect|accountant|advisor|assistant|attorney|"
            r"nurse|physician|technician|supervisor|representative|officer|"
            r"recruiter|paralegal|planner|buyer|auditor|controller)\b",
            text, re.IGNORECASE
        )
        link_signal = re.search(
            r"(job[s]?/|career|position|opening|requisition|req|posting|apply|vacancies)",
            href, re.IGNORECASE
        )
        if title_signal and link_signal:
            full_url = href if href.startswith("http") else requests.compat.urljoin(url, href)
            job_id = full_url
            jobs[job_id] = {"title": text, "url": full_url}
    return jobs


# ═══════════════════════════════════════════════════════════════
# Main router — detects platform, calls the right fetcher
# ═══════════════════════════════════════════════════════════════

def fetch_company_jobs(company, filters=None):
    filters = filters or {}
    url = company["url"]
    name = company["name"]

    gh_slug = get_greenhouse_slug(url)
    lv_slug = get_lever_slug(url)
    wd_parts = get_workday_parts(url)
    oc_parts = get_oracle_cloud_parts(url)
    icims_base = get_icims_parts(url)
    ashby_slug = get_ashby_slug(url)
    av_parts = get_avature_parts(url)
    ph_base = get_phenom_base(url)

    try:
        # Explicit override in companies.json wins over URL sniffing
        forced = company.get("type")
        if forced == "sitemap":
            print(f"  [Sitemap] {name}")
            return fetch_sitemap(url)
        elif forced == "phenom":
            host = re.match(r'(https?://[^/]+)', url).group(1)
            print(f"  [Phenom] {name} (forced, host={host})")
            return fetch_phenom(host, filters)
        elif forced:
            print(f"  [WARN] {name}: unknown type '{forced}' — falling through to "
                  f"auto-detection", file=sys.stderr)

        if is_amazon(url):
            print(f"  [Amazon] {name}")
            return fetch_amazon(url, filters)
        elif gh_slug:
            print(f"  [Greenhouse] {name}")
            return fetch_greenhouse(gh_slug)
        elif lv_slug:
            print(f"  [Lever] {name}")
            return fetch_lever(lv_slug)
        elif wd_parts:
            tenant, dc, site = wd_parts
            print(f"  [Workday] {name} (tenant={tenant}, dc={dc}, site={site})")
            return fetch_workday(tenant, dc, site, url, filters)
        elif oc_parts:
            host, site_number = oc_parts
            print(f"  [Oracle Cloud] {name} (host={host}, site={site_number})")
            return fetch_oracle_cloud(host, site_number, filters)
        elif icims_base:
            print(f"  [iCIMS] {name} (base={icims_base})")
            return fetch_icims(icims_base, url)
        elif ashby_slug:
            print(f"  [Ashby] {name} (slug={ashby_slug})")
            return fetch_ashby(ashby_slug)
        elif av_parts:
            print(f"  [Avature] {name} (style={av_parts[3]}, "
                  f"keyword={av_parts[1]})")
            jobs = fetch_avature(url, filters)
            # Some tenants only answer with their own facet params present,
            # and careersmarketplace uses a different job-link shape. Rather
            # than regress to zero, hand those to the old scraper.
            if not jobs:
                print(f"  [Avature] {name}: 0 links — falling back to "
                      f"generic scraper")
                return fetch_generic(url)
            return jobs
        elif ph_base:
            print(f"  [Phenom] {name} (host={ph_base})")
            try:
                jobs = fetch_phenom(ph_base, filters)
            except Exception as e:
                print(f"  [Phenom] {name}: {e} — not a real Phenom "
                      f"endpoint, falling back to generic scraper",
                      file=sys.stderr)
                return fetch_generic(url)
            if not jobs:
                print(f"  [Phenom] {name}: 0 jobs — falling back to "
                      f"generic scraper")
                return fetch_generic(url)
            return jobs
        else:
            # Safety net warnings for near-misses
            if "myworkdayjobs.com" in url or "myworkdaysite.com" in url:
                print(f"  [WARN] {name}: looks like Workday but URL wasn't recognized — check URL format", file=sys.stderr)
            elif "oraclecloud.com" in url:
                print(f"  [WARN] {name}: looks like Oracle Cloud but URL wasn't recognized — check URL format", file=sys.stderr)
            elif "icims.com" in url:
                print(f"  [WARN] {name}: looks like iCIMS but URL wasn't recognized — check URL format", file=sys.stderr)
            print(f"  [Fallback scraper] {name} — results may be unreliable")
            return fetch_generic(url)
    except Exception as e:
        print(f"  [ERROR] {name}: {e}", file=sys.stderr)
        return None


def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_ids_raw = os.environ.get("TELEGRAM_CHAT_ID", "")
    # dict.fromkeys de-duplicates while keeping order: the same id twice in
    # the secret would otherwise send every alert twice.
    chat_ids = list(dict.fromkeys(
        c.strip() for c in chat_ids_raw.split(",") if c.strip()))

    if not token or not chat_ids:
        print("[WARN] Telegram credentials not set — printing instead:")
        print(message)
        return

    api = f"https://api.telegram.org/bot{token}/sendMessage"
    for chat_id in chat_ids:
        try:
            http_post(api, data={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": False
            }, timeout=20)
        except Exception as e:
            print(f"  [ERROR] Failed to send to chat_id {chat_id}: {e}")


def spread_by_provider(companies):
    """
    Keep the incoming order, but mix the shared-provider boards (Workday)
    evenly among the rest, so Workday is never hit back to back — that is
    what trips its throttle.
    """
    shared = [c for c in companies if _provider_of(c["url"]) in _SHARED_PROVIDERS]
    others = [c for c in companies if _provider_of(c["url"]) not in _SHARED_PROVIDERS]
    if not shared or not others:
        return companies
    out = []
    step = len(others) / len(shared)
    taken = 0
    for i, c in enumerate(shared):
        upto = round((i + 1) * step)
        out.extend(others[taken:upto])
        taken = upto
        out.append(c)
    out.extend(others[taken:])
    return out


def interleave_by_company(pending):
    """
    Reorder (name, job_id, job) entries round-robin across companies, so
    one employer with hundreds of new postings cannot fill the alert
    budget and bury everyone listed after it.
    """
    buckets = {}
    for item in pending:
        buckets.setdefault(item[0], []).append(item)
    out = []
    while buckets:
        for name in list(buckets):
            out.append(buckets[name].pop(0))
            if not buckets[name]:
                del buckets[name]
    return out


# ═══════════════════════════════════════════════════════════════
# Sponsorship gate + optional ranking, applied only to postings that
# are actually about to be alerted (bounded set, not every job scraped)
# ═══════════════════════════════════════════════════════════════

def fetch_posting_text(url, max_chars=8000):
    """Plain text of a single job posting page, for the sponsorship/
    ranking checks below. Reuses the same paced http_get as everything
    else, so this doesn't add an unthrottled burst of requests."""
    r = http_get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    return text[:max_chars]


def screen_pending(pending):
    """
    Run the sponsorship gate (and ranking, if configured) on postings
    that are about to be alerted. Returns (keep, dropped_sponsorship).

    Only touches `pending` (already capped at MAX_ALERTS_PER_RUN-ish
    size by the caller) — not every job in seen_jobs.json — so this adds
    at most one extra request per *new* posting per run, not per company.
    Failures here (site blocks the posting-page fetch, Gemini call
    errors, etc.) fail open: the posting still gets alerted without a
    score rather than silently vanishing, and the reason is logged.
    """
    if classify_sponsorship is None:
        return pending, []

    profile = load_json(PROFILE_FILE, None)
    kept, dropped = [], []
    for name, job_id, job in pending:
        try:
            text = fetch_posting_text(job["url"])
        except Exception as e:
            print(f"  [SCREEN] {name} - {job['title']}: couldn't fetch "
                  f"posting text ({e}) — alerting without a sponsorship/"
                  f"fit check", file=sys.stderr)
            kept.append((name, job_id, job))
            continue

        verdict, note = classify_sponsorship(text)
        job["sponsorship_verdict"] = verdict
        if note:
            job["sponsorship_note"] = note
        if verdict == "FAIL":
            print(f"  [SPONSORSHIP FAIL] {name} - {job['title']}: {note}")
            dropped.append((name, job_id, job))
            continue

        if rank_posting is not None and profile is not None:
            try:
                result = rank_posting(text, profile)
                job["rank"] = result
            except Exception as e:
                print(f"  [RANK] {name} - {job['title']}: ranking failed "
                      f"({e}) — alerting without a score", file=sys.stderr)

        kept.append((name, job_id, job))
    return kept, dropped


def main():
    companies = load_json(COMPANIES_FILE, [])
    seen = load_json(SEEN_FILE, {})
    filters = load_filters()

    # Too many boards for one run to cover without throttling, and GitHub
    # skips scheduled runs. So no fixed halves: every run works through the
    # companies in order of how long ago each was last checked successfully
    # (never-checked and previously-failed first) until the time budget runs
    # out. Skipped runs and 429 walls just make the next run pick up there.
    state = load_json(STATE_FILE, {})
    last_checked = state.get("last_checked", {})
    all_count = len(companies)
    companies = sorted(companies, key=lambda c: last_checked.get(c["name"], 0))
    companies = spread_by_provider(companies)
    print(f"{all_count} companies, stalest first, budget "
          f"{RUN_BUDGET_SECONDS // 60} min\n")
    started = time.monotonic()
    checked = []

    active = []
    if filters["roles_enabled"]:
        active.append(f"roles ({len(filters['include'])} keywords)")
    if filters["location_enabled"]:
        active.append(f"location ({', '.join(sorted(filters['countries']))})")
    print(f"Filters: {' + '.join(active) if active else 'none'}\n")

    pending = []
    rebaselined = []
    failed = []

    queue = collections.deque(companies)
    while queue:
        if time.monotonic() - started > RUN_BUDGET_SECONDS:
            print("Time budget used up — remaining companies go first "
                  "next run.")
            break
        company = queue.popleft()
        name = company["name"]
        if cooldown_left(company["url"]) > 0:
            # Provider is cooling off. Do someone else first if there is
            # anyone. If only throttled boards remain, stop here rather
            # than sit idle — waiting did not get Workday to answer, and
            # these go first next run.
            if any(cooldown_left(c["url"]) <= 0 for c in queue):
                queue.append(company)
                continue
            throttled = [company["name"]] + [c["name"] for c in queue]
            print(f"Only throttled boards left ({len(throttled)}) — "
                  f"stopping; they go first next run.")
            failed.extend(throttled)
            break
        print(f"Checking {name}...")
        current_jobs = fetch_company_jobs(company, filters)

        if current_jobs is None:
            failed.append(name)
            continue

        checked.append(name)
        fetched = len(current_jobs)
        current_jobs, dropped = apply_filters(current_jobs, filters)
        if dropped["role"] or dropped["location"]:
            print(f"  Filtered {fetched} → {len(current_jobs)} "
                  f"(dropped {dropped['role']} on role, "
                  f"{dropped['location']} on location)")

        prev_ids = set(seen.get(name, {}).keys())
        current_ids = set(current_jobs.keys())
        new_ids = current_ids - prev_ids

        if name not in seen:
            print(f"  First run — recording {len(current_ids)} postings as baseline.")
            seen[name] = current_jobs
            continue

        if len(new_ids) > RE_BASELINE_THRESHOLD:
            print(f"  [RE-BASELINE] {len(new_ids)} new at once — recording "
                  f"silently, not alerting.")
            rebaselined.append((name, len(new_ids)))
            seen[name] = current_jobs
            continue

        for job_id in sorted(new_ids):
            job = current_jobs[job_id]
            pending.append((name, job_id, job))
            print(f"  NEW: {job['title']}")

        seen[name] = current_jobs

    # One employer with 200 new postings must not eat the whole alert
    # budget, so deal them out a company at a time, not in file order.
    pending = interleave_by_company(pending)

    to_send = pending[:MAX_ALERTS_PER_RUN]
    deferred = pending[MAX_ALERTS_PER_RUN:]

    # Un-see anything not sent this run. Without this the save below marks
    # it already-alerted while Telegram never shows it, so a flood
    # permanently swallows real postings.
    for name, job_id, _job in deferred:
        seen.get(name, {}).pop(job_id, None)

    # Sponsorship gate (+ optional ranking) runs only on the bounded
    # to_send list, not on every scraped posting. A sponsorship FAIL is
    # un-seen the same way a deferred posting is, so it's never silently
    # marked as "already alerted" -- it just won't come back as "new"
    # next run either, since current_jobs already recorded it as seen
    # above. That's intentional: a hard sponsorship fail doesn't need
    # re-alerting once it's been screened out.
    to_send, sponsorship_dropped = screen_pending(to_send)

    save_json(SEEN_FILE, seen)
    now = time.time()
    for name in checked:
        last_checked[name] = now
    live = {c["name"] for c in load_json(COMPANIES_FILE, [])}
    save_json(STATE_FILE, {"last_checked": {
        n: t for n, t in last_checked.items() if n in live}})

    for name, _job_id, job in to_send:
        where = f"\n📍 {job['location']}" if job.get("location") else ""
        extra = ""
        if job.get("sponsorship_verdict") == "FLAG":
            extra += "\n🟡 sponsorship/visa status not mentioned — check before applying"
        if job.get("rank"):
            r = job["rank"]
            if r.get("overall_score") is not None:
                extra += f"\n📊 Fit: {r['overall_score']}/100 ({r['verdict']})"
        send_telegram(f"🆕 <b>{name}</b>\n{job['title']}{where}{extra}\n{job['url']}")

    if sponsorship_dropped:
        lines = "\n".join(
            f"• {n}: {j['title']} — {j.get('sponsorship_note', '')[:80]}"
            for n, _id, j in sponsorship_dropped[:20]
        )
        print(f"\n{len(sponsorship_dropped)} posting(s) dropped on sponsorship gate "
              f"(not alerted):\n{lines}")

    if deferred:
        by_company = {}
        for name, _job_id, _job in deferred:
            by_company[name] = by_company.get(name, 0) + 1
        breakdown = "\n".join(f"• {n}: {c}" for n, c in sorted(by_company.items()))
        send_telegram(
            f"📋 <b>{len(deferred)} more new postings queued.</b> They will come "
            f"through on the next runs, {MAX_ALERTS_PER_RUN} at a time. Nothing "
            f"is lost.\n\n{breakdown}"
        )

    if rebaselined:
        lines = "\n".join(f"• {n}: {c}" for n, c in sorted(rebaselined))
        total = sum(c for _, c in rebaselined)
        send_telegram(
            f"🔄 <b>{len(rebaselined)} company board(s) started working</b> and were "
            f"recorded without alerting ({total} postings). A first look at those "
            f"boards, not new jobs.\n\n{lines}"
        )

    # A handful of failures is normal. A large share means something
    # systemic, usually rate limiting, and the run should say so loudly
    # rather than looking quiet.
    attempted = len(checked) + len(failed)
    if failed and len(failed) >= max(5, attempted // 10):
        send_telegram(
            f"⚠️ <b>{len(failed)} of {attempted} companies failed to "
            f"fetch this run.</b> They will be retried first next run, so "
            f"nothing is lost, just delayed.\n\n"
            + "\n".join(f"• {n}" for n in failed[:40])
            + (f"\n…and {len(failed) - 40} more" if len(failed) > 40 else "")
        )

    print(f"\nDone. {len(pending)} new posting(s) found, "
          f"{len(to_send)} sent, {len(deferred)} queued, "
          f"{len(sponsorship_dropped)} dropped on sponsorship, "
          f"{len(rebaselined)} board(s) re-baselined, "
          f"{len(failed)} company(s) failed.")


if __name__ == "__main__":
    main()
