"""Contact extraction from business websites, and the job webhooks.

Only the network edge is faked (DNS and the HTTP transport); the URL guard,
parser, job runner and record store run for real.
"""

import asyncio
import hashlib
import hmac
import json
from typing import ClassVar
from unittest.mock import patch

import httpx
import pytest

from app.core import url_guard
from app.core.auth import get_api_key
from app.services import google_maps_monitors as monitors
from app.services import google_maps_scraper as scraper
from app.services.google_maps import website_contacts as wc
from app.services.google_maps_service import google_maps_service
from app.services.record_store import RecordStore

PUBLIC_IP = "93.184.215.14"
OWNER = "owner-a"
OTHER = "owner-b"
REAL_POST = monitors._post_with_redirect_guard
REAL_CLIENT = httpx.AsyncClient


@pytest.fixture
def web(monkeypatch):
    """A fake internet: {url: html | httpx.Response | Exception}. Records requests."""
    pages: dict = {}
    dns: dict = {}
    refusing: set[str] = set()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host in refusing:
            raise httpx.ConnectError("refused")
        url = f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"
        page = pages.get(url)
        if isinstance(page, Exception):
            raise page
        if page is None:
            return httpx.Response(404)
        return page if isinstance(page, httpx.Response) else httpx.Response(200, html=page)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(**{**kw, "transport": httpx.MockTransport(handler)})
    )
    monkeypatch.setattr(url_guard, "_resolve", lambda host, port: (dns.get(host, PUBLIC_IP),))
    pages_api = type("Web", (), {"pages": pages, "dns": dns, "refusing": refusing, "seen": seen})
    return pages_api


class TestExtractContacts:
    def emails(self, html, url="https://shop.com/"):
        return wc.extract_contacts(html, url)["emails"]

    def test_mailto_and_visible_text(self):
        html = '<a href="mailto:Info@Shop.com?subject=Hi">Write</a><p>or sales@shop.com.</p>'
        assert self.emails(html) == ["info@shop.com", "sales@shop.com"]

    def test_adjacent_elements_do_not_fuse(self):
        assert self.emails("<b>Email</b><span>info@shop.com</span><b>Call</b>") == ["info@shop.com"]

    def test_scripts_placeholders_and_filenames_are_ignored(self):
        html = """<script>var a="dev@agency.com"</script><style>/* css@agency.com */</style>
                  <p>name@example.com logo@2x.png abc123@o1.ingest.sentry.io</p>"""
        assert self.emails(html) == []

    def test_own_domain_comes_first(self):
        assert self.emails("<p>owner@gmail.com info@shop.com</p>", "https://www.shop.com/") == [
            "info@shop.com",
            "owner@gmail.com",
        ]

    def test_cloudflare_protected_address_is_left_alone(self):
        html = '<a href="/cdn-cgi/l/email-protection#a1b2" data-cfemail="a1b2">[email protected]</a>'
        assert self.emails(html) == []

    def test_social_profiles_but_not_share_buttons(self):
        html = """<a href="https://www.facebook.com/sharer/sharer.php?u=x">s</a>
                  <a href="https://www.facebook.com/theshop">f</a><a href="https://x.com/intent/tweet">t</a>
                  <a href="https://notfacebook.com/theshop">n</a>"""
        assert wc.extract_contacts(html, "https://shop.com/")["social"] == {
            "facebook": "https://www.facebook.com/theshop"
        }

    def test_contact_links_stay_on_the_same_site(self):
        html = """<a href="/about">About</a><a href="/contact-us">Contact</a>
                  <a href="https://other.com/contact">Other</a><a href="/menu">Menu</a><a href="http://[bad">x</a>"""
        assert wc.extract_contacts(html, "https://shop.com/")["contact_links"] == [
            "https://shop.com/contact-us",
            "https://shop.com/about",
        ]


