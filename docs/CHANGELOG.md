# Changelog

All notable changes to the Headwater API will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`email_status` and `email_source` on places.** They say why a place has no
  email (`not_found`, `no_website`, `website_unreadable`, `social_profile_only`)
  and which page an address was read from.

### Fixed

- **`email_extraction=true` did nothing.** The flag was accepted, documented and
  stored, but never acted on. Search jobs now read the published email addresses
  and social links from each place's own website: the linked page, then up to
  two contact or about pages. These requests go directly to the site, not
  through the configured proxy.
- **`job.completed` and `job.failed` webhooks were never sent.** Both could be
  subscribed to, but only `monitor.changed` was delivered.
- **Maps searches sometimes returned one place and reported success.** Going
  back from a place could leave Maps entirely, after which every remaining
  result was skipped without an error. The search is now reloaded.
- **A Maps search could list one place twice and drop another**, when the
  details panel was slow or a business also appeared as an advert.
- **Webhook deliveries could fail on hosts without IPv6.** The connection is
  pinned to one resolved address, which could be an unreachable IPv6 one. IPv4
  is now preferred.
- **`POST /google-maps/webhooks` never returned the signing secret**, so a
  receiver could not verify deliveries signed with a generated one.

## [2.2.5] - 2026-11-18

`/google-trends/trending-now` works again, autocomplete recovers on its own from an
exhausted connection pool, and the runtime image ships with no known vulnerabilities.

### Fixed

- **`/google-trends/trending-now` answered 502 to every request.** Since early
  November 2026 Google refuses the batchexecute RPC trendspy uses (`i0OFE`,
  HTTP 200 with a null payload and RPC status 7, PERMISSION_DENIED) for every
  caller, and trendspy then crashed on `json.loads(None)`. The list is now read
  from the Trending Now page, which embeds the same rows; the response shape is
  unchanged. A throttled page is a 429 with `Retry-After`, and a page Google
  redesigns is a 502 "unusable response" rather than a crash.
- **Autocomplete and Google News URL decoding could fail permanently with
  `httpx.PoolTimeout`.** Once the shared connection pool ran out of
  connections it never recovered: a production instance answered 500 to every
  autocomplete request from 2026-10-29 until it was restarted three weeks
  later, and Google News decoding failed on the same pool first. The pool is
  now discarded and rebuilt, and the request retried once, when it times out
  waiting for a connection; the old pool is closed after the read timeout so
  requests still running on it can finish. This is a recovery, not a fix for
  whatever leaves connections checked out, which is not yet known. Decode
  failures now log the exception type, since `PoolTimeout` has no message.
- **Two default `SUSPICIOUS_PATTERNS` never ran.** `eval(` and `alert(` are not
  valid regular expressions, so they were dropped (with a warning logged on
  every request). A pattern that does not compile is now matched literally.
  Like the other patterns, a match only marks the query invalid, and the
  autocomplete endpoint then sends the sanitized (percent-encoded) query, so a
  query containing `eval(` or `alert(` now reaches Google encoded, as one
  containing `<script` already did.

### Security

- **Transitive dependencies with known vulnerabilities.** Advisories published
  after 2.2.4 made `pip-audit` and Trivy fail on `main` and on every open pull
  request. `requirements.lock` now pins fixed versions: brotli 1.2.1,
  certifi 2026.10.23, dnspython 2.9.2, filelock 4.2.12, pillow 13.0.0,
  pyasn1 0.6.5, soupsieve 4.1.1 and urllib3 2.8.0. No direct pins in
  `requirements.txt` changed.
- **The runtime image no longer ships pip.** pip vendors its own certifi and
  setuptools `pkg_resources`, which Trivy flagged (GHSA-6q48-6c7w-9gw2,
  CVE-2025-47273, CVE-2026-59890) independently of `requirements.lock`. Nothing
  in the running container uses pip, so both the base image's and the venv's
  copies are removed after the Playwright browser install.

### Changed

