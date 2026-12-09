"""
Sponsorship / work-authorization pre-filter for scraped job postings.

Encodes the same logic you already do by hand on every posting, adapted
from the Eligibility Gate rubric in ai-job-search's
04-job-evaluation.md (MIT licensed) but rewritten as a plain classifier
function with no LLM call -- it's a keyword/phrase match, so it's instant
and free, and it runs as a hard pre-filter before a posting ever reaches
your (future) LLM ranking judge.

Verdicts:
    FAIL  - posting explicitly will not sponsor / requires citizenship or
            PR, or a security-clearance requirement. Drop it, never alert.
    FLAG  - silent on sponsorship. Not a reject -- most postings don't
            mention it at all -- but worth a lighter-weight visual marker
            in your Telegram alert so you remember to check the employer's
            own careers/international-applicant page before applying.
    PASS  - posting explicitly welcomes visa holders / says it sponsors.

This is a keyword classifier, not a judge -- it will have false negatives
on phrasing it doesn't recognize (e.g. unusual legal phrasing a specific
company's legal team invented). Treat FAIL as reliable (companies are
blunt about this) and treat PASS/FLAG as "no red flag found," not as a
guarantee.

Usage:
    from sponsorship_filter import classify_sponsorship

    verdict, matched_text = classify_sponsorship(posting_text)
    if verdict == "FAIL":
        continue  # skip, don't alert
"""

import re

# Longest/most specific patterns first within each tier so the matched
# excerpt quoted back to you is the most informative one available.
_FAIL_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"(?:not|unable to)\s+(?:currently\s+)?(?:provide|offer)\s+(?:visa\s+)?sponsorship",
        r"(?:unable|not able)\s+to\s+sponsor",
        r"will\s+not\s+sponsor",
        r"no\s+sponsorship\s+(?:is\s+)?(?:available|provided|offered)",
        r"must\s+be\s+(?:a\s+)?(?:u\.?s\.?\s+)?citizen",
        r"must\s+be\s+authorized\s+to\s+work\s+(?:in\s+the\s+u\.?s\.?\s+)?without\s+(?:the\s+need\s+for\s+)?sponsorship",
        r"permanent\s+resident(?:cy)?\s+(?:is\s+)?required",
        r"(?:requires?|require)\s+(?:a\s+)?security\s+clearance",
        r"(?:active|current)\s+security\s+clearance",
        r"export\s+control(?:led)?\s+.{0,40}\bcitizen",
        r"itar\b",
    )
]

_PASS_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"(?:we|company)\s+(?:do\s+)?(?:provide|offer|sponsor)s?\s+(?:visa\s+)?sponsorship",
        r"visa\s+sponsorship\s+(?:is\s+)?available",
        r"(?:h-?1b|opt|cpt)\s+(?:sponsorship\s+)?(?:available|welcome|considered)",
        r"international\s+applicants?\s+(?:are\s+)?welcome",
        r"visa\s+holders?\s+(?:are\s+)?(?:welcome|considered)",
        r"will\s+sponsor",
        r"open\s+to\s+sponsor(?:ing)?",
        r"(?:sponsor(?:ing|s)?)\s+(?:h-?1b|opt|cpt)\s+visas?",
        r"(?:h-?1b|opt|cpt)\s+visas?\s+(?:are\s+)?(?:welcome|considered|available)",
    )
]

_SPONSORSHIP_MENTIONED = re.compile(r"\bsponsor(?:ship)?\b|\bvisa\b|\bwork\s+authori[sz]ation\b|\bopt\b|\bcpt\b|\bh-?1b\b", re.IGNORECASE)


def _excerpt(text: str, match: re.Match, pad: int = 60) -> str:
    start = max(0, match.start() - pad)
    end = min(len(text), match.end() + pad)
    prefix = "…" if start else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def classify_sponsorship(posting_text: str) -> tuple[str, str | None]:
    """Classify a posting's sponsorship/eligibility language.

    Returns (verdict, matched_excerpt). matched_excerpt is None for a PASS
    verdict with no explicit positive statement found (i.e. genuinely
    silent -- treated the same as FLAG by callers that just want a
    boolean "should I alert on this" decision, but kept distinct here so
    you can see which postings actively said yes vs. said nothing).
    """
    for pattern in _FAIL_PATTERNS:
        m = pattern.search(posting_text)
        if m:
            return "FAIL", _excerpt(posting_text, m)
    for pattern in _PASS_PATTERNS:
        m = pattern.search(posting_text)
        if m:
            return "PASS", _excerpt(posting_text, m)
    if _SPONSORSHIP_MENTIONED.search(posting_text):
        # Sponsorship/visa is mentioned but didn't match a clear pattern --
        # e.g. a question in an application form reproduced in the posting,
        # or phrasing the patterns above don't cover yet. Flag for a human
        # look rather than silently passing it as clean.
        m = _SPONSORSHIP_MENTIONED.search(posting_text)
        return "FLAG", _excerpt(posting_text, m)
    return "FLAG", None  # silent on the topic entirely


if __name__ == "__main__":
    import sys
    text = sys.stdin.read()
    verdict, excerpt = classify_sponsorship(text)
    print(f"verdict={verdict}")
    if excerpt:
        print(f"matched: {excerpt}")