@pytest.mark.asyncio
class TestFetchContacts:
    async def test_homepage_hit_needs_one_request(self, web):
        web.pages["https://shop.com/"] = '<p>info@shop.com</p><a href="/contact">Contact</a>'
        result = await wc.fetch_contacts("https://shop.com/")
        assert (result["emails"], result["email_status"]) == (["info@shop.com"], "found")
        assert result["email_source"] == "https://shop.com/"
        assert len(web.seen) == 1

    async def test_falls_through_to_contact_page(self, web):
        web.pages["https://shop.com/"] = '<a href="/contact">Contact</a>'
        web.pages["https://shop.com/contact"] = "<p>hi@shop.com</p>"
        result = await wc.fetch_contacts("https://shop.com/")
        assert (result["emails"], result["email_source"]) == (["hi@shop.com"], "https://shop.com/contact")

    async def test_page_count_is_bounded(self, web):
        web.pages["https://shop.com/"] = "".join(f'<a href="/contact{i}">c</a>' for i in range(20))
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "not_found"
        assert len(web.seen) == 1 + wc.MAX_CONTACT_PAGES

    @pytest.mark.parametrize("website", [None, "", "  "])
    async def test_no_website(self, web, website):
        assert (await wc.fetch_contacts(website))["email_status"] == "no_website"

    async def test_social_page_as_website_is_not_fetched(self, web):
        result = await wc.fetch_contacts("https://m.facebook.com/theshop")
        assert result["email_status"] == "social_profile_only"
        assert result["social"] == {"facebook": "https://m.facebook.com/theshop"}
        assert web.seen == []

    async def test_google_redirect_is_unwrapped(self, web):
        web.pages["https://shop.com/"] = "<p>info@shop.com</p>"
        result = await wc.fetch_contacts("https://www.google.com/url?q=https://shop.com/&opi=1")
        assert result["emails"] == ["info@shop.com"]

    @pytest.mark.parametrize(
        "page",
        [
            httpx.Response(403),
            httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"}),
            httpx.ConnectTimeout("slow"),
        ],
    )
    async def test_unreadable_is_not_reported_as_not_found(self, web, page):
        web.pages["https://shop.com/"] = page
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "website_unreadable"

    async def test_redirect_is_followed(self, web):
        web.pages["http://shop.com/"] = httpx.Response(301, headers={"location": "https://www.shop.com/"})
        web.pages["https://www.shop.com/"] = "<p>info@shop.com</p>"
        assert (await wc.fetch_contacts("http://shop.com/"))["emails"] == ["info@shop.com"]

    async def test_redirect_loop_terminates(self, web):
        web.pages["https://shop.com/"] = httpx.Response(302, headers={"location": "https://shop.com/"})
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "website_unreadable"

    async def test_connection_is_pinned_to_the_validated_address(self, web):
        web.pages["https://shop.com/"] = "<p>info@shop.com</p>"
        await wc.fetch_contacts("https://shop.com/")
        assert web.seen[0].url.host == PUBLIC_IP
        assert web.seen[0].headers["host"] == "shop.com"
        assert web.seen[0].extensions["sni_hostname"] == "shop.com"

    async def test_next_address_is_tried_when_one_refuses(self, web, monkeypatch):
        monkeypatch.setattr(url_guard, "_resolve", lambda host, port: ("93.0.0.1", "93.0.0.2"))
        web.refusing.add("93.0.0.1")
        web.pages["https://shop.com/"] = "<p>info@shop.com</p>"
        assert (await wc.fetch_contacts("https://shop.com/"))["emails"] == ["info@shop.com"]
        assert [r.url.host for r in web.seen] == ["93.0.0.1", "93.0.0.2"]

    async def test_all_addresses_refusing_is_unreadable(self, web, monkeypatch):
        monkeypatch.setattr(url_guard, "_resolve", lambda host, port: ("93.0.0.1", "93.0.0.2"))
        web.refusing.update({"93.0.0.1", "93.0.0.2"})
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "website_unreadable"

    async def test_ipv4_is_preferred_over_ipv6(self, web, monkeypatch):
        """Sorted as strings, "2606:..." precedes "93....", and most containers cannot reach it."""
        monkeypatch.setattr(url_guard, "_resolve", lambda host, port: ("2606:2800:21f::1", PUBLIC_IP))
        web.pages["https://shop.com/"] = "<p>info@shop.com</p>"
        await wc.fetch_contacts("https://shop.com/")
        assert web.seen[0].url.host == PUBLIC_IP

    @pytest.mark.parametrize("target", ["http://127.0.0.1/", "file:///etc/passwd", "https://shop.com:6379/"])
    async def test_ssrf_targets_never_reach_the_network(self, web, target):
        assert (await wc.fetch_contacts(target))["email_status"] == "website_unreadable"
        assert web.seen == []

    async def test_name_resolving_to_a_private_address_is_refused(self, web):
        web.dns["shop.com"] = "169.254.169.254"
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "website_unreadable"
        assert web.seen == []

    async def test_redirect_to_a_private_address_is_refused(self, web):
        web.pages["https://shop.com/"] = httpx.Response(302, headers={"location": "http://inside.example/"})
        web.dns["inside.example"] = "10.0.0.5"
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "website_unreadable"
        assert len(web.seen) == 1

    async def test_oversized_page_is_truncated(self, web, monkeypatch):
        monkeypatch.setattr(wc, "MAX_PAGE_BYTES", 100)
        web.pages["https://shop.com/"] = "<p>" + "x" * 500 + " late@shop.com</p>"
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "not_found"

    async def test_slow_site_hits_the_deadline(self, web, monkeypatch):
        monkeypatch.setattr(wc, "SITE_DEADLINE_SECONDS", 0.01)

        async def hang(*_):
            await asyncio.sleep(5)

        monkeypatch.setattr(wc, "_try_page", hang)
        assert (await wc.fetch_contacts("https://shop.com/"))["email_status"] == "website_unreadable"

    async def test_one_failure_does_not_spoil_the_batch(self, web, monkeypatch):
        real = wc.fetch_contacts

        async def flaky(website):
            if website == "https://bad.com/":
                raise RuntimeError("parser exploded")
            return await real(website)

        monkeypatch.setattr(wc, "fetch_contacts", flaky)
        web.pages["https://shop.com/"] = "<p>info@shop.com</p>"
        places = [{"website": "https://bad.com/"}, {"website": "https://shop.com/"}, {"website": None}]
        await wc.enrich_places(places)
        assert [p["email_status"] for p in places] == ["website_unreadable", "found", "no_website"]
        # CSV export takes its columns from the first row.
        assert places[0].keys() == places[1].keys() == places[2].keys()


