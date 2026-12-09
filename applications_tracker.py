"""
Structured application tracker: applications.json next to your existing
companies.json and seen_jobs.json.

Dedup key logic adapted from ai-job-search's tools/job_key.py (MIT
licensed) -- deterministic slug of company+title with a hash suffix so
two long/similar titles never collide and the same posting never gets a
second entry because a title got truncated differently on a later run.
Simplified from the original (no non-Latin-script fallback, no migration
tooling) since your target companies are all plain-ASCII named for now;
revisit if that stops being true.

Usage:
    from applications_tracker import record_application, stale_applications

    record_application("applications.json", company="Boston Children's Hospital",
                        title="Business Analyst II", url="https://...",
                        applied_date="2026-12-08")

    for app in stale_applications("applications.json", days=14):
        print(f"No response in {app['days_since_applied']} days: "
              f"{app['company']} - {app['title']}")
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

COMPANY_MAX = 40
TITLE_MAX = 60
HASH_LEN = 6
_NON_SLUG = re.compile(r"[^a-z0-9]+")


def _slugify(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii")
    return _NON_SLUG.sub("-", ascii_only.lower()).strip("-")


def _cap(slug: str, limit: int) -> str:
    if len(slug) <= limit:
        return slug
    digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:HASH_LEN]
    return f"{slug[:limit].rstrip('-')}-{digest}"


def make_key(company: str, title: str) -> str:
    """Deterministic dedup key: <company-slug>_<title-slug>, length-capped
    with a hash suffix so truncation never collides two different postings."""
    company_slug = _cap(_slugify(company), COMPANY_MAX) or f"company-{hashlib.sha1(company.encode()).hexdigest()[:HASH_LEN]}"
    title_slug = _cap(_slugify(title), TITLE_MAX) or f"role-{hashlib.sha1(title.encode()).hexdigest()[:HASH_LEN]}"
    return f"{company_slug}_{title_slug}"


def _load(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _save(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def record_application(
    path: str | Path,
    *,
    company: str,
    title: str,
    url: str = "",
    applied_date: str | None = None,
    status: str = "applied",
    notes: str = "",
) -> str:
    """Add or update an application record. Returns the dedup key used.

    applied_date defaults to today (ISO format). Calling this again for the
    same company+title updates status/notes on the existing record rather
    than duplicating it -- use this for outcome updates too
    (status="interview", "rejected", "offer", etc.), same idea as
    ai-job-search's /outcome command but as a plain function call.
    """
    path = Path(path)
    data = _load(path)
    key = make_key(company, title)
    existing = data.get(key, {})
    data[key] = {
        **existing,
        "company": company,
        "title": title,
        "url": url or existing.get("url", ""),
        "applied_date": applied_date or existing.get("applied_date") or date.today().isoformat(),
        "status": status,
        "last_updated": date.today().isoformat(),
        "notes": notes or existing.get("notes", ""),
    }
    _save(path, data)
    return key


def stale_applications(path: str | Path, days: int = 14) -> list[dict]:
    """Applications still marked 'applied' (no recorded outcome) for >= days."""
    data = _load(Path(path))
    today = date.today()
    stale = []
    for key, entry in data.items():
        if entry.get("status") != "applied":
            continue
        try:
            applied = datetime.fromisoformat(entry["applied_date"]).date()
        except (KeyError, ValueError):
            continue
        age = (today - applied).days
        if age >= days:
            stale.append({**entry, "key": key, "days_since_applied": age})
    return sorted(stale, key=lambda e: -e["days_since_applied"])


if __name__ == "__main__":
    # Smoke test
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "applications.json"
        record_application(p, company="Boston Children's Hospital", title="Business Analyst II",
                            url="https://example.com/job/123", applied_date="2026-11-20")
        record_application(p, company="MUFG", title="EPMO Analyst",
                            url="https://example.com/job/456")
        print(json.dumps(_load(p), indent=2))
        print("\nStale (>=14 days):")
        print(json.dumps(stale_applications(p, days=14), indent=2))
