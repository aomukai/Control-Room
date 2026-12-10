"""Loud web-search health check.

Runs a few fixed, unambiguous queries through the card-chat search stack
(browser-impersonated DuckDuckGo primary, SearXNG fallback) and asserts the
results come from expected domains -- and that an expected domain appears in the
TOP few results, not merely somewhere in the list. A backend that looks fine
while quietly returning nothing, the wrong thing, or the right thing buried
under junk is the dangerous failure mode, so this fails *loudly*:

  * zero-ghost    -> a query returns no results at all
  * junk-ghost    -> results come back but none from an expected domain
  * buried-ghost  -> an expected domain exists, but only below the top-N
  * wrong-country -> (a junk-ghost where a different region's pages appear)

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

# An expected domain must land within the top N results: top-position relevance is
# what a downstream reader actually consumes, so an expected hit buried under junk
# is a degraded result, not a healthy one. The accept-sets are 5-7 domains wide,
# so this keeps ordering slack while catching the failures that matter.
TOP_N = 3


def _host(url):
    try:
        host = urlparse(url or "").netloc.lower()
    except (ValueError, TypeError):
        return ""
    return host[4:] if host.startswith("www.") else host


def _is_expected(host, expected):
    return any(host == want or host.endswith("." + want) for want in expected)


def check(count=6, verbose=True, top_n=TOP_N):
    """Return ``{"healthy": bool, "checks": [...], "failures": [...]}``.

    Each check is ``{label, query, ok, matched, position, reason}`` where
    ``matched``/``position`` name the first expected domain and its 1-based rank.
    ``verbose=False`` suppresses the human-readable lines (used inside a model
    tool call, where only the returned structure matters).
    """
    checks = []
    for query, expected, label in CHECKS:
        try:
            hits = web_search.search(query, count=count)
        except Exception as error:  # noqa: BLE001 — a crash here is itself a loud failure
            entry = {"label": label, "query": query, "ok": False, "matched": None,
                     "position": None, "reason": f"search raised {type(error).__name__}: {error}"}
            checks.append(entry)
            if verbose:
                print(f"  [FAIL] {label}: {query!r} -> raised {type(error).__name__}: {error}")
            continue
        matched, position = None, None
        for index, hit in enumerate(hits, start=1):
            host = _host(hit.get("url", ""))
            if _is_expected(host, expected):
                matched, position = host, index
                break
        if not hits:
            ok, reason = False, "ZERO-GHOST: no results at all"
        elif matched is None or position is None:
            ok, reason = False, "JUNK-GHOST: results returned but none from an expected domain"
        elif position > top_n:
            ok, reason = False, f"BURIED-GHOST: expected domain only at #{position} (top {top_n} required)"
        else:
            ok, reason = True, None
        checks.append({"label": label, "query": query, "ok": ok, "matched": matched,
                       "position": position, "reason": reason})
        if verbose:
            if ok:
                print(f"  [ ok ] {label}: {query!r} -> {len(hits)} results; {matched} @ #{position}")
            else:
                print(f"  [FAIL] {label}: {query!r} -> {reason}")
    failures = [c for c in checks if not c["ok"]]
    return {"healthy": not failures, "checks": checks, "failures": failures}


def main():
    print("Web-search health check (browser-impersonated DuckDuckGo primary, SearXNG fallback):")
    report = check()
    if report["failures"]:
        print(f"\n*** FAIL: {len(report['failures'])}/{len(CHECKS)} search check(s) degraded — the "
              f"backend is quietly broken. ***")
        return 1
    print(f"\nPASS: all {len(CHECKS)} search checks returned an expected domain in the top {TOP_N}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
