"""Loud web-search health check.

Runs a few fixed, unambiguous queries through the card-chat search stack
(browser-impersonated DuckDuckGo primary, SearXNG fallback) and asserts the
results come from expected domains. A search backend that looks fine while
quietly returning nothing or the wrong thing is the dangerous failure mode, so
this fails *loudly*:

  * zero-ghost        -> a query returns no results at all
  * junk-ghost        -> results come back but none from an expected domain
  * wrong-country     -> (a junk-ghost where a different region's pages appear)

Run directly:

    PYTHONPATH=personal python3 personal/search_health.py

Exit code 0 = all good; non-zero = degraded (safe to run from cron and alert on).
The queries use stable, well-known topics so the expected domains are durable.
"""

import sys
from urllib.parse import urlparse

import web_search

# (query, accepted domains, human label). "chiba flood 2026" is the real event the
# whole search saga was about; the others are stable reference queries.
CHECKS = [
    ("chiba flood 2026",
     {"wikipedia.org", "asahi.com", "mainichi.jp", "weathernews.jp",
      "tokiomarinehd.com", "nhk.or.jp", "jma.go.jp"},
     "Chiba 2026 flood (real event)"),
    ("野田市 天気予報",
     {"weathernews.jp", "tenki.jp", "yahoo.co.jp", "jma.go.jp", "nhk.or.jp", "msn.com"},
     "Japanese-language weather"),
    ("python asyncio timeout",
     {"docs.python.org", "github.com", "realpython.com", "superfastpython.com", "stackoverflow.com"},
     "technical documentation"),
]


def _domains(hits):
    seen = set()
    for hit in hits:
        try:
            host = urlparse(hit.get("url", "")).netloc.lower()
        except (ValueError, TypeError):
            continue
        if host.startswith("www."):
            host = host[4:]
        if host:
            seen.add(host)
    return seen


def _expected_present(domains, expected):
    for host in domains:
        for want in expected:
            if host == want or host.endswith("." + want):
                return True
    return False


def check(count=6, verbose=True):
    """Return a list of (label, query, reason, domains) failures; empty means healthy.

    ``verbose=False`` suppresses the human-readable per-check lines (used when
    this runs inside a model tool call, where only the returned list matters).
    """
    failures = []
    for query, expected, label in CHECKS:
        try:
            hits = web_search.search(query, count=count)
        except Exception as error:  # noqa: BLE001 — a crash here is itself a loud failure
            failures.append((label, query, f"search raised {type(error).__name__}: {error}", set()))
            if verbose:
                print(f"  [FAIL] {label}: {query!r} -> raised {type(error).__name__}: {error}")
            continue
        domains = _domains(hits)
        if not hits:
            reason = "ZERO-GHOST: no results at all"
            failures.append((label, query, reason, domains))
            if verbose:
                print(f"  [FAIL] {label}: {query!r} -> ZERO results (zero-ghost)")
        elif not _expected_present(domains, expected):
            reason = "JUNK-GHOST: results returned but none from an expected domain"
            failures.append((label, query, reason, domains))
            if verbose:
                print(f"  [FAIL] {label}: {query!r} -> {len(hits)} results, none expected "
                      f"(junk / wrong-country). got={sorted(domains)}")
        else:
            hit = sorted(d for d in domains if any(d == e or d.endswith("." + e) for e in expected))
            if verbose:
                print(f"  [ ok ] {label}: {query!r} -> {len(hits)} results; matched {hit[:3]}")
    return failures


def main():
    print("Web-search health check (browser-impersonated DuckDuckGo primary, SearXNG fallback):")
    failures = check()
    if failures:
        print(f"\n*** FAIL: {len(failures)}/{len(CHECKS)} search check(s) degraded — the backend "
              f"is quietly broken. ***")
        return 1
    print(f"\nPASS: all {len(CHECKS)} search checks returned expected domains.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
