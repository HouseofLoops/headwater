"""
Published contact details from a place's own website.

Backs ``email_extraction=true``. Google Maps does not list email addresses, so
the only honest source is the website the business links from its listing.

**What is read.** The linked page, then at most :data:`MAX_CONTACT_PAGES`
same-host pages whose link looks like a contact or about page, and only while
no address has been found. Addresses come from ``mailto:`` links and visible
text. Addresses a site deliberately hides from bots (for example Cloudflare
email protection) are left alone. Nothing is ever guessed from a domain.

**Safety.** The URL is attacker-influenced: anyone can put any address on a
Maps listing. Every hop goes through :func:`validate_outbound_url` and the
connection is pinned to the validated address, as for webhook targets.

**Honesty.** Each place gets an ``email_status``, so "this site publishes no
address" is never confused with "we could not read the site".
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import httpx
from selectolax.parser import HTMLParser

from app.core.log_safety import scrub
from app.core.text_utils import extract_emails
from app.core.url_guard import UrlNotAllowed, ValidatedUrl, validate_outbound_url

# Shared so there is one implementation of DNS-rebinding protection, not two.
from app.services.google_maps_monitors import _pinned_request

logger = logging.getLogger(__name__)

__all__ = ["enrich_places", "extract_contacts", "fetch_contacts"]

MAX_CONTACT_PAGES = 2
MAX_PAGE_BYTES = 1_500_000
MAX_REDIRECT_HOPS = 4
MAX_EMAILS_PER_PLACE = 5
#: Resolved addresses tried per request before giving up.
MAX_ADDRESSES = 4
REQUEST_TIMEOUT_SECONDS = 8.0
#: Hard ceiling per place, so one slow site cannot stall a job.
SITE_DEADLINE_SECONDS = 20.0
MAX_CONCURRENT_SITES = 5

USER_AGENT = "headwater-contacts/1 (+https://github.com/HouseofLoops/headwater)"

STATUS_FOUND = "found"
STATUS_NOT_FOUND = "not_found"
STATUS_NO_WEBSITE = "no_website"
STATUS_UNREADABLE = "website_unreadable"
STATUS_SOCIAL_ONLY = "social_profile_only"

_SOCIAL_HOSTS = {
    "facebook.com": "facebook",
    "fb.com": "facebook",
    "instagram.com": "instagram",
    "twitter.com": "twitter",
    "x.com": "twitter",
    "linkedin.com": "linkedin",
    "youtube.com": "youtube",
}
# Share buttons and embeds point at the network, not at the business.
_SOCIAL_NON_PROFILE = {"", "sharer", "sharer.php", "share", "intent", "dialog", "plugins", "tr", "embed", "watch", "p"}

_CONTACT_HINT = re.compile(r"contact|about|kontakt|contacto|get[-_ ]in[-_ ]touch", re.IGNORECASE)

# Template and vendor addresses that belong to nobody at the business.
_PLACEHOLDER_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "email.com",
    "yourdomain.com",
    "mysite.com",
    "sentry.io",
    "wixpress.com",
    "sentry-next.wixpress.com",
)
# "logo@2x.png" matches an email pattern.
_FILE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".css", ".js", ".ico", ".mp4")


def _bare_host(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    return host.removeprefix("www.")


def _social_profile(url: str) -> tuple[str, str] | None:
    """Return ``(network, url)`` if ``url`` is a social profile."""
    host = _bare_host(url).removeprefix("m.")
    network = _SOCIAL_HOSTS.get(host)
    if network is None:
        return None
    first_segment = urlsplit(url).path.strip("/").split("/")[0].lower()
    if first_segment in _SOCIAL_NON_PROFILE:
        return None
    return network, url


def _unwrap_google_redirect(url: str) -> str:
    """Maps sometimes links ``google.com/url?q=<target>`` instead of the target."""
    parts = urlsplit(url)
    if parts.path == "/url" and _bare_host(url) == "google.com":
        target = parse_qs(parts.query).get("q", [""])[0]
        if target:
            return target
    return url


def _clean_email(raw: str) -> str | None:
    email = raw.strip().strip(".").lower()
    if not extract_emails(email) or extract_emails(email)[0] != email:
        return None
    domain = email.rsplit("@", 1)[1]
    if email.endswith(_FILE_SUFFIXES):
        return None
    if any(domain == d or domain.endswith(f".{d}") for d in _PLACEHOLDER_DOMAINS):
        return None
    return email


def extract_contacts(html: str, page_url: str) -> dict[str, Any]:
    """Read emails, social profiles and contact-page links from one page."""
    tree = HTMLParser(html)
    found: list[str] = []
    social: dict[str, str] = {}
    contact_links: list[str] = []
    page_host = _bare_host(page_url)

    for anchor in tree.css("a[href]"):
        href = (anchor.attributes.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            for address in unquote(href[7:].split("?", 1)[0]).split(","):
                found.append(address)
            continue
        try:
            absolute = urljoin(page_url, href).split("#", 1)[0]
            scheme = urlsplit(absolute).scheme
        except ValueError:
            continue
        if scheme not in ("http", "https"):
            continue
        profile = _social_profile(absolute)
        if profile:
            social.setdefault(*profile)
        elif (
            _bare_host(absolute) == page_host
            and absolute.rstrip("/") != page_url.split("#", 1)[0].rstrip("/")
            and _CONTACT_HINT.search(f"{urlsplit(absolute).path} {anchor.text()}")
        ):
            contact_links.append(absolute)

    tree.strip_tags(["script", "style", "noscript", "template"])
    if tree.body is not None:
        # The separator keeps "Email" and "info@shop.com" in adjacent elements
        # from fusing into "Emailinfo@shop.com".
        found.extend(extract_emails(tree.body.text(separator=" ")))

    emails = list(dict.fromkeys(e for e in map(_clean_email, found) if e))
    # An address on the business's own domain is the safest one to use.
    emails.sort(key=lambda e: e.rsplit("@", 1)[1] != page_host)

    # "contact" pages before "about" pages; the sort is stable otherwise.
    links = list(dict.fromkeys(contact_links))
    links.sort(key=lambda u: "contact" not in u.lower())
    return {"emails": emails[:MAX_EMAILS_PER_PLACE], "social": social, "contact_links": links}


@asynccontextmanager
async def _open_pinned(client: httpx.AsyncClient, validated: ValidatedUrl) -> AsyncIterator[httpx.Response]:
    """GET a validated URL, trying its addresses in turn until one connects.

    Pinning bypasses the fallback a browser does by itself, and small-business
    DNS often lists a dead or misconfigured server next to a working one. Only
    addresses the guard already approved are tried.
    """
    addresses = sorted(validated.ip_addresses, key=lambda ip: ":" in ip)[:MAX_ADDRESSES]
    for position, address in enumerate(addresses, start=1):
        url, headers, extensions = _pinned_request(validated, address)
        request = client.build_request("GET", url, headers=headers, extensions=extensions)
        try:
            response = await client.send(request, stream=True)
        except httpx.ConnectError, httpx.ConnectTimeout:
            if position == len(addresses):
                raise
            continue
        try:
            yield response
        finally:
            await response.aclose()
        return


async def _fetch_page(client: httpx.AsyncClient, url: str) -> tuple[str, str] | None:
    """GET one HTML page, validating every hop. None if it is not readable."""
    target = url
    for _ in range(MAX_REDIRECT_HOPS + 1):
        host = (urlsplit(target).hostname or "").lower()
        # Resolves DNS synchronously, so it must not run on the event loop.
        validated = await asyncio.to_thread(validate_outbound_url, target, allowed_hosts=(host,), allow_http=True)
        async with _open_pinned(client, validated) as response:
            if response.is_redirect:
                target = urljoin(validated.url, response.headers.get("location", ""))
                continue
            if response.status_code != 200 or "html" not in response.headers.get("content-type", "").lower():
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) >= MAX_PAGE_BYTES:
                    break
            encoding = response.charset_encoding or "utf-8"
        try:
            return validated.url, bytes(body[:MAX_PAGE_BYTES]).decode(encoding, errors="replace")
        except LookupError:  # the server named an encoding Python does not know
            return validated.url, bytes(body[:MAX_PAGE_BYTES]).decode("utf-8", errors="replace")
    return None


async def _try_page(client: httpx.AsyncClient, url: str) -> tuple[str, str] | None:
    try:
        return await _fetch_page(client, url)
    except UrlNotAllowed as exc:
        logger.warning("Contact page rejected: %s", scrub(exc.reason))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.info("Contact page unreadable: %s", type(exc).__name__)
    return None


def _outcome(status: str, emails=None, source=None, social=None) -> dict[str, Any]:
    return {"emails": emails or [], "email_status": status, "email_source": source, "social": social or {}}


async def fetch_contacts(website: str | None) -> dict[str, Any]:
    """Look up the contact details a business publishes on its website.

    Returns:
        ``{"emails": [...], "email_status": str, "email_source": str | None,
        "social": {network: url}}``. ``email_source`` is the page the addresses
        were read from, so a person can check them.
    """
    if not website or not website.strip():
        return _outcome(STATUS_NO_WEBSITE)
    url = _unwrap_google_redirect(website.strip())
    profile = _social_profile(url)
    if profile:
        return _outcome(STATUS_SOCIAL_ONLY, social=dict([profile]))

    social: dict[str, str] = {}
    home_read = False
    try:
        async with (
            asyncio.timeout(SITE_DEADLINE_SECONDS),
            httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False, headers={"User-Agent": USER_AGENT}
            ) as client,
        ):
            page = await _try_page(client, url)
            if page is None:
                return _outcome(STATUS_UNREADABLE)
            home_read = True
            contacts = extract_contacts(page[1], page[0])
            social.update(contacts["social"])
            if contacts["emails"]:
                return _outcome(STATUS_FOUND, contacts["emails"], page[0], social)

            for link in contacts["contact_links"][:MAX_CONTACT_PAGES]:
                page = await _try_page(client, link)
                if page is None:
                    continue
                more = extract_contacts(page[1], page[0])
                for network, profile_url in more["social"].items():
                    social.setdefault(network, profile_url)
                if more["emails"]:
                    return _outcome(STATUS_FOUND, more["emails"], page[0], social)
    except TimeoutError:
        logger.info("Contact lookup hit the per-site deadline")
        if not home_read:
            return _outcome(STATUS_UNREADABLE, social=social)
    return _outcome(STATUS_NOT_FOUND, social=social)


async def enrich_places(places: list[dict[str, Any]]) -> None:
    """Add contact fields to every scraped place, in place.

    Every place gets the same keys whatever the outcome: the CSV export takes
    its columns from the first row. One broken site never fails the job.
    """
    gate = asyncio.Semaphore(MAX_CONCURRENT_SITES)

    async def _one(place: dict[str, Any]) -> None:
        async with gate:
            try:
                contacts = await fetch_contacts(place.get("website"))
            except Exception as exc:
                logger.warning("Contact lookup failed: %s", type(exc).__name__)
                contacts = _outcome(STATUS_UNREADABLE)
        place["emails"] = contacts["emails"]
        place["email_status"] = contacts["email_status"]
        place["email_source"] = contacts["email_source"]
        for network in sorted(set(_SOCIAL_HOSTS.values())):
            place[network] = contacts["social"].get(network)

    await asyncio.gather(*(_one(place) for place in places))
