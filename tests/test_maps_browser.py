"""The Maps scraper in a real Chromium, against a stand-in for Google Maps.

The other scraper tests use fake page objects, which cannot misbehave the way a
browser does. Here navigation and history are real; only the network is
replaced, so nothing reaches Google.

Skipped when Chromium is not installed, except in CI's browser job, which sets
REQUIRE_BROWSER_TESTS so that a missing browser fails instead of passing as a
skip.
"""

import asyncio
import os
from pathlib import Path

import pytest

from app.services.google_maps.scraper import GoogleMapsScraper

SHOPS = ["Alpha Auto", "Bravo Auto", "Charlie Auto", "Delta Auto"]

PAGE = """<!doctype html><title>Google Maps</title>
<div role="feed">%s</div><div role="main" id="panel"></div>
<script>
document.querySelectorAll("a").forEach(a => a.addEventListener("click", e => {
  e.preventDefault();
  history[MODE](null, "", a.getAttribute("href"));
  document.getElementById("panel").innerHTML = `<h1 class="DUwDvf">${a.ariaLabel}</h1>
    <button data-item-id="address" aria-label="Address: 1 Main St">1 Main St</button>`;
}));
</script>"""


def _page(mode: str) -> str:
    cards = "".join(
        f'<div><div jsaction="x"><a aria-label="{n}" href="/maps/place/{n.replace(" ", "+")}/@45.38,-122.59,15z">{n}</a>'
        "</div></div>"
        for n in SHOPS
    )
    return (PAGE % cards).replace("history[MODE]", f"history.{mode}")


@pytest.fixture
def scraper(monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        installed = Path(p.chromium.executable_path).exists()
    if not installed:
        if os.environ.get("REQUIRE_BROWSER_TESTS"):
            pytest.fail("Chromium is required here but is not installed")
        pytest.skip("Chromium is not installed")

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s, *a: real_sleep(min(s, 0.02), *a))
    loads: list[str] = []

    def build(mode: str) -> GoogleMapsScraper:
        instance = GoogleMapsScraper()
        create = instance._create_page

        async def create_page(language="en"):
            page, context = await create(language)

            async def serve(route):
                loads.append(route.request.url)
                await route.fulfill(content_type="text/html", body=_page(mode))

            await context.route("**/*", serve)
            return page, context

        instance._create_page = create_page
        instance.loads = loads
        return instance

    return build


@pytest.mark.e2e
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pushState", "replaceState"])
async def test_every_result_is_read_however_google_records_the_click(scraper, mode):
    """``replaceState`` makes "back" leave Maps; that used to end the search after one place."""
    maps = scraper(mode)
    try:
        places = await maps.search("auto repair", max_results=4)
    finally:
        await maps.close()

    assert [p["title"] for p in places] == SHOPS
    searches = [u for u in maps.loads if "/maps/search/" in u]
    # The healthy path must not pay for reloads it does not need.
    assert len(searches) == (1 if mode == "pushState" else 4)
