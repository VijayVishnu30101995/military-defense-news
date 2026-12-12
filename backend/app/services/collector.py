from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import re
from html import unescape
from urllib import request
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from googlenewsdecoder import gnewsdecoder
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, load_only

from app.config import settings
from app.core.content_filters import score_defense_relevance
from app.models.article import Article
from app.models.job_run import JobRun
from app.models.source import Source
from app.models.source_collection_job import SourceCollectionJob
from app.repositories.article import ArticleRepository
from app.schemas.article import ArticleCreate
from app.schemas.collection import CollectionRunResponse
from app.schemas.source_collection_job import SourceCollectionJobCreate
from app.services.alerts import alert_source_failure
from app.services.feed_text import (
    article_text_from_page,
    body_text_from_html,
    clean_author,
    clean_summary,
    score_importance,
    split_paragraphs,
)
from app.services.retention import current_cutoff
from app.services.safe_fetch import MAX_FEED_BYTES, MAX_PAGE_BYTES, open_public_url, read_limited
from app.services.source_collection_job import SourceCollectionJobService
from app.services.syndicated_copies import SyndicatedSearchFailed, find_syndicated_copy

logger = logging.getLogger(__name__)

# Feeds routinely offer tracking pixels, site furniture and author avatars as the
# first image. Storing one of those is worse than storing nothing.
JUNK_IMAGE_PATTERN = re.compile(
    r"(?:1x1|\bpixel\b|spacer|blank\.|transparent\.|\bdot\.|beacon|track(?:ing)?[-_./]|"
    r"\blogo\b|wordmark|favicon|avatar|gravatar|profile[-_]pic|\bbadge\b|\bicon\b|"
    r"placeholder|substitute\.(?:png|jpe?g|gif|webp)|/watermark/|/emoji/|default[-_](?:image|thumb)|feedburner|doubleclick|googlesyndication)",
    re.IGNORECASE,
)
# Dimensions advertised in the URL itself, e.g. .../photo-320x180.jpg, .../72x72/a.png or ?w=120&h=90
_URL_DIMENSIONS = re.compile(r"(?:[-_/](\d{2,4})x(\d{2,4})[._/-])|(?:[?&](?:w|width)=(\d{2,4}))", re.IGNORECASE)
IMAGE_MIN_EDGE = 320
# news.google.com item links are redirects; the decoder makes network calls with no timeout
# of its own, so each decode runs in a worker thread that the collector can give up on.
GOOGLE_NEWS_DECODE_TIMEOUT_SECONDS = 20
_google_news_decoder_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gnews-decode")
JSON_LD_PATTERN = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL
)
# Only nodes describing the story itself; breadcrumbs, organisations and "related" widgets
# carry images that belong to other pages.
ARTICLE_TYPE_PATTERN = re.compile(r"Article|Posting", re.IGNORECASE)

# A story with no photo of its own may show another outlet's photo of the same story. The
# match is deliberately strict (most significant headline words shared, published close
# together) because two reports of different strikes in the same city share a lot of words,
# and a photograph of the wrong event is worse than none.
IMAGE_BORROW_MIN_SIMILARITY = 0.5
IMAGE_BORROW_MIN_SHARED_WORDS = 4
IMAGE_BORROW_WINDOW = timedelta(hours=48)
IMAGE_BORROW_LOOKBACK = timedelta(days=3)
# Searching other outlets' copies costs ~10s a story (a search, a decode and a page fetch),
# so each run looks up a bounded number of stories in parallel within a time budget.
SYNDICATED_COPY_MAX_STORIES = 20
SYNDICATED_COPY_WORKERS = 4
SYNDICATED_COPY_BUDGET_SECONDS = 150
# Wire copies keep appearing for hours after a story breaks, so a story whose search found
# no photo is searched again after this long, for as long as it is inside the lookback.
SYNDICATED_COPY_RETRY_AFTER = timedelta(hours=6)
# Stories stored before their page text was read: how many to fill in per run, and how far back.
ARTICLE_TEXT_BACKFILL_MAX_STORIES = 25
ARTICLE_TEXT_BACKFILL_LOOKBACK = timedelta(days=7)
ARTICLE_TEXT_MAX_FAILURES = 3
# A feed summary longer than this is the whole story, not a summary.
LONG_SUMMARY_CHARS = 600
HEADLINE_STOPWORDS = frozenset(
    "the and for with from into over after amid about against says said say its their his her "
    "this that than are was were has have had will would could new".split()
)

ATOM_NS = "http://www.w3.org/2005/Atom"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
DC_NS = "http://purl.org/dc/elements/1.1/"