class FakeScraper:
    results: ClassVar[list] = []
    error: Exception | None = None
    _unverified_empty = False

    def __init__(self, **_):
        pass

    async def search(self, **_):
        if self.error:
            raise self.error
        return [dict(p) for p in self.results]

    async def close(self):
        pass


@pytest.fixture
def jobs(web, monkeypatch):
    """Real job runner and stores, no browser. Returns (run, received deliveries)."""
    received: list[tuple[dict, bytes]] = []

    async def post(url, body, headers):
        received.append((headers, body))
        return 200

    monkeypatch.setattr(monitors, "_post_with_redirect_guard", post)
    fake = type("S", (FakeScraper,), {})
    monkeypatch.setattr(scraper, "GoogleMapsScraper", fake)

    async def run(**params):
        store = await scraper.get_job_store()
        job = scraper.ScrapeJob(id="j1", name="n", query="auto repair", owner=OWNER, **params)
        await store.create(job)
        await scraper.run_scrape_job(job)
        return await store.get(OWNER, "j1")

    stores = [monitors._webhook_store(), scraper._job_store._store]
    for s in stores:
        s._memory.clear()
    with patch.object(RecordStore, "_get_redis", return_value=None):
        yield type("Jobs", (), {"run": staticmethod(run), "received": received, "scraper": fake, "web": web})
    for s in stores:
        s._memory.clear()