- Dependency updates: tldextract 5.4.0, gnews 0.8.3, google-auth 2.62.0,
  playwright 1.64.1; dev tools pytest 9.2.0, pytest-asyncio 1.4.1,
  ruff 0.17.3 (also the CI lint pin) and mypy 2.4.1.

### Documentation

- `ROADMAP.md` named 2.2.2 as the current release; it now names 2.2.4.

## [2.2.4] - 2026-09-26

Google rate limits now come back as `429` with `Retry-After` instead of `502`/`500`,
so clients can back off, and `/google-trends/trending-now-news-by-ids` works.

### Fixed

- **Upstream rate limiting was reported as 502 or 500.** When Google throttles
  Headwater, the endpoint now answers `429 Too Many Requests` with a
  `Retry-After` header and an RFC 7807 body of type `upstream_rate_limited`,
  carrying `upstream` (which service) and `retry_after` (seconds). Google's own
  `Retry-After` is passed on when it sends one; otherwise
  `UPSTREAM_RETRY_AFTER_SECONDS` (default 60) is used. It is logged as a warning,
  not as an internal error, and never cached. Covered:
  - **Google Trends**, every endpoint: HTTP 429 and trendspy's
    `TrendsQuotaExceededError` (the usual failure of `related-queries` and
    `related-topics`) used to be `502 Upstream Google Trends request failed`.
  - **Google News** feed endpoints (`search`, `top`, `topic`, `location`,
    `source`, `articles`): gnews' `RateLimitError` used to be a 500.
  - **Google Autocomplete** (`autocomplete`, not `variations=true`): Google's
    429 used to be `500 Internal Server Error: 429: ...`.

  Genuine upstream failures keep their existing status (502 for Trends).
  YouTube transcripts are unchanged: youtube-transcript-api raises the same
  `IpBlocked` for a 429 and for a captcha page, so it stays `503`.