# Whole-word patterns: plain substring checks tagged "affairs" as Air and "Poland" as Land.
CATEGORY_PATTERNS = {
    category: re.compile(r"\b(?:" + "|".join(terms) + r")\b")
    for category, terms in {
        "Air": [r"air ?forces?", r"aircraft", r"airmen", r"fighters?", r"jets?", r"bombers?", r"aerospace",
                r"f-\d+\w?", r"helicopters?", r"air defen[cs]e", r"airstrikes?", r"aviation"],
        "Naval": [r"nav(?:y|ies|al)", r"warships?", r"ships?", r"submarines?", r"maritime", r"fleets?",
                  r"frigates?", r"destroyers?", r"carriers?", r"coast guard", r"marines?"],
        "Land": [r"arm(?:y|ies)", r"soldiers?", r"troops", r"infantry", r"(?<!think )tanks?", r"artillery",
                 r"armou?red", r"howitzers?", r"rifles?", r"ground forces?", r"brigades?"],
        "Defense Technology": [r"missiles?", r"hypersonic", r"lasers?", r"directed[- ]energy", r"radars?",
                               r"artificial intelligence", r"a\.?i\.?", r"autonomous", r"weapons? systems?",
                               r"interceptors?", r"munitions?", r"prototypes?", r"sixth[- ]generation"],
        "Drones": [r"drones?", r"uavs?", r"uas", r"unmanned", r"uncrewed", r"loitering"],
        "Space": [r"space ?force", r"space command", r"satellites?", r"orbit(?:al)?", r"spacecraft",
                  r"space-based", r"anti-satellite"],
        "Cyber": [r"cyber\w*", r"hack(?:ers?|ing|ed)", r"ransomware", r"malware", r"data breach"],
        "Procurement": [r"procurement", r"contracts?", r"acquisitions?", r"budget", r"defen[cs]e industry",
                        r"shipyards?", r"manufactur\w+", r"orders? for", r"ordered", r"arms deals?"],
        "Military Exercises": [r"exercises?", r"drills?", r"war ?games?", r"joint training", r"maneuvers?"],
        "Geopolitics": [r"geopolitic\w*", r"diplomac\w*", r"diplomats?", r"summit", r"sanctions?", r"nato",
                        r"ceasefire", r"treaty", r"alliances?", r"tensions?", r"minister", r"talks"],
    }.items()
}


def _decode_google_news_url(article_url: str) -> str | None:
    """Return the publisher's own article URL behind a Google News link, or None."""
    future = _google_news_decoder_pool.submit(gnewsdecoder, article_url, interval=1)
    try:
        result = future.result(timeout=GOOGLE_NEWS_DECODE_TIMEOUT_SECONDS)
    except Exception:
        return None
    if not result.get("status"):
        return None
    decoded = result.get("decoded_url")
    if not decoded or urlparse(decoded).scheme not in ("http", "https"):
        return None
    if urlparse(decoded).netloc.endswith("news.google.com"):
        return None
    return decoded


def _decode_google_news_url_logged(article_url: str) -> str | None:
    decoded = _decode_google_news_url(article_url)
    if decoded is None:
        logger.warning("Could not decode Google News link %s; article page and image skipped", article_url)
    return decoded


def _json_ld_nodes(data):
    """Yield every object in a JSON-LD document, including nested @graph entries."""
    if isinstance(data, list):
        for item in data:
            yield from _json_ld_nodes(item)
    elif isinstance(data, dict):
        yield data
        yield from _json_ld_nodes(data.get("@graph"))


