"""Link threat feed + shortener unmasking + optional VirusTotal layer.

Owner-approved 2026-12-14. Three pieces, all designed so the message path
never touches the network:

1. Threat feed: the PhishDestroy DestroyList primary list (~238k phishing /
   scam domains, MIT-licensed data) is downloaded in the background, parsed
   once into a compact frozenset, and refreshed on a long interval. Lookups
   are pure set membership. If the feed is down, stale, or never loaded, the
   set is simply empty and callers fall back to their previous behavior
   (fail-open) — a feed problem can never break message handling.

2. Shortener unmasking: redirect resolution happens in background tasks and
   is cached (positive and negative). The message path only ever reads the
   cache; an uncached short link schedules a resolution and is treated
   exactly as before (a shortener, counted risky by the caller).

3. VirusTotal (optional, dormant by default): active ONLY when the
   DANK_VIRUSTOTAL_API_KEY environment variable is set by the owner. Same
   shape as unmasking — background lookups, cached results, a token bucket
   well under the free tier's 4 requests/minute. Without a key it is a
   complete no-op.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Awaitable, Callable, Dict, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

FEED_URLS: Tuple[str, ...] = (
    "https://raw.githubusercontent.com/phishdestroy/destroylist/main/list.txt",
    "https://cdn.jsdelivr.net/gh/phishdestroy/destroylist@main/list.txt",
)
FEED_REFRESH_INTERVAL_SECONDS = 6 * 60 * 60
FEED_FETCH_TIMEOUT_SECONDS = 20.0
# A parsed feed smaller than this is treated as a broken download, not a feed.
FEED_MIN_ENTRIES = 10_000

UNMASK_MAX_HOPS = 5
UNMASK_TIMEOUT_SECONDS = 4.0
UNMASK_POSITIVE_TTL_SECONDS = 60 * 60
UNMASK_NEGATIVE_TTL_SECONDS = 5 * 60

VT_API_BASE = "https://www.virustotal.com/api/v3/domains/"
VT_ENV_KEY = "DANK_VIRUSTOTAL_API_KEY"
VT_CACHE_TTL_SECONDS = 24 * 60 * 60
# Free tier allows 4 requests/minute; stay well under it.
VT_BUCKET_CAPACITY = 3.0
VT_BUCKET_REFILL_PER_SECOND = 3.0 / 60.0

_DOMAINS: frozenset = frozenset()
_LAST_REFRESH_MONO: float = 0.0
_LAST_REFRESH_WALL: float = 0.0
_LAST_ERROR: str = ""
_SOURCE_URL: str = ""
_REFRESH_TASK: Optional[asyncio.Task] = None

# url -> (final_url_or_None, expires_mono)
_UNMASK_CACHE: Dict[str, Tuple[Optional[str], float]] = {}
_UNMASK_INFLIGHT: Set[str] = set()

# host -> (malicious, expires_mono)
_VT_CACHE: Dict[str, Tuple[bool, float]] = {}
_VT_INFLIGHT: Set[str] = set()
_VT_TOKENS: float = VT_BUCKET_CAPACITY
_VT_TOKENS_AT: float = 0.0


def _log(message: str) -> None:
    print(f"[link_threat_feed] {message}", flush=True)


# ---------------------------------------------------------------------------
# Feed parsing + lookup
# ---------------------------------------------------------------------------


def normalize_host(value: str) -> str:
    text = str(value or "").strip().lower().rstrip(".")
    if "://" in text:
        try:
            text = urlparse(text).hostname or ""
        except Exception:
            return ""
    text = text.split(":", 1)[0].strip().rstrip(".")
    if text.startswith("www."):
        text = text[4:]
    return text


def parse_feed_text(text: str) -> frozenset:
    """Parse a one-domain-per-line feed (hosts-style prefixes tolerated)."""
    domains: Set[str] = set()
    for raw in str(text or "").splitlines():
        line = raw.strip().lower()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        # hosts format: "0.0.0.0 domain"
        parts = line.split()
        candidate = parts[-1] if parts else ""
        # adblock format: "||domain^"
        if candidate.startswith("||"):
            candidate = candidate[2:]
        candidate = candidate.rstrip("^").strip().rstrip(".")
        if not candidate or candidate in {"localhost", "broadcasthost"}:
            continue
        if any(ch in candidate for ch in ("/", " ", "\t", "*")):
            continue
        domains.add(candidate)
    return frozenset(domains)


def is_listed_host(host: str) -> bool:
    """True when the host or any parent suffix of it is on the feed.

    A listed parent (evil.example.com) catches its subdomains; a listed
    subdomain (bad.vercel.app) never condemns its parent (vercel.app),
    because suffixes are only ever taken from the queried host upward.
    """
    normalized = normalize_host(host)
    if not normalized or not _DOMAINS:
        return False
    if normalized in _DOMAINS:
        return True
    labels = normalized.split(".")
    for i in range(1, len(labels) - 1):
        if ".".join(labels[i:]) in _DOMAINS:
            return True
    return False


def feed_status() -> Dict[str, object]:
    return {
        "loaded": bool(_DOMAINS),
        "domain_count": len(_DOMAINS),
        "last_refresh_at": _LAST_REFRESH_WALL or None,
        "last_error": _LAST_ERROR,
        "source_url": _SOURCE_URL,
    }


def feed_status_text() -> str:
    status = feed_status()
    if status["loaded"]:
        return f"{int(status['domain_count']):,} domains loaded"
    if status["last_error"]:
        return "not loaded (last refresh failed; links use standard rules)"
    return "not loaded yet (links use standard rules)"


# ---------------------------------------------------------------------------
# Feed download + refresh loop (background only; never on the message path)
# ---------------------------------------------------------------------------


async def _fetch_text(url: str) -> str:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=FEED_FETCH_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.text()


async def refresh_once(
    fetch: Optional[Callable[[str], Awaitable[str]]] = None,
) -> bool:
    """Download + parse the feed; swap the set atomically on success only."""
    global _DOMAINS, _LAST_REFRESH_MONO, _LAST_REFRESH_WALL, _LAST_ERROR, _SOURCE_URL
    fetch_fn = fetch or _fetch_text
    last_exc: Optional[BaseException] = None
    for url in FEED_URLS:
        try:
            text = await fetch_fn(url)
            parsed = parse_feed_text(text)
            if len(parsed) < FEED_MIN_ENTRIES:
                raise ValueError(
                    f"feed from {url} parsed to only {len(parsed)} entries"
                )
            _DOMAINS = parsed
            _LAST_REFRESH_MONO = time.monotonic()
            _LAST_REFRESH_WALL = time.time()
            _LAST_ERROR = ""
            _SOURCE_URL = url
            _log(f"feed loaded domains={len(parsed)} source={url}")
            return True
        except Exception as exc:  # keep the old set; fail open
            last_exc = exc
            continue
    _LAST_ERROR = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "unknown"
    _log(f"feed refresh failed (keeping {len(_DOMAINS)} domains): {_LAST_ERROR}")
    return False


async def _refresh_loop() -> None:
    while True:
        try:
            await refresh_once()
        except Exception as exc:  # the loop must never die on a bad refresh
            _log(f"refresh loop error: {type(exc).__name__}: {exc}")
        await asyncio.sleep(FEED_REFRESH_INTERVAL_SECONDS)


def ensure_started() -> None:
    """Start the background refresh loop if it is not already running.

    Safe to call from any handler: cheap, idempotent, and never blocks.
    """
    global _REFRESH_TASK
    try:
        if _REFRESH_TASK is not None and not _REFRESH_TASK.done():
            return
        loop = asyncio.get_running_loop()
        _REFRESH_TASK = loop.create_task(_refresh_loop(), name="link_threat_feed_refresh")
    except RuntimeError:
        return


# ---------------------------------------------------------------------------
# Shortener unmasking (background resolution + cache; sync cache reads)
# ---------------------------------------------------------------------------


async def _default_request(url: str, method: str) -> Tuple[int, Optional[str]]:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=UNMASK_TIMEOUT_SECONDS)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; DankShield link check)"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.request(
            method, url, allow_redirects=False
        ) as response:
            return int(response.status), response.headers.get("Location")


async def unmask_url(
    url: str,
    *,
    max_hops: int = UNMASK_MAX_HOPS,
    request: Optional[
        Callable[[str, str], Awaitable[Tuple[int, Optional[str]]]]
    ] = None,
) -> Optional[str]:
    """Follow a redirect chain (headers only) and return the final URL.

    Returns None on any failure: bad scheme, hop cap exceeded, redirect
    loop, timeout, or a non-redirect first response that is not a success.
    """
    request_fn = request or _default_request
    current = str(url or "").strip()
    seen: Set[str] = set()
    for _ in range(max(1, int(max_hops)) + 1):
        parsed = urlparse(current)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        if current in seen:
            return None
        seen.add(current)
        try:
            status, location = await request_fn(current, "HEAD")
            if status in {405, 501} or (300 <= status < 400 and not location):
                status, location = await request_fn(current, "GET")
        except Exception:
            return None
        if 300 <= status < 400 and location:
            current = urljoin(current, location)
            continue
        if 200 <= status < 300:
            return current
        return None
    return None


def cached_unmask(url: str) -> Optional[str]:
    entry = _UNMASK_CACHE.get(str(url or ""))
    if entry is None:
        return None
    final_url, expires = entry
    if time.monotonic() >= expires:
        _UNMASK_CACHE.pop(str(url or ""), None)
        return None
    return final_url


def schedule_unmask(url: str) -> None:
    """Kick off a background resolution unless cached or already running."""
    key = str(url or "")
    if not key or key in _UNMASK_INFLIGHT or key in _UNMASK_CACHE:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _UNMASK_INFLIGHT.add(key)

    async def _run() -> None:
        try:
            final_url = await unmask_url(key)
            ttl = (
                UNMASK_POSITIVE_TTL_SECONDS
                if final_url
                else UNMASK_NEGATIVE_TTL_SECONDS
            )
            _UNMASK_CACHE[key] = (final_url, time.monotonic() + ttl)
        finally:
            _UNMASK_INFLIGHT.discard(key)

    loop.create_task(_run(), name="link_unmask")


def effective_host(url: str, shortener_hosts) -> Tuple[str, bool]:
    """The host a URL should be judged by, plus whether it was unmasked.

    Non-shorteners judge by their own host. Shorteners judge by their
    cached final destination when one is known; otherwise a background
    resolution is scheduled and the shortener host itself is returned
    (today's behavior) for this message.
    """
    host = normalize_host(url)
    if not host:
        return "", False
    try:
        is_shortener = host in {normalize_host(h) for h in (shortener_hosts or ())}
    except Exception:
        is_shortener = False
    if not is_shortener:
        return host, False
    final_url = cached_unmask(url)
    if final_url:
        final_host = normalize_host(final_url)
        if final_host:
            return final_host, True
    schedule_unmask(url)
    return host, False


# ---------------------------------------------------------------------------
# VirusTotal (optional, dormant without the owner's env key)
# ---------------------------------------------------------------------------


def vt_enabled() -> bool:
    return bool(os.environ.get(VT_ENV_KEY, "").strip())


def _vt_take_token() -> bool:
    global _VT_TOKENS, _VT_TOKENS_AT
    now = time.monotonic()
    if _VT_TOKENS_AT:
        _VT_TOKENS = min(
            VT_BUCKET_CAPACITY,
            _VT_TOKENS + (now - _VT_TOKENS_AT) * VT_BUCKET_REFILL_PER_SECOND,
        )
    _VT_TOKENS_AT = now
    if _VT_TOKENS >= 1.0:
        _VT_TOKENS -= 1.0
        return True
    return False


def vt_cached_malicious(host: str) -> Optional[bool]:
    """Cached VT verdict for a host, or None when unknown / VT disabled."""
    if not vt_enabled():
        return None
    normalized = normalize_host(host)
    entry = _VT_CACHE.get(normalized)
    if entry is None:
        return None
    malicious, expires = entry
    if time.monotonic() >= expires:
        _VT_CACHE.pop(normalized, None)
        return None
    return malicious


async def _vt_request(host: str) -> bool:
    import aiohttp

    api_key = os.environ.get(VT_ENV_KEY, "").strip()
    timeout = aiohttp.ClientTimeout(total=UNMASK_TIMEOUT_SECONDS * 2)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            f"{VT_API_BASE}{host}", headers={"x-apikey": api_key}
        ) as response:
            response.raise_for_status()
            payload = await response.json()
    stats = (
        (payload or {}).get("data", {}).get("attributes", {}).get(
            "last_analysis_stats", {}
        )
        or {}
    )
    flagged = int(stats.get("malicious", 0) or 0) + int(
        stats.get("suspicious", 0) or 0
    )
    return flagged > 0


async def vt_lookup(
    host: str,
    *,
    request: Optional[Callable[[str], Awaitable[bool]]] = None,
) -> Optional[bool]:
    """One VT domain check under the rate cap; None when it cannot run."""
    if not vt_enabled():
        return None
    normalized = normalize_host(host)
    if not normalized:
        return None
    cached = vt_cached_malicious(normalized)
    if cached is not None:
        return cached
    if not _vt_take_token():
        return None
    try:
        malicious = await (request or _vt_request)(normalized)
    except Exception:
        return None
    _VT_CACHE[normalized] = (bool(malicious), time.monotonic() + VT_CACHE_TTL_SECONDS)
    return bool(malicious)


def schedule_vt_lookup(host: str) -> None:
    """Background VT lookup unless disabled, cached, or already running."""
    if not vt_enabled():
        return
    normalized = normalize_host(host)
    if not normalized or normalized in _VT_INFLIGHT:
        return
    if vt_cached_malicious(normalized) is not None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _VT_INFLIGHT.add(normalized)

    async def _run() -> None:
        try:
            await vt_lookup(normalized)
        finally:
            _VT_INFLIGHT.discard(normalized)

    loop.create_task(_run(), name="link_vt_lookup")


def reset_state_for_tests() -> None:
    global _DOMAINS, _LAST_REFRESH_MONO, _LAST_REFRESH_WALL, _LAST_ERROR, _SOURCE_URL
    global _VT_TOKENS, _VT_TOKENS_AT
    _DOMAINS = frozenset()
    _LAST_REFRESH_MONO = 0.0
    _LAST_REFRESH_WALL = 0.0
    _LAST_ERROR = ""
    _SOURCE_URL = ""
    _UNMASK_CACHE.clear()
    _UNMASK_INFLIGHT.clear()
    _VT_CACHE.clear()
    _VT_INFLIGHT.clear()
    _VT_TOKENS = VT_BUCKET_CAPACITY
    _VT_TOKENS_AT = 0.0


__all__ = [
    "FEED_URLS",
    "cached_unmask",
    "effective_host",
    "ensure_started",
    "feed_status",
    "feed_status_text",
    "is_listed_host",
    "normalize_host",
    "parse_feed_text",
    "refresh_once",
    "reset_state_for_tests",
    "schedule_unmask",
    "schedule_vt_lookup",
    "unmask_url",
    "vt_cached_malicious",
    "vt_enabled",
    "vt_lookup",
]
