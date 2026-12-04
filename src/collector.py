"""
RSS feed collector for ai-news-agent
"""
import calendar
import gzip
import html
import io
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, NotRequired, TypedDict, cast
from urllib.error import URLError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse, parse_qs, urlencode
from urllib.request import Request, urlopen

import feedparser
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

try:
    from config import (
        RSS_MAX_FEED_BYTES,
        RSS_MAX_WORKERS,
        RSS_TIMEOUT,
        RSS_RETRIES,
        RSS_USER_AGENT,
    )
    from item_types import CollectedItem, FeedMode, SourceRole
    from ranking import normalize_feed_mode, normalize_source_role
except ModuleNotFoundError:  # pragma: no cover - module execution fallback
    from .config import (
        RSS_MAX_FEED_BYTES,
        RSS_MAX_WORKERS,
        RSS_TIMEOUT,
        RSS_RETRIES,
        RSS_USER_AGENT,
    )
    from .item_types import CollectedItem, FeedMode, SourceRole
    from .ranking import normalize_feed_mode, normalize_source_role

logger = logging.getLogger(__name__)

_DAY = timedelta(days=1)
_MAX_FUTURE_SKEW = timedelta(hours=1)

# Location of feeds configuration file (project root)
_FEEDS_FILE = Path(__file__).resolve().parent.parent / "feeds.json"


class CollectionStats(TypedDict):
    feeds_total: int
    feeds_succeeded: int
    feeds_failed: int
    items_collected: int
    feed_errors: list[dict[str, str]]
    core_feeds_failed: NotRequired[int]
    repeats_dropped: NotRequired[int]


class FeedFetchResult(TypedDict):
    source: str
    category: str
    source_type: str
    source_role: SourceRole
    feed_mode: FeedMode
    entries: list[dict[str, Any]]
    ok: bool
    error: str