def _json_ld_image_urls(value) -> list[str]:
    """JSON-LD `image` may be a URL, an ImageObject, or a list of either."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return _json_ld_image_urls(value.get("url") or value.get("contentUrl"))
    if isinstance(value, list):
        return [url for entry in value for url in _json_ld_image_urls(entry)]
    return []


def _json_ld_article_images(html: str) -> list[str]:
    images: list[str] = []
    for block in JSON_LD_PATTERN.findall(html):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for node in _json_ld_nodes(data):
            node_types = node.get("@type")
            node_types = [node_types] if isinstance(node_types, str) else node_types or []
            if not any(isinstance(t, str) and ARTICLE_TYPE_PATTERN.search(t) for t in node_types):
                continue
            images.extend(_json_ld_image_urls(node.get("image")))
    return images


class SourceCollectorService:
    def __init__(self, db: Session):
        self.db = db
        self.article_repository = ArticleRepository(db)
        self.job_service = SourceCollectionJobService(db)
        # Publishers whose article pages refused us (401/403) during this collection.
        # Their remaining stories skip the page fetch, and for Google News links the
        # slow decode before it, since the answer won't change mid-run.
        self._blocked_hosts: set[str] = set()
        # Sites whose pages timed out during this collection. Some (a group of US local
        # papers that republish Reuters) never answer bots, and each try costs the full
        # timeout, so lookups among other outlets' copies skip them for the rest of the run.
        self._slow_hosts: set[str] = set()

    @staticmethod
    def _safe_text(element) -> str | None:
        if element is None:
            return None
        text = "".join(element.itertext())
        # Some feeds (e.g. Google News) put HTML inside the description.
        text = re.sub(r"<[^>]+>", " ", text)
        text = text.replace("&nbsp;", " ").replace("\xa0", " ")
        text = re.sub(r"\s+", " ", text).strip()
        return text or None

    @staticmethod
    def _parse_datetime(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _infer_categories(title: str, description: str | None) -> list[str]:
        headline = title.lower()
        text = f"{headline} {(description or '').lower()}"
        scores = {}
        for category, pattern in CATEGORY_PATTERNS.items():
            hits = len(pattern.findall(text)) + len(pattern.findall(headline))
            if hits:
                scores[category] = hits
        ranked = sorted(scores, key=lambda category: scores[category], reverse=True)
        return ranked[:3] or ["Geopolitics"]

    @staticmethod
    def _normalize_http_url(value: str | None, fallback_base_url: str | None = None) -> str | None:
        if not value:
            return None

        clean = value.strip()
        if not clean:
            return None

        if clean.startswith("//"):
            clean = f"https:{clean}"
        elif clean.startswith("/") and fallback_base_url:
            clean = urljoin(fallback_base_url, clean)

        if clean.startswith("http://") or clean.startswith("https://"):
            parsed = urlparse(clean)
            normalized = parsed._replace(fragment="").geturl()
            return ArticleRepository.normalize_url(normalized)
        return None

    @staticmethod
    def _extract_link(entry, fallback_url: str | None = None) -> str | None:
        candidates: list[str] = []

        for tag in ["link", "guid"]:
            value = entry.findtext(tag)
            if value:
                candidates.append(value)

        for elem in entry.iter():
            if elem.tag.endswith("link") and elem.attrib.get("href"):
                candidates.append(elem.attrib.get("href"))

        for candidate in candidates:
            normalized = SourceCollectorService._normalize_http_url(candidate, fallback_base_url=fallback_url)
            if normalized:
                return normalized

        if not candidates and fallback_url:
            return SourceCollectorService._normalize_http_url(fallback_url)
        return None

    @staticmethod
    def _extract_image_url(entry, fallback_base_url: str | None = None) -> str | None:
        candidates: list[str] = []

        enclosure = entry.find("enclosure")
        if enclosure is not None and enclosure.attrib.get("url"):
            candidates.append(enclosure.attrib["url"])

        for tag in ["media:content", "media:thumbnail", "thumbnail", "image", "image_url"]:
            for elem in entry.iter():
                if elem.tag.rsplit("}", 1)[-1] == tag:
                    value = elem.attrib.get("url") or elem.attrib.get("href") or elem.text
                    if value:
                        candidates.append(value)

        for elem in entry.iter():
            if elem.tag.endswith("content") and elem.attrib.get("url"):
                candidates.append(elem.attrib["url"])
            if elem.tag.endswith("thumbnail") and elem.attrib.get("url"):
                candidates.append(elem.attrib["url"])

        for candidate in candidates:
            usable = SourceCollectorService._usable_image_url(candidate, fallback_base_url)
            if usable:
                return usable

        # WordPress feeds (USNI News) carry the story's photos only in content:encoded, the
        # full article HTML; reading just the description left those stories photo-less.
        combined_html = "".join([
            entry.findtext('description') or '',
            entry.findtext('summary') or '',
            entry.findtext('content') or '',
            entry.findtext(f'{{{CONTENT_NS}}}encoded') or '',
            entry.findtext(f'{{{ATOM_NS}}}content') or '',
        ])
        # Every <img> is screened (tiny sizes, icons, site furniture), not just the first:
        # article HTML often opens with an avatar or a tracking pixel.
        return SourceCollectorService._extract_image_from_html(combined_html, fallback_base_url, include_inline=True)

    @staticmethod
    def _usable_image_url(candidate: str | None, fallback_base_url: str | None = None) -> str | None:
        """Normalize a candidate image URL, or return None if it is not worth storing."""
        if not candidate:
            return None
        # Page metadata is HTML, so a URL read from it still has its &amp; entities.
        cleaned = unescape(candidate).strip()
        if not cleaned:
            return None

        if cleaned.startswith("//"):
            cleaned = f"https:{cleaned}"
        elif cleaned.startswith("/") and fallback_base_url:
            cleaned = urljoin(fallback_base_url, cleaned)
        # Browsers block plain http images on the https site, which previously showed up
        # as a mysteriously missing picture rather than as a collection failure.
        if cleaned.startswith("http://"):
            cleaned = "https://" + cleaned[len("http://"):]
        if not cleaned.startswith("https://"):
            return None

        if JUNK_IMAGE_PATTERN.search(cleaned):
            return None
        # A bare site root is a broken feed image (Army Recognition's <img src> is the
        # homepage), never a picture.
        if urlparse(cleaned).path in ("", "/"):
            return None

        match = _URL_DIMENSIONS.search(cleaned)
        if match:
            dimensions = [int(group) for group in match.groups() if group]
            if dimensions and min(dimensions) < IMAGE_MIN_EDGE:
                return None
        return cleaned

    @staticmethod
    def _extract_image_from_html(
        html: str | None,
        fallback_base_url: str | None = None,
        include_inline: bool = True,
    ) -> str | None:
        """Return the article's own lead image from its page.

        Metadata (og/twitter/JSON-LD) describes the article itself. The bare <img> scan
        only guesses at it, so callers that have a feed image can skip it with
        include_inline=False and fall back to it only when nothing else exists.
        """
        if not html:
            return None

        patterns = [
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image["\']',
        ]

        for pattern in patterns:
            for match in re.finditer(pattern, html, flags=re.IGNORECASE | re.DOTALL):
                usable = SourceCollectorService._usable_image_url(match.group(1), fallback_base_url)
                if usable:
                    return usable

        for image in _json_ld_article_images(html):
            usable = SourceCollectorService._usable_image_url(image, fallback_base_url)
            if usable:
                return usable

        if not include_inline:
            return None

        for match in re.finditer(r"<img\b[^>]*>", html, flags=re.IGNORECASE | re.DOTALL):
            tag = match.group(0)
            src = re.search(r'\ssrc=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
            if not src:
                continue
            # Tracking pixels and flag/icon images declare their tiny size in the tag.
            declared = [int(size) for size in re.findall(r'\s(?:width|height)=["\']?(\d+)(?![\d%])', tag, flags=re.IGNORECASE)]
            if declared and min(declared) < IMAGE_MIN_EDGE:
                continue
            # The bare <img> scan matches site furniture as readily as article art, so
            # every candidate goes through the junk screen.
            usable = SourceCollectorService._usable_image_url(src.group(1), fallback_base_url)
            if usable:
                return usable
        return None

    def _fetch_article_html(self, article_url: str | None, publisher_url: str | None = None) -> str | None:
        """Fetch a story's page. `publisher_url` is the outlet a Google News item names."""
        if not article_url:
            return None
        if any(urlparse(url).hostname in self._blocked_hosts for url in (article_url, publisher_url) if url):
            return None

        # Google News links are redirect pages whose og:image is Google's own logo, so
        # fetch the publisher's article they point to instead.
        if urlparse(article_url).netloc.endswith("news.google.com"):
            article_url = _decode_google_news_url_logged(article_url)
            if not article_url:
                return None

        try:
            req = request.Request(
                article_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; MilitaryDefenseNewsBot/1.0)",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
                method="GET",
            )
            with open_public_url(req, timeout=15) as response:
                content_type = response.headers.get_content_type()
                if content_type != "text/html" and "xml" not in content_type:
                    logger.info("Article page %s returned %s; no page image checked", article_url, content_type)
                    return None
                # The lead image lives near the top of the page, so a cut-off page is still useful.
                return response.read(MAX_PAGE_BYTES).decode("utf-8", errors="ignore")
        except Exception as exc:
            if isinstance(exc, HTTPError) and exc.code in (401, 403):
                blocked = {urlparse(article_url).hostname}
                if publisher_url:
                    blocked.add(urlparse(publisher_url).hostname)
                self._blocked_hosts |= blocked - {None}
                logger.warning("%s refused article page %s (HTTP %s); skipping its other pages this run",
                               urlparse(article_url).hostname, article_url, exc.code)
                return None
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                self._slow_hosts |= {urlparse(article_url).hostname, urlparse(publisher_url or "").hostname} - {None, ""}
            # Non-fatal: the story is still stored, just without the page's own image.
            logger.warning("Could not fetch article page %s: %s", article_url, exc)
            return None

    def _gave_up_on(self, host: str | None) -> bool:
        """Whether a site refused or timed out on an earlier page fetch this run."""
        return bool(host) and (host in self._blocked_hosts or host in self._slow_hosts)

    def _best_article_image(self, article_url: str, item: dict, source: Source, html: str | None = None) -> str | None:
        """Pick the image shown for a story: the article's own lead image first.

        Feed thumbnails are often a section or category graphic shared across many
        stories, so they only win when the article page offers nothing usable.
        `html` is the article page when the caller has already fetched it.
        """
        if html is None:
            html = self._fetch_article_html(article_url, item.get("publisher_url"))
        base = source.website_url
        return (
            self._extract_image_from_html(html, fallback_base_url=base or article_url, include_inline=False)
            or item.get("image_url")
            or self._extract_image_from_html(html, fallback_base_url=base or article_url, include_inline=True)
        )

    def refresh_article_images(self, limit: int = 200) -> int:
        """Re-resolve images for stored articles whose picture came from the feed.

        Articles collected before the article page was preferred keep the feed
        thumbnail. Returns how many rows changed.
        """
        candidates = (
            self.db.query(Article)
            .filter(Article.original_url.isnot(None))
            .order_by(Article.published_at.desc().nullslast())
            .limit(limit)
            .all()
        )
        changed = 0
        for article in candidates:
            source = self.db.query(Source).filter(Source.id == article.source_id).first()
            html = self._fetch_article_html(article.original_url)
            new_image = self._extract_image_from_html(
                html,
                fallback_base_url=(source.website_url if source else None) or article.original_url,
                include_inline=False,
            )
            if new_image and new_image != article.image_url:
                article.image_url = new_image
                changed += 1
        self.db.commit()
        return changed

    @staticmethod
    def _headline_words(title: str) -> set[str]:
        return {
            word for word in re.findall(r"\w+", title.casefold())
            if len(word) > 2 and word not in HEADLINE_STOPWORDS
        }

    def borrow_missing_images(self) -> int:
        """Give recent photo-less stories the photo from another outlet's report of the same story.

        Reuters (via Google News) blocks page fetches, so its stories never get a photo of their
        own. Runs after each collection so a match can come from either side arriving later.
        Returns how many stories received a photo.
        """
        now = datetime.now(timezone.utc)
        targets = (
            self.db.query(Article)
            .filter(Article.image_url.is_(None))
            .filter(Article.published_at >= now - IMAGE_BORROW_LOOKBACK)
            .all()
        )
        if not targets:
            return 0

        # Only stories with their own photo lend one, so a borrowed photo is never passed on.
        # Only the columns matching needs: a full row carries the story's text, and this
        # runs after every source's collection.
        donors = (
            self.db.query(Article)
            .options(load_only(Article.id, Article.source_id, Article.title, Article.image_url, Article.published_at))
            .filter(Article.image_url.isnot(None))
            .filter(Article.image_credit.is_(None))
            .filter(Article.published_at >= now - IMAGE_BORROW_LOOKBACK - IMAGE_BORROW_WINDOW)
            .all()
        )
        donor_words = [(donor, self._headline_words(donor.title)) for donor in donors]
        source_names = {source_id: name for source_id, name in self.db.query(Source.id, Source.name)}

        changed = 0
        for target in targets:
            words = self._headline_words(target.title)
            best, best_similarity = None, 0.0
            for donor, other in donor_words:
                if donor.source_id == target.source_id:
                    continue
                if abs(donor.published_at - target.published_at) > IMAGE_BORROW_WINDOW:
                    continue
                shared = len(words & other)
                if shared < IMAGE_BORROW_MIN_SHARED_WORDS:
                    continue
                similarity = shared / len(words | other)
                if similarity >= IMAGE_BORROW_MIN_SIMILARITY and similarity > best_similarity:
                    best, best_similarity = donor, similarity
            if best is not None:
                target.image_url = best.image_url
                target.image_credit = source_names.get(best.source_id)
                changed += 1

        if changed:
            self.db.commit()
        return changed

    def fill_missing_article_text(self, source: Source) -> int:
        """Read the opening paragraphs for this source's recent stories stored without any.

        Covers stories collected before page text was read. A page that was read is not
        tried again (text_lookup_at). A page that could not be fetched is retried next run,
        and after a few such failures the site is left alone for this run. Stories from a
        site that refuses us are left to borrow_from_syndicated_copies. Returns how many
        stories received text.
        """
        now = datetime.now(timezone.utc)
        targets = (
            self.db.query(Article)
            .filter(Article.source_id == source.id)
            .filter(Article.content_excerpt.is_(None))
            .filter(Article.text_lookup_at.is_(None))
            .filter(Article.published_at >= now - ARTICLE_TEXT_BACKFILL_LOOKBACK)
            .filter(Article.relevance_score >= settings.relevance_threshold)
            .order_by(Article.published_at.desc())
            .limit(ARTICLE_TEXT_BACKFILL_MAX_STORIES)
            .all()
        )
        changed = failures = 0
        for article in targets:
            html = self._fetch_article_html(article.original_url, source.website_url)
            if html is None and self._site_refuses(source):
                # Left for borrow_from_syndicated_copies, which reads another outlet's copy.
                continue
            if html is None and urlparse(article.original_url).hostname in self._blocked_hosts:
                # Another site that refused us (an aggregator's publisher): give up on it.
                article.text_lookup_at = now
                continue
            if html is None:
                failures += 1
                if failures >= ARTICLE_TEXT_MAX_FAILURES:
                    break
                continue
            article.text_lookup_at = now
            body = article_text_from_page(html)
            if not body:
                continue
            article.content_excerpt = body
            # The whole story was stored as its summary (see LONG_SUMMARY_CHARS).
            if article.summary and len(article.summary) > LONG_SUMMARY_CHARS:
                article.summary = article.description = split_paragraphs(body)[0]
            changed += 1
        self.db.commit()
        return changed

    def _site_refuses(self, source: Source) -> bool:
        """Whether this source's site refused our page fetches during this run."""
        return urlparse(source.website_url or "").hostname in self._blocked_hosts

    def borrow_from_syndicated_copies(self, source: Source) -> int:
        """Fill this source's recent stories from another outlet's copy of the same story.

        Photo-less stories get the copy's photo. When the source's own site refuses page
        fetches (Reuters), stories without text also get the copy's opening paragraphs;
        for every other site, fill_missing_article_text reads the story's own page.
        Each story is searched once for each; stories the time budget doesn't reach are
        left unmarked and tried on the next run. Returns how many stories received something.
        """
        now = datetime.now(timezone.utc)
        retry_before = now - SYNDICATED_COPY_RETRY_AFTER
        needs_photo = and_(
            Article.image_url.is_(None),
            or_(Article.image_lookup_at.is_(None), Article.image_lookup_at < retry_before),
            Article.published_at >= now - IMAGE_BORROW_LOOKBACK,
        )
        needs_text = and_(
            Article.content_excerpt.is_(None),
            Article.text_lookup_at.is_(None),
            Article.published_at >= now - ARTICLE_TEXT_BACKFILL_LOOKBACK,
        )
        targets = (
            self.db.query(Article)
            .filter(Article.source_id == source.id)
            .filter(or_(needs_photo, needs_text) if self._site_refuses(source) else needs_photo)
            # Only stories that will be shown are worth the search.
            .filter(Article.relevance_score >= settings.relevance_threshold)
            # Never-searched stories first, so retries don't crowd out new ones.
            .order_by(Article.image_lookup_at.isnot(None), Article.published_at.desc())
            .limit(SYNDICATED_COPY_MAX_STORIES)
            .all()
        )
        if not targets:
            return 0

        refused = self._site_refuses(source)
        wants = {
            article.id: (
                article.image_url is None
                and (article.image_lookup_at is None or article.image_lookup_at < retry_before)
                and article.published_at >= now - IMAGE_BORROW_LOOKBACK,
                refused and article.content_excerpt is None and article.text_lookup_at is None,
            )
            for article in targets
        }
        publisher_host = urlparse(source.website_url or "").hostname
        pool = ThreadPoolExecutor(max_workers=SYNDICATED_COPY_WORKERS, thread_name_prefix="syndicated-copy")
        futures = {
            pool.submit(find_syndicated_copy, self, article.title, publisher_host, *wants[article.id]): article
            for article in targets
        }
        changed = 0
        try:
            for future in as_completed(futures, timeout=SYNDICATED_COPY_BUDGET_SECONDS):
                article = futures[future]
                want_image, want_text = wants[article.id]
                try:
                    found = future.result()
                except SyndicatedSearchFailed:
                    # The search itself failed (Google throttles servers now and then), so
                    # nothing was learned about the story: leave it to the next run.
                    continue
                except Exception:
                    logger.exception("Syndicated copy lookup crashed for article %s", article.id)
                    found = None
                if want_image:
                    article.image_lookup_at = now
                if want_text:
                    article.text_lookup_at = now
                if found is None:
                    continue
                if want_image and found.image_url:
                    article.image_url, article.image_credit = found.image_url, found.image_credit
                if want_text and found.text:
                    article.content_excerpt, article.text_credit = found.text, found.text_credit
                changed += 1
        except FuturesTimeoutError:
            logger.info("Source %s: syndicated copy lookups hit the time budget; the rest wait for the next run", source.id)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        self.db.commit()
        return changed

    @staticmethod
    def _count_feed_entries(root: ElementTree.Element) -> int:
        return sum(1 for item in root.iter() if item.tag.rsplit("}", 1)[-1] in ("item", "entry"))

    def _find_feed_items(self, root: ElementTree.Element, fallback_base_url: str | None = None) -> list[dict]:
        items = []
        item_tags = ["item", "entry"]
        for item in root.iter():
            if item.tag.rsplit("}", 1)[-1] not in item_tags:
                continue

            title = None
            title_tag = item.find("title")
            if title_tag is None:
                title_tag = item.find("{http://www.w3.org/2005/Atom}title")
            if title_tag is None:
                for elem in item.iter():
                    if elem.tag.rsplit("}", 1)[-1] == "title":
                        title_tag = elem
                        break
            if title_tag is not None:
                title = self._safe_text(title_tag)
            # Aggregators (Google News) append " - Reuters" to every headline. Without the
            # suffix the headline matches the same wire story republished by another outlet.
            source_node = item.find("source")
            publisher = self._safe_text(source_node)
            publisher_url = source_node.attrib.get("url") if source_node is not None else None
            if title and publisher and title.endswith(f" - {publisher}"):
                title = title[: -len(f" - {publisher}")].rstrip()

            link = self._extract_link(item, fallback_url=fallback_base_url)
            image_url = self._extract_image_url(item, fallback_base_url=fallback_base_url)

            summary = None
            summary_html = None
            for name in ["description", "summary", "content"]:
                node = item.find(name)
                if node is None:
                    node = item.find(f"{{http://www.w3.org/2005/Atom}}{name}")
                if node is not None:
                    summary = self._safe_text(node)
                    summary_html = "".join(node.itertext())
                    break

            published = None
            for name in ["pubDate", "published", "updated", "created_at"]:
                node = item.find(name)
                if node is None:
                    node = item.find(f"{{http://www.w3.org/2005/Atom}}{name}")
                if node is not None:
                    published = self._safe_text(node)
                    break

            if not title or not link:
                continue

            body_node = item.find(f"{{{CONTENT_NS}}}encoded")
            if body_node is None:
                body_node = item.find(f"{{{ATOM_NS}}}content")
            body = body_text_from_html("".join(body_node.itertext())) if body_node is not None else None
            summary = clean_summary(summary)
            # Some feeds (Army Recognition) put the whole story in the description. Keep its
            # paragraphs as the body and its opening paragraph as the summary.
            if not body and summary and len(summary) > LONG_SUMMARY_CHARS:
                body = body_text_from_html(summary_html)
                if body:
                    summary = split_paragraphs(body)[0]
            if not summary and body:
                summary = split_paragraphs(body)[0]

            author_node = item.find(f"{{{DC_NS}}}creator")
            if author_node is None:
                author_node = item.find("author")
            if author_node is None:
                author_node = item.find(f"{{{ATOM_NS}}}author/{{{ATOM_NS}}}name")
            author = clean_author(self._safe_text(author_node))

            items.append({
                "title": title,
                "link": link,
                "summary": summary,
                "published": published,
                "image_url": image_url,
                "body": body,
                "author": author,
                "publisher": publisher,
                "publisher_url": publisher_url,
            })
        return items

    def _upsert_job_run(self, source_id: int, status: str, articles_found: int = 0, articles_created: int = 0, error: str | None = None) -> None:
        source = self.db.query(Source).filter(Source.id == source_id).first()
        job = self.job_service.get_by_source_id(source_id)
        if job is None:
            job = self.job_service.create(
                source_id,
                SourceCollectionJobCreate(
                    is_enabled=True,
                    interval_minutes=(source.collection_frequency if source else None) or 360,
                    next_run_at=None,
                ),
            )

        self.db.add(
            JobRun(
                source_collection_job_id=job.id,
                status=status,
                articles_found=articles_found,
                articles_created=articles_created,
                articles_updated=0,
                error_message=error,
                started_at=datetime.now(timezone.utc),
                completed_at=datetime.now(timezone.utc),
            )
        )
        self.db.commit()

        # Update collection job timestamps and scheduling
        self.job_service.repository.update(
            job,
            last_run_at=datetime.now(timezone.utc),
            last_success_at=datetime.now(timezone.utc) if status == "SUCCESS" else job.last_success_at,
            last_failure_at=datetime.now(timezone.utc) if status == "FAILED" else job.last_failure_at,
            last_error=error,
            next_run_at=datetime.now(timezone.utc) + timedelta(minutes=job.interval_minutes or 360),
        )

        # Also update the Source model's health timestamps so source-level health is easy to query
        try:
            if source:
                now = datetime.now(timezone.utc)
                if status == "SUCCESS":
                    source.last_success_at = now
                    source.last_failure_at = None
                elif status == "FAILED":
                    source.last_failure_at = now
                # leave other statuses unchanged
                self.db.commit()

            if status == "FAILED" and source is not None:
                alert_source_failure(
                    source.name,
                    error or "Source collection failed without a detailed error.",
                    source_id=source.id,
                    source_url=source.website_url or source.feed_url,
                )
        except Exception:
            # Never let health-update failures block ingestion paths
            self.db.rollback()
            return

    def collect_source(self, source_id: int) -> CollectionRunResponse:
        source = self.db.query(Source).filter(Source.id == source_id).first()
        if source is None:
            raise ValueError("Source not found")

        if not source.is_active:
            raise ValueError("Source is inactive and cannot be collected")

        if not source.feed_url:
            raise ValueError("Source feed URL is not configured")

        req = request.Request(
            source.feed_url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; MilitaryDefenseNewsBot/1.0)",
                "Accept": "application/rss+xml, application/xml, text/xml, */*"
            },
            method="GET",
        )

        try:
            with open_public_url(req, timeout=20) as response:
                payload = read_limited(response, MAX_FEED_BYTES)
        except Exception as exc:  # pragma: no cover - network failure path
            error = f"Failed to fetch source feed: {exc}"
            self._upsert_job_run(source_id, "FAILED", error=error)
            raise RuntimeError(error) from exc

        try:
            root = ElementTree.fromstring(payload)
        except ElementTree.ParseError as exc:
            self._upsert_job_run(source_id, "FAILED", error=f"Invalid XML feed: {exc}")
            raise RuntimeError(f"Invalid XML feed: {exc}") from exc

        items = self._find_feed_items(root, fallback_base_url=source.website_url)
        entries = self._count_feed_entries(root)
        skipped = entries - len(items)
        created = 0
        # Items the nightly cleanup would delete are not stored: otherwise a story still
        # listed in its feed would be re-collected after every cleanup and shown again.
        retention_cutoff = current_cutoff(self.db)
        expired = 0
        for item in items:
            link = item["link"]
            title = item["title"]
            if retention_cutoff is not None:
                published = self._parse_datetime(item.get("published"))
                if published is not None and published < retention_cutoff:
                    expired += 1
                    continue
            # Every item is stored with a score; the read endpoints decide what to show.
            # Keeping the low scorers means the display threshold can be retuned without
            # re-collecting feeds that have already moved on.
            relevance = score_defense_relevance(title, item.get("summary"), item.get("body"))

            normalized_url = ArticleRepository.normalize_url(link)
            duplicate = self.article_repository.find_duplicate(
                source_id=source_id,
                title=title,
                original_url=normalized_url,
                canonical_url=None,
            )
            if duplicate is not None:
                # Replace a stored logo or tracking pixel, not just a missing picture;
                # older rows were populated before the junk screen existed. Articles that
                # already have a usable picture are left alone so each collection run does
                # not re-download every story page (see refresh_article_images for those).
                if (
                    not duplicate.image_url
                    or JUNK_IMAGE_PATTERN.search(duplicate.image_url)
                    or duplicate.image_url.startswith("http://")
                ):
                    image_url = self._best_article_image(link, item, source)
                    if image_url:
                        duplicate.image_url = image_url
                        # The same wire story from another outlet: its page supplied the photo.
                        duplicate.image_credit = source.name if duplicate.source_id != source.id else None
                if not duplicate.summary and item.get("summary"):
                    duplicate.summary = item.get("summary")
                if not duplicate.description and item.get("summary"):
                    duplicate.description = item.get("summary")
                if duplicate.published_at is None and item.get("published"):
                    duplicate.published_at = self._parse_datetime(item.get("published"))
                if not duplicate.content_excerpt and item.get("body"):
                    duplicate.content_excerpt = item.get("body")
                    # Stored before the feed's full description was split into body and summary.
                    if duplicate.summary and len(duplicate.summary) > LONG_SUMMARY_CHARS:
                        duplicate.summary = duplicate.description = item.get("summary")
                if not duplicate.author and item.get("author"):
                    duplicate.author = item.get("author")
                if duplicate.importance_score is None or duplicate.importance_score == 50:
                    duplicate.importance_score = score_importance(title, item.get("summary"))
                if duplicate.relevance_score is None:
                    duplicate.relevance_score = relevance
                self.db.commit()
                continue

            html = self._fetch_article_html(link, item.get("publisher_url"))
            image_url = self._best_article_image(link, item, source, html=html)
            # Feeds that send only a one-line summary: take the story's opening from its page.
            body = item.get("body") or article_text_from_page(html)
            article_data = ArticleCreate(
                source_id=source_id,
                title=title,
                original_url=normalized_url,
                canonical_url=normalized_url,
                description=item.get("summary"),
                summary=item.get("summary"),
                content_excerpt=body,
                author=item.get("author"),
                image_url=image_url,
                language=source.language,
                country_id=source.country_id,
                region_id=source.region_id,
                published_at=self._parse_datetime(item.get("published")),
                reliability_score=source.reliability_score,
                importance_score=score_importance(title, item.get("summary")),
                relevance_score=relevance,
                categories=self._infer_categories(title, item.get("summary")),
            )
            article = self.article_repository.create(article_data)
            # Its page was just read; fill_missing_article_text need not read it again.
            article.text_lookup_at = datetime.now(timezone.utc)
            # Flush so later items in this same feed (aggregators like Google News
            # often repeat a story across queries) are caught by find_duplicate,
            # which otherwise can't see uncommitted adds on this autoflush=False session.
            self.db.flush()
            created += 1

        try:
            borrowed = self.borrow_missing_images()
            if borrowed:
                logger.info("Source %s (%s): %d photo-less stories took a matching story's photo", source_id, source.name, borrowed)
        except Exception:
            # Never let photo matching fail a collection run that already stored its stories.
            logger.exception("Borrowing images failed after collecting source %s", source_id)
            self.db.rollback()

        try:
            filled = self.fill_missing_article_text(source)
            if filled:
                logger.info("Source %s (%s): %d older stories took their opening paragraphs from their pages", source_id, source.name, filled)
        except Exception:
            logger.exception("Filling article text failed after collecting source %s", source_id)
            self.db.rollback()

        try:
            syndicated = self.borrow_from_syndicated_copies(source)
            if syndicated:
                logger.info("Source %s (%s): %d stories took a photo or text from another outlet's copy", source_id, source.name, syndicated)
        except Exception:
            logger.exception("Syndicated copy lookup failed after collecting source %s", source_id)
            self.db.rollback()

        # The run still counts as a success (the feed was reachable and parsed), but an
        # empty or mostly-unusable feed is recorded as a warning so admins can see why
        # nothing new arrived instead of a green status with no explanation.
        warning = None
        if not entries:
            warning = "Feed parsed but contained no entries."
        elif not items:
            warning = f"Feed contained {entries} entries but none had a usable title and link."
        elif skipped:
            warning = f"Skipped {skipped} of {entries} feed entries with no usable title or link."
        if warning:
            logger.warning("Source %s (%s): %s", source_id, source.name, warning)
        logger.info(
            "Source %s (%s) collected: entries=%d usable=%d created=%d older_than_retention=%d",
            source_id, source.name, entries, len(items), created, expired,
        )

        self._upsert_job_run(source_id, "SUCCESS", articles_found=len(items), articles_created=created, error=warning)
        source.last_success_at = datetime.now(timezone.utc)
        source.last_failure_at = None
        self.db.commit()

        return CollectionRunResponse(
            source_id=source_id,
            articles_found=len(items),
            articles_created=created,
            status="SUCCESS",
            message=f"Processed {len(items)} feed items and created {created} articles." + (f" Warning: {warning}" if warning else ""),
            warning=warning,
        )