- **`/google-trends/trending-now-news-by-ids` could never succeed.** It split
  `news_tokens` on commas and sent bare strings; Google's news RPC takes each
  token as `[id, language, geo]`, answers bare strings with a null payload, and
  trendspy 0.1.6 then crashed on `json.loads(None)` ("the JSON object must be
  str, bytes or bytearray, not NoneType"). Even a successful answer was rejected
  by the old response check. The endpoint now:
  - accepts comma-separated numeric IDs (completed with language `en` and the new
    `geo` parameter, default `US`) or the `news_tokens` JSON array exactly as
    `/trending-now` returns it; malformed tokens, more than 50 tokens or
    `max_news` outside 1-50 are rejected with 400/422 before Google is called;
  - calls the RPC itself instead of trendspy's method, returning articles as
    `{title, url, source, picture, time, snippet}`, an empty result for tokens
    Google does not know, and a 502 with a clear detail if Google refuses the
    tokens.
- **`/google-trends/trending-now-showcase-timeline`** still cannot return data:
  Google answers HTTP 400 to the request trendspy 0.1.6 (the latest release)
  builds, for every keyword and timeframe. It now returns a 502 whose detail
  says a retry will not help, instead of "Please retry". Any other Trends call
  Google rejects with 400 gets the same detail.

### Added

- `UPSTREAM_RETRY_AFTER_SECONDS` setting (see Fixed).

## [2.2.3] - 2026-09-24

Fixes two bugs that broke real production deployments. Upgrade if you run
Headwater with `ENVIRONMENT=production` or rely on the container health check.

### Fixed

- **Production rejected every custom domain.** The allowed Host headers were
  hardcoded to `api.headwater.com`, `headwater.com` and `localhost` in
  production, so self-hosted deployments on their own domain got
  `400 Invalid host header` on every request. The new `ALLOWED_HOSTS` setting
  (comma separated, default `*`) controls it; `localhost` and `127.0.0.1` are
  always allowed so container health checks keep working, and production logs a
  warning while it is `*`.
- **Docker marked the container unhealthy after about 50 minutes.** `/health`
  was rate limited like any route, and the health check (every 30 s, 120/h)
  exceeds the default budget of 100/h. `/health` and `/ping` are now exempt
  (exact paths; `/health/detailed` stays limited).

### Added

- `ALLOWED_HOSTS` setting (see Fixed).
- Logo and brand assets in `docs/assets/brand/`; the README header shows the
  logo, switching between light and dark.

### Changed

- Documentation rewritten to match the code; `docs/API_REFERENCE.md` is
  generated from the OpenAPI schema and checked in CI.
- `make version-*` bumps every place a release reads the version, and CI
  fails if they disagree.

## [2.2.2] - 2026-09-23

First release from the `HouseofLoops` organisation. The application code is
the same as 2.2.1.

### Changed

- **The repository moved to the `HouseofLoops` organisation**:
  https://github.com/HouseofLoops/headwater (old URLs redirect).
- **GHCR images are now published to `ghcr.io/houseofloops/headwater`.** Images
  up to 2.2.1 stay at `ghcr.io/rainmanjam/headwater`, which receives no new
  releases. Docker Hub (`rainmanjam/headwater`) is unchanged.
- Signer identity for new releases:
  `https://github.com/HouseofLoops/headwater/.github/workflows/release.yml@refs/heads/main`.
  Releases up to 2.2.1 keep the `rainmanjam` identity. `make docker-verify` and
  the documented commands accept both.

## [2.2.1] - 2026-09-23

Supply-chain release. The application code is the same as 2.2.0; only image
signing, the SBOM attestation, and verification tooling changed.

### Changed

- **Release signing moves to cosign 3.1.3** (from 2.6.5). Signatures use the
  Sigstore bundle format. Tested keylessly: they still verify with cosign 2.6+
  as well as 3.x.
- **The SBOM is attested with `--type spdxjson`**, not `spdx`. The old flag made
  cosign embed the SPDX JSON as one string. It is now a real JSON object that
  policy engines can query, under the same predicate type
  (`https://spdx.dev/Document`). The 2.1.0 and 2.2.0 SBOM attestations stay as
  they are and verify only with cosign 2.x.
- The release now **verifies its own signatures and attestations on both
  registries before publishing** the GitHub release.
- `make docker-verify` checks CI's keyless signature and SBOM without prompts.
  It needs cosign 2.6 or newer.

### Removed

- The key-based signing path: `make docker-sign`, `docker-sign-sbom`,
  `docker-sign-vuln`, `scripts/sign_image.sh` and `scripts/verify_attestations.sh`.
  It pointed at a private key that did not exist, its public key was never
  published, and no released image was ever signed with it.

### Added

- `.github/workflows/cosign-smoke.yml`: runs keyless sign, attest and verify on
  a throwaway image whenever the signing workflows change, and records what
  cosign 2.x can still verify.

## [2.2.0] - 2026-09-23

Releases 2.0.0 and 2.1.0 are described in their
[GitHub release notes](https://github.com/rainmanjam/headwater/releases).

### Fixed

- **Autocomplete `ds` filter was ignored.** `str()` of a `(str, Enum)` member is
  `DataSource.YOUTUBE` on Python 3.12+, and httpx sent that to Google instead of
  `yt`. All enums are now `StrEnum`. Autocomplete requests using `ds` get a new
  cache key, so they miss the cache once after upgrading.
- **YouTube transcript requests had no timeout.** A stalled connection held an
  executor thread forever. Requests now use `HTTP_CONNECTION_TIMEOUT` /
  `HTTP_READ_TIMEOUT`, a timeout is retried with proxy rotation, and a final
  timeout returns **504** (previously 500, or a misleading 502).
- **`/health/detailed` could return the Redis password.** A failed durability
  probe echoed the exception text, which can include `REDIS_URL`. It now logs the
  error and reports `"unknown"`.
- **Maps scrape jobs could stall in `pending`.** The background task had no
  strong reference and could be garbage-collected mid-run.
- A bare `except:` in optional API-key auth turned request cancellation into
  "no API key".
- `from app.schemas import ...` and `from app.services import *` raised
  `ImportError`.
- Photo URLs are matched by hostname (`*.googleusercontent.com`), not by
  substring.

### Security

- Request-derived values in logs go through `scrub()` at every call site that
  CodeQL flagged (19), in addition to the root-logger filter.
- bandit 1.8 could not parse Python 3.14 and silently passed every file; 1.9.4
  now scans for real, and its 13 findings are resolved.
- CodeQL: 0 open alerts (was 147). Gitleaks passes on full-history scans.

### Changed

- starlette 1.6.0 -> 1.7.0, uvicorn 0.52.4 -> 0.53.0, watchfiles 1.2.0 -> 1.3.0.
- Pydantic V2 migration completed (`field_validator`, `ConfigDict`,
  `min_length`/`max_length`). The OpenAPI schema is unchanged.
- FastAPI `Query(example=, regex=)` -> `examples=`, `pattern=`. The OpenAPI
  schema changes only in those example fields.
- Large modules split (Google Maps service/scraper, Google News, `core/utils`).
  All previous import paths still work.
- Lint and format are ruff only, and both block CI.
- cosign-installer v4, with cosign kept on 2.x so signatures verify as before.

## [1.1.0] - 2025-01-15

### Added

- **Comprehensive Performance Optimizations** across all API endpoints:
  - **Caching Infrastructure**: Implemented Redis/in-memory caching with configurable TTL for all endpoints
  - **HTTP Connection Pooling**: Added shared HTTP client pools with connection limits and timeouts
  - **Concurrent Processing**: Enhanced with asyncio.gather and semaphores for parallel operations
  - **Rate Limiting**: Integrated rate limiting middleware across all API endpoints
  - **Cache Key Generation**: Added consistent cache key generation functions for all APIs
  - **Input Sanitization**: Enhanced input validation and sanitization for security

### Performance Improvements

- **Google News API**: Added caching, concurrent URL decoding, shared HTTP clients, and rate limiting
- **Google Autocomplete API**: Implemented caching, rate limiting, HTTP connection pooling, and parallel processing
- **Google Trends API**: Added caching, rate limiting, and optimized connection management for all 10 endpoints
- **YouTube Transcripts API**: Enhanced with caching, rate limiting, and connection pooling for all 5 endpoints
- **NLTK Optimization**: Improved NLTK initialization and resource management
- **HTTP Manager**: Centralized HTTP client management with connection reuse

### Technical Enhancements

- **Cache Manager**: Unified caching interface with namespace support and TTL configuration
- **Rate Limiter**: Configurable request throttling with proper dependency injection
- **HTTP Client Pools**: Optimized connection management with keep-alive and timeout handling
- **Async Utilities**: Enhanced concurrent processing with proper error handling and resource limits

## [1.0.0] - 2025-05-31

### Added

- API versioning with `/api/v1/` prefix for all endpoints
- Comprehensive health check endpoints (`/health`, `/health/detailed`, `/ping`, `/status`)
- Configuration endpoints (`/api-config`, `/config-sources`)
- RFC7807 Problem Details for standardized error responses
- Prometheus metrics for monitoring (optional)
- Rate limiting with slowapi (optional)
- Custom OpenAPI documentation endpoints (`/api/docs`, `/api/redoc`)
- Proper startup and shutdown event handlers
- Comprehensive documentation (README, API_STRUCTURE, etc.)

### Changed

- Restructured main application with factory pattern
- Moved all API routers under versioned structure
- Updated URL paths for all endpoints
- Improved error handling with centralized exception handlers
- Enhanced middleware configuration
- Standardized router creation with BaseRouter

### Fixed

- Inconsistent naming in router tags
- Missing error handling for various scenarios
- Incomplete health checks
- Security headers configuration

## [0.2.0] - 2025-04-15

### Added

- Google Autocomplete API with comprehensive keyword variations
- YouTube Transcripts API for extracting video transcripts
- Proxy support for external API requests
- Caching layer with Redis support
- Basic health check endpoint

### Changed

- Improved error handling
- Enhanced logging configuration
- Updated dependencies

### Fixed

- Rate limiting issues
- Authentication edge cases

## [0.1.0] - 2025-03-01

### Added

- Initial release with Google News and Google Trends APIs
- Basic authentication with API keys
- Simple error handling
- Docker and Docker Compose support
- Basic documentation
