"""Search the real Google Maps through a running Headwater and check the emails.

Used by .github/workflows/maps-live-check.yml; also runs locally:

    API_KEY=<key> python scripts/maps_live_check.py

Prints outcomes only, never the addresses: workflow logs can be public.
"""

import json
import os
import sys
import urllib.error
import urllib.request

BASE_URL = os.environ.get("HEADWATER_URL", "http://localhost:8000")
API_KEY = os.environ["API_KEY"]
KNOWN_STATUSES = {"found", "not_found", "no_website", "website_unreadable", "social_profile_only"}
# A business known to publish an address on its own domain.
KNOWN_QUERY = "The Gold Wrench Gladstone Oregon"
KNOWN_DOMAIN = "thegoldwrench.com"


def search(query: str, max_results: int) -> list[dict]:
    request = urllib.request.Request(
        f"{BASE_URL}/api/v1/google-maps/search?timeout=300",
        data=json.dumps({"query": query, "max_results": max_results, "email_extraction": True}).encode(),
        headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=330) as response:
            return json.load(response)["places"]
    except urllib.error.HTTPError as exc:
        sys.exit(f"MAPS SEARCH FAILED (HTTP {exc.code}). Google may be blocking this server; see the server log.")


def main() -> None:
    lines = ["| Business | Email result | Addresses |", "|---|---|---|"]
    places = search("auto repair Gladstone Oregon", 5)
    known = search(KNOWN_QUERY, 1)
    for place in places + known:
        lines.append(f"| {place['name']} | {place['email_status']} | {len(place['emails'] or [])} |")

    problems = []
    # Asking for 5 and quietly getting 1 is how a real bug once looked.
    if len(places) < 4:
        problems.append(
            f"Maps returned {len(places)} of 5 businesses; results are going missing or Google is blocking."
        )
    if len({p["place_id"] or p["name"] for p in places}) < len(places):
        problems.append("the same business was returned twice.")
    if any(p["email_status"] not in KNOWN_STATUSES for p in places + known):
        problems.append("a place has no email_status, so extraction did not run.")
    if not any(e.endswith(f"@{KNOWN_DOMAIN}") for p in known for e in p["emails"] or []):
        problems.append(f"no @{KNOWN_DOMAIN} address was found for the known business.")

    report = "\n".join([*lines, "", *(f"FAILED: {p}" for p in problems or [])] + ([] if problems else ["PASSED"]))
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