@pytest.mark.asyncio
class TestJobs:
    async def test_flag_adds_emails_all_the_way_to_the_api_shape(self, jobs):
        jobs.scraper.results = [{"title": "Shop", "website": "https://shop.com/"}]
        jobs.web.pages["https://shop.com/"] = '<p>info@shop.com</p><a href="https://instagram.com/shop">i</a>'
        job = await jobs.run(email_extraction=True)
        place = google_maps_service.process_place_data(job.results)[0]
        assert place["emails"] == ["info@shop.com"]
        assert place["email_status"] == "found"
        assert place["email_source"] == "https://shop.com/"
        assert place["social_media"] == {"instagram": "https://instagram.com/shop"}

    async def test_without_the_flag_no_website_is_visited(self, jobs):
        jobs.scraper.results = [{"title": "Shop", "website": "https://shop.com/"}]
        job = await jobs.run()
        assert jobs.web.seen == []
        assert "emails" not in job.results[0]

    async def test_completed_event_is_signed_and_a_summary(self, jobs):
        jobs.scraper.results = [{"title": "Shop"}]
        hook = await monitors.register_webhook(owner=OWNER, url="https://n8n.example/h", events=["job.completed"])
        await jobs.run()
        ((headers, body),) = jobs.received
        expected = "sha256=" + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
        assert headers[monitors.SIGNATURE_HEADER] == expected
        event = json.loads(body)
        assert event["event"] == "job.completed"
        assert (event["data"]["job_id"], event["data"]["total"]) == ("j1", 1)
        assert event["data"]["results_path"] == "/api/v1/google-maps/jobs/j1/results"
        assert "results" not in event["data"]

    async def test_failed_event(self, jobs):
        jobs.scraper.error = RuntimeError("boom")
        await monitors.register_webhook(owner=OWNER, url="https://n8n.example/h", events=["job.failed"])
        await jobs.run()
        event = json.loads(jobs.received[0][1])
        assert event["event"] == "job.failed"
        assert "boom" in event["data"]["error"]
        assert event["data"]["results_path"] is None

    async def test_only_the_owner_and_the_subscribed_event(self, jobs):
        await monitors.register_webhook(owner=OTHER, url="https://o.example/h", events=["job.completed"])
        await monitors.register_webhook(owner=OWNER, url="https://n8n.example/h", events=["job.failed"])
        await jobs.run()
        assert jobs.received == []

    async def test_delivery_failure_leaves_the_job_completed(self, jobs, monkeypatch):
        async def explode(**_):
            raise RuntimeError("store down")

        monkeypatch.setattr(scraper, "fire_event", explode)
        assert (await jobs.run()).status == scraper.JobStatus.COMPLETED


def test_register_endpoint_returns_the_secret_once(fastapi_app, test_client, monkeypatch):
    monkeypatch.setitem(fastapi_app.dependency_overrides, get_api_key, lambda: "key-a")
    monkeypatch.setattr(url_guard, "_resolve", lambda host, port: (PUBLIC_IP,))
    body = {"url": "https://n8n.example/h", "events": ["job.completed"]}
    created = test_client.post("/api/v1/google-maps/webhooks", json=body).json()
    assert len(created["secret"]) >= 32
    listed = test_client.get("/api/v1/google-maps/webhooks").json()
    assert created["secret"] not in json.dumps(listed)


@pytest.mark.asyncio
async def test_job_webhook_over_a_real_connection(jobs, monkeypatch):
    """What a receiver such as n8n sees: real HTTP, one failure, then a signed retry."""
    requests: list[tuple[dict, bytes]] = []

    async def receiver(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in head.split("\r\n")[1:] if line)}
        body = await reader.readexactly(int(headers["content-length"]))
        requests.append((headers, body))
        status = b"503 Busy" if len(requests) == 1 else b"200 OK"
        writer.write(b"HTTP/1.1 " + status + b"\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(receiver, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    # The guard rightly refuses loopback, so only the target check is replaced.
    target = url_guard.ValidatedUrl(f"http://n8n.example:{port}/hook", "n8n.example", port, ("127.0.0.1",))
    hook = await monitors.register_webhook(owner=OWNER, url="https://n8n.example/hook", events=["job.completed"])
    monkeypatch.setattr(monitors, "validate_webhook_target", lambda url, **_: target)
    monkeypatch.setattr(monitors, "_post_with_redirect_guard", REAL_POST)
    monkeypatch.setattr(httpx, "AsyncClient", REAL_CLIENT)
    monkeypatch.setattr(monitors, "INITIAL_BACKOFF_SECONDS", 0.01)
    async with server:
        await jobs.run()

    assert len(requests) == 2
    headers, body = requests[1]
    expected = "sha256=" + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
    assert headers["x-headwater-signature"] == expected
    assert headers["host"] == "n8n.example"
    assert json.loads(body)["data"]["job_id"] == "j1"
    listed = await monitors.list_webhooks(owner=OWNER)
    assert listed["webhooks"][0]["success_count"] == 1
