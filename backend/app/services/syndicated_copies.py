"""Photos and text for stories whose own publisher blocks page fetches, from outlets that
republished them.

Reuters licenses its wire stories, usually with the photo, to outlets such as Yahoo News and
The Straits Times. A Google News search for the exact headline finds those copies. The search
also returns unrelated stories, so a copy is only used when its headline is nearly identical:
a photograph or report of the wrong event is worse than none.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib import request
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

from app.services.feed_text import article_text_from_page, looks_english
from app.services.safe_fetch import MAX_FEED_BYTES, open_public_url, read_limited

if TYPE_CHECKING:
    from app.services.collector import SourceCollectorService

logger = logging.getLogger(__name__)

SEARCH_URL = "https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
MIN_HEADLINE_SIMILARITY = 0.8
# Short headlines match unrelated stories too easily to trust.
MIN_HEADLINE_WORDS = 4
# Copies whose page was read, and page fetches in all (dead or slow sites included).
MAX_COPIES_TRIED = 3
MAX_FETCHES = 6
# Outlets whose pages never carry the story's own photo or report: social posts, market-data
# sites that use one stock illustration for every story, and Reuters' watermarked licensing previews.
SKIPPED_OUTLETS = (
    "x.com", "twitter.com", "facebook.com", "instagram.com", "threads.com", "threads.net",
    "youtube.com", "linkedin.com", "reddit.com", "tiktok.com",
    "tradingview.com", "investing.com", "euronext.com", "marketscreener.com",
    "reutersconnect.com",
    # Sites that drop every automated request (McClatchy's local papers, US News). They
    # carry many Reuters copies, and each try cost a 15-second timeout that used up the
    # run's lookup budget before outlets that do answer were reached.
    "usnews.com", "newsobserver.com", "sacbee.com", "kentucky.com", "charlotteobserver.com",
    "heraldonline.com", "idahostatesman.com", "islandpacket.com", "tri-cityherald.com",
    "sanluisobispo.com", "thenewstribune.com", "kansascity.com", "bnd.com", "ledger-enquirer.com",
    "miamiherald.com", "star-telegram.com", "fresnobee.com", "modbee.com", "thestate.com",
    "macon.com", "bradenton.com", "kansas.com", "theolympian.com", "bellinghamherald.com",
    "sunherald.com", "centredaily.com", "myrtlebeachonline.com", "mercedsunstar.com",
)


def _is_outlet(host: str, domains) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


class SyndicatedSearchFailed(Exception):
    """The search for copies could not be run, so nothing is known about the story."""


@dataclass
class SyndicatedCopy:
    """What other outlets' copies supplied; each part names the outlet it came from."""

    image_url: str | None = None
    image_credit: str | None = None
    text: str | None = None
    text_credit: str | None = None


def find_syndicated_copy(
    collector: SourceCollectorService,
    title: str,
    publisher_host: str | None,
    want_image: bool = True,
    want_text: bool = False,
) -> SyndicatedCopy | None:
    """Look for another outlet's copy of the story and take what was asked for from it.

    Returns None when no copy supplied anything, and raises SyndicatedSearchFailed when
    the search itself failed, which says nothing about whether copies exist.
    """
    words = collector._headline_words(title)
    if len(words) < MIN_HEADLINE_WORDS or not (want_image or want_text):
        return None

    own_domain = (publisher_host or "").removeprefix("www.")
    query = f'"{title}"' + (f" -site:{own_domain}" if own_domain else "")
    try:
        search = request.Request(
            SEARCH_URL.format(query=quote(query)),
            headers={"User-Agent": "Mozilla/5.0 (compatible; MilitaryDefenseNewsBot/1.0)"},
        )
        with open_public_url(search, timeout=15) as response:
            copies = collector._find_feed_items(ElementTree.fromstring(read_limited(response, MAX_FEED_BYTES)))
    except Exception as exc:
        logger.warning("Searching for copies of %r failed: %s", title, exc)
        raise SyndicatedSearchFailed(str(exc)) from exc

    skipped = SKIPPED_OUTLETS + ((own_domain,) if own_domain else ())
    found = SyndicatedCopy()
    tried = fetches = 0
    hosts_seen: set[str] = set()
    for copy in copies:
        outlet_url = copy.get("publisher_url")
        host = urlparse(outlet_url or "").hostname
        if not host or _is_outlet(host, skipped):
            continue
        # One try per outlet (it often lists the story twice), and none for an outlet
        # that refused or timed out earlier in the run: each costs up to a full timeout.
        if host in hosts_seen or collector._gave_up_on(host):
            continue
        other = collector._headline_words(copy["title"])
        if len(words & other) / len(words | other) < MIN_HEADLINE_SIMILARITY:
            continue

        hosts_seen.add(host)
        fetches += 1
        html = collector._fetch_article_html(copy["link"], outlet_url)
        if html is None:
            if fetches == MAX_FETCHES:
                break
            continue
        tried += 1
        outlet = copy.get("publisher") or host
        if want_image and not found.image_url:
            image = collector._extract_image_from_html(html, fallback_base_url=outlet_url, include_inline=False)
            if image:
                found.image_url, found.image_credit = image, outlet
        if want_text and not found.text:
            text = article_text_from_page(html)
            # The search is in English, but outlets abroad also republish translations.
            if text and looks_english(text):
                found.text, found.text_credit = text, outlet
        if (found.image_url or not want_image) and (found.text or not want_text):
            break
        if tried == MAX_COPIES_TRIED or fetches == MAX_FETCHES:
            break
    return found if (found.image_url or found.text) else None
