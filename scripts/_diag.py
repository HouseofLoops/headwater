import asyncio, logging, sys
logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
from app.services.google_maps.scraper import GoogleMapsScraper as S

orig = S._create_page
async def create(self, language="en"):
    page, ctx = await orig(self, language)
    back = page.go_back
    async def go_back(*a, **k):
        r = await back(*a, **k)
        for t in (0, 1, 3, 6):
            await asyncio.sleep(t and (t - {1: 0, 3: 1, 6: 3}[t]))
            print(f"DIAG back+{t}s feed={await page.locator('div[role=feed]').count()} cards={await page.locator('div[role=feed] > div > div[jsaction]').count()} links={await page.locator('a[href*=\"/maps/place/\"]').count()} url={page.url[:110]}", flush=True)
            if await page.locator("div[role=feed] > div > div[jsaction]").count():
                break
        return r
    page.go_back = go_back
    return page, ctx
S._create_page = create

async def main():
    for n in range(5):
        s = S(headless=True)
        try:
            r = await s.search("auto repair Gladstone Oregon", max_results=5)
            print("DIAG RESULT", n, len(r), "attempted", s._attempted, "candidates", s._candidates, flush=True)
        except Exception as e:
            print("DIAG RESULT", n, type(e).__name__, str(e)[:200], flush=True)
        finally:
            await s.close()
asyncio.run(main())