def _load_feeds() -> dict[str, dict[str, str]]:
    try:
        raw_feeds = json.loads(_FEEDS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.error("feeds.json not found at %s", _FEEDS_FILE)
        return {}
    except json.JSONDecodeError as exc:
        logger.error("feeds.json is invalid JSON: %s", exc)
        return {}

    if not isinstance(raw_feeds, dict):
        logger.error("feeds.json must be a JSON object mapping URL to metadata")
        return {}

    validated: dict[str, dict[str, str]] = {}
    for raw_url, raw_meta in raw_feeds.items():
        if not isinstance(raw_url, str) or not raw_url.strip():
            logger.warning("Skipping feed with invalid URL key: %r", raw_url)
            continue
        if not isinstance(raw_meta, dict):
            logger.warning("Skipping feed %s because metadata is not an object", raw_url)
            continue

        source = str(raw_meta.get("source", "")).strip()
        category = str(raw_meta.get("category", "All")).strip() or "All"
        if not source:
            source = urlparse(raw_url).netloc or "Unknown Source"
            logger.warning("Feed %s missing source; using %s", raw_url, source)

        source_type = str(raw_meta.get("type", "news")).strip().lower() or "news"
        source_role = normalize_source_role(raw_meta.get("source_role"))
        feed_mode = normalize_feed_mode(raw_meta.get("feed_mode"))

        validated[raw_url] = {
            "source": source,
            "category": category,
            "type": source_type,
            "source_role": source_role,
            "feed_mode": feed_mode,
        }

    logger.info("Loaded %d valid feeds from feeds.json", len(validated))
    return validated


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_date(entry: dict[str, Any]) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        tup = entry.get(attr)
        if tup:
            return datetime.fromtimestamp(calendar.timegm(tup), tz=timezone.utc)
    return None


def _clean_html_text(value: Any) -> str:
    if not value:
        return ""

    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_url(url: str) -> str:
    """
    Normalize URL to improve duplicate detection.
    - Lowercase scheme and host
    - Remove trailing slashes
    - Remove common tracking parameters
    - Remove www. prefix
    """
    parsed = urlparse(url)

    # Lowercase scheme and netloc
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()

    # Remove www. prefix
    if netloc.startswith("www."):
        netloc = netloc[4:]

    # Remove trailing slash from path
    path = parsed.path.rstrip("/") if parsed.path != "/" else parsed.path

    # Remove common tracking parameters
    tracking_params = {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "ref", "source", "fbclid", "gclid", "mc_cid", "mc_eid",
    }

    if parsed.query:
        query_params = parse_qs(parsed.query, keep_blank_values=True)
        filtered_params = {
            k: v for k, v in query_params.items()
            if k.lower() not in tracking_params
        }
        query = urlencode(filtered_params, doseq=True) if filtered_params else ""
    else:
        query = ""

    return urlunparse((scheme, netloc, path, "", query, ""))


_GZIP_MAGIC = b"\x1f\x8b"


def _gunzip(payload: bytes, url: str) -> bytes:
    """Some servers gzip a feed although the request did not ask for it."""
    # A bounded read caps memory; a truncated or corrupt stream raises.
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as stream:
        data = stream.read(RSS_MAX_FEED_BYTES + 1)
    if len(data) > RSS_MAX_FEED_BYTES:
        raise ValueError(
            f"Feed response exceeded max size ({RSS_MAX_FEED_BYTES} bytes): {url}"
        )
    return data


def _log_retry(retry_state) -> None:  # type: ignore[no-untyped-def]
    """Log retry attempts."""
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    logger.warning(
        "Fetch attempt %s failed, retrying: %s",
        retry_state.attempt_number,
        exc,
    )


@retry(
    stop=stop_after_attempt(RSS_RETRIES + 1),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((URLError, TimeoutError)),
    before_sleep=_log_retry,
    reraise=True,
)
def _fetch_with_retry(url: str) -> feedparser.FeedParserDict:
    """Fetch RSS feed with retry logic and request timeout."""
    request = Request(url, headers={"User-Agent": RSS_USER_AGENT})
    with urlopen(request, timeout=RSS_TIMEOUT) as response:
        payload = response.read(RSS_MAX_FEED_BYTES + 1)
        if len(payload) > RSS_MAX_FEED_BYTES:
            raise ValueError(
                f"Feed response exceeded max size ({RSS_MAX_FEED_BYTES} bytes): {url}"
            )
        response_headers = {
            header.lower(): value for header, value in response.headers.items()
        }
        if payload[:2] == _GZIP_MAGIC:
            payload = _gunzip(payload, url)
        response_headers.setdefault("content-type", "application/rss+xml")
        # Parsing bytes needs an explicit base; feedparser applies xml:base on top.
        response_headers["content-location"] = urljoin(
            response.geturl(), response_headers.get("content-location", "")
        )
    return feedparser.parse(payload, response_headers=response_headers)


def _fetch_feed_entries(
    url: str,
    meta: dict[str, str],
) -> FeedFetchResult:
    category = meta.get("category", "All")
    src = meta.get("source", urlparse(url).netloc or "Unknown Source")
    source_type = meta.get("type", "news")
    source_role = cast(SourceRole, meta.get("source_role", "independent_reporting"))
    feed_mode = cast(FeedMode, meta.get("feed_mode", "core"))
    try:
        logger.info("Fetching %s...", src)
        parsed = _fetch_with_retry(url)
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        logger.error("Feed error for %s: %s", url, error)
        return {
            "source": src,
            "category": category,
            "source_type": source_type,
            "source_role": source_role,
            "feed_mode": feed_mode,
            "entries": [],
            "ok": False,
            "error": error,
        }

    if parsed.bozo:
        logger.warning(
            "Parse warning for %s: %s",
            src,
            getattr(parsed, "bozo_exception", "unknown warning"),
        )

    entries = list(parsed.entries) if hasattr(parsed, "entries") else []
    has_usable_entries = any(
        _parse_date(entry)
        and _clean_html_text(entry.get("title", ""))
        and str(entry.get("link", "")).strip()
        for entry in entries
    )
    ok = not parsed.bozo or has_usable_entries
    if not ok:
        logger.error("Feed parse failed for %s: malformed feed with no usable entries", src)
    error_message = "" if ok else "malformed feed with no usable entries"
    logger.debug("Found %d entries from %s", len(entries), src)
    return {
        "source": src,
        "category": category,
        "source_type": source_type,
        "source_role": source_role,
        "feed_mode": feed_mode,
        "entries": entries,
        "ok": ok,
        "error": error_message,
    }


def collect_items_with_stats() -> tuple[list[CollectedItem], CollectionStats]:
    """Return collected items plus feed health stats for the current run."""
    now = _now()
    cutoff = now - _DAY
    latest = now + _MAX_FUTURE_SKEW
    logger.info("Collecting items between %s and %s", cutoff, latest)
    items: list[CollectedItem] = []
    feeds = _load_feeds()
    feed_results: list[FeedFetchResult] = []

    max_workers = max(1, min(RSS_MAX_WORKERS, len(feeds)))
    if max_workers == 1:
        for url, meta in feeds.items():
            feed_results.append(_fetch_feed_entries(url, meta))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(_fetch_feed_entries, url, meta)
                for url, meta in feeds.items()
            ]
            for future in as_completed(futures):
                feed_results.append(future.result())

    feeds_succeeded = 0
    feeds_failed = 0
    core_feeds_failed = 0
    feed_errors: list[dict[str, str]] = []

    for result in feed_results:
        if result["ok"]:
            feeds_succeeded += 1
        else:
            feeds_failed += 1
            if result["feed_mode"] != "discovery_only":
                core_feeds_failed += 1
            feed_errors.append(
                {
                    "source": result["source"],
                    "error": result["error"],
                }
            )
        for e in result["entries"]:
            ts = _parse_date(e)
            if not ts:
                continue

            if ts < cutoff or ts > latest:
                continue

            title = _clean_html_text(e.get("title", ""))
            link = str(e.get("link", "")).strip()
            if not (title and link):
                continue

            # Use normalized URL directly as the dedupe key.
            normalized_link = normalize_url(link)
            summary = _clean_html_text(e.get("summary") or e.get("description") or "")

            items.append(
                {
                    "id": normalized_link,
                    "title": title,
                    "original_title": title,
                    "link": link,  # Keep original link for display
                    "source": result["source"],
                    "published": ts,
                    "category": result["category"],
                    "summary": summary,
                    "source_type": result["source_type"],
                    "source_role": result["source_role"],
                    "feed_mode": result["feed_mode"],
                }
            )

    logger.info("Collected %d total items from all feeds", len(items))
    return items, {
        "feeds_total": len(feeds),
        "feeds_succeeded": feeds_succeeded,
        "feeds_failed": feeds_failed,
        "core_feeds_failed": core_feeds_failed,
        "items_collected": len(items),
        "feed_errors": feed_errors,
    }


def collect_items() -> list[CollectedItem]:
    """Return items within the 24-hour window plus one hour of future skew."""
    items, _stats = collect_items_with_stats()
    return items
