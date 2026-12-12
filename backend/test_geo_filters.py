"""The country and region filters: matched on the places a story names, not its source's.

The API tests write to the database DATABASE_URL points at. They use their own source and
viewer, and filter on that source, so real stories neither affect nor are affected.
"""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.geo_tags import in_country, in_region, story_places
from app.core.jwt import create_access_token
from app.core.reference_data import ensure_reference_data
from app.core.security import hash_password
from app.database import SessionLocal
from app.main import app
from app.models.article import Article
from app.models.country import Country
from app.models.region import Region
from app.models.source import Source
from app.models.user import ROLE_VIEWER, User
from app.repositories.article import ArticleRepository


def _countries(text, source_country=None, source_region=None):
    return set(story_places(text, source_country, source_region)[0])


def _regions(text, source_country=None, source_region=None):
    return set(story_places(text, source_country, source_region)[1])


# --- what a story names ---------------------------------------------------------------

@pytest.mark.parametrize(
    "text, countries",
    [
        ("India test-fires Agni missile", {"India"}),
        ("Pakistan Navy commissions new frigate", {"Pakistan"}),
        ("PLA Navy carrier group sails past Okinawa", {"China"}),
        ("U.S. Army orders more Stryker vehicles", {"United States"}),
        ("US and UK sign AUKUS submarine deal", {"United States", "United Kingdom"}),
        ("IDF strikes targets in Gaza", {"Israel"}),
        ("Kremlin says talks with Paris stalled", {"Russia", "France"}),
        ("JMSDF destroyer visits Manila", {"Japan"}),
        ("Royal Navy frigate shadows Russian ship", {"United Kingdom", "Russia"}),
    ],
)
def test_countries_named_in_a_story(text, countries) -> None:
    assert _countries(text) == countries


@pytest.mark.parametrize(
    "text",
    [
        "Let us know what you think",          # lower-case "us" is not the US
        "Pla-za guard drill held downtown",     # nor "pla" the PLA
        "Navy patrols the Indian Ocean",        # the Indian Ocean is not India
        "Latin American air forces meet",       # nor are Latin Americans Americans
        "South China Sea standoff continues",   # China via the sea, but no other country
    ],
)
def test_lookalikes_are_not_mistaken_for_countries(text) -> None:
    assert _countries(text) <= {"China"}


@pytest.mark.parametrize(
    "text, regions",
    [
        ("Houthi missiles target Riyadh", {"Middle East"}),
        ("Germany orders more Patriot batteries", {"Europe"}),
        ("Bangladesh Army receives new tanks", {"Asia", "South Asia"}),
        ("Taiwan tracks Chinese warships", {"Asia", "Indo-Pacific"}),
        ("Australia buys more Tomahawks", {"Indo-Pacific"}),
        ("Canada joins NORAD upgrade", {"North America"}),
        ("India and Pakistan trade fire", {"Asia", "South Asia"}),
        ("Israel intercepts drone", {"Middle East"}),
    ],
)
def test_regions_named_in_a_story(text, regions) -> None:
    assert _regions(text) == regions


def test_a_story_naming_no_place_takes_its_sources_country_and_region() -> None:
    text = "Navy's top admiral says drone boats are the hard part"
    assert _countries(text, "United States", "North America") == {"United States"}
    assert _regions(text, "United States", "North America") == {"North America"}


def test_a_story_naming_a_place_ignores_its_source() -> None:
    # A British broadcaster's story about Ukraine is not about the UK.
    assert _countries("Car bomb in Kyiv kills Ukrainian officers", "United Kingdom", "Europe") == set()
    assert _regions("Car bomb in Kyiv kills Ukrainian officers", "United Kingdom", "Europe") == {"Europe"}
    # Nor is its story about Eritrea, which is outside every listed region.
    assert _countries("Eritreans flee military call-up", "United Kingdom", "Europe") == set()
    assert _regions("Eritreans flee military call-up", "United Kingdom", "Europe") == set()


def test_global_is_stories_about_no_listed_country_or_region() -> None:
    somalia = story_places("Somali military helicopter crash kills 13", "Global", "Global")
    assert in_country("Global", somalia[0], "") and in_region("Global", somalia[1], "")
    india = story_places("India test-fires Agni missile", "Global", "Global")
    assert not in_country("Global", india[0], "") and not in_region("Global", india[1], "")
    # A source filed under Global gives an unplaced story no country.
    unplaced = story_places("New interceptor fits into 70mm rocket pods", "Global", "Global")
    assert unplaced == (frozenset(), frozenset())


def test_a_country_without_terms_matches_by_name() -> None:
    assert in_country("Brazil", frozenset(), "Brazil buys Gripen fighters")
    assert not in_country("Brazil", frozenset(), "Peru buys F-16s")


# --- the API --------------------------------------------------------------------------

@pytest.fixture
def stories():
    """A US-filed source with one story per case, and a viewer to read them."""
    db = SessionLocal()
    ensure_reference_data(db)
    countries = {c.name: c.id for c in db.query(Country)}
    regions = {r.name: r.id for r in db.query(Region)}
    source = Source(
        name=f"Geo Filter Test Source {uuid4().hex[:10]}", website_url="https://example.com",
        feed_url="https://example.com/rss.xml", source_type="rss", is_active=True,
        country_id=countries["United States"], region_id=regions["North America"],
    )
    viewer = User(email=f"geo-viewer-{uuid4().hex[:8]}@example.com", password_hash=hash_password("x" * 12),
                  display_name="Viewer", role=ROLE_VIEWER, is_active=True)
    db.add_all([source, viewer])
    db.flush()
    titles = {
        "india": "India inducts new Rafale squadron",
        "pakistan": "Pakistan Air Force tests JF-17 with new missile",
        "houthi": "Houthi drones target shipping in the Red Sea",
        "unplaced": "Navy's top admiral says drone boats are the hard part",
        "somalia": "Somali military helicopter crash kills 13",
    }
    ids = {}
    for key, title in titles.items():
        # Every story carries the source's country and region, as the collector stores them.
        row = Article(
            source_id=source.id, title=title, normalized_title=ArticleRepository.normalize_title(title),
            original_url=f"https://example.com/{uuid4().hex}", relevance_score=80,
            country_id=source.country_id, region_id=source.region_id,
        )
        db.add(row)
        db.flush()
        ids[row.id] = key
    db.commit()

    client = TestClient(app)
    client.headers["Authorization"] = f"Bearer {create_access_token(str(viewer.id))}"

    def matching(**filters) -> set[str]:
        params = {"source_id": source.id, "page_size": 100, **filters}
        response = client.get("/api/v1/articles", params=params)
        assert response.status_code == 200, response.text
        selection = client.get("/api/v1/articles/selection", params=params)
        assert selection.status_code == 200, selection.text
        found = {ids[item["id"]] for item in response.json()["items"]}
        # "Select all" must pick exactly what the list shows.
        assert {ids[item["id"]] for item in selection.json()["items"]} == found
        return found

    try:
        yield matching, countries, regions
    finally:
        db.rollback()
        db.query(Article).filter(Article.source_id == source.id).delete()
        db.query(Source).filter(Source.id == source.id).delete()
        db.query(User).filter(User.id == viewer.id).delete()
        db.commit()
        db.close()


def test_country_filter_matches_the_country_a_story_names(stories) -> None:
    matching, countries, _ = stories
    assert matching(country_id=countries["India"]) == {"india"}
    assert matching(country_id=countries["Pakistan"]) == {"pakistan"}
    # Only the story that names no place falls back to the source's country.
    assert matching(country_id=countries["United States"]) == {"unplaced"}
    assert matching(country_id=countries["Global"]) == {"houthi", "somalia"}
    assert matching(country_id=countries["Japan"]) == set()


def test_region_filter_matches_the_region_a_story_names(stories) -> None:
    matching, _, regions = stories
    assert matching(region_id=regions["South Asia"]) == {"india", "pakistan"}
    assert matching(region_id=regions["Asia"]) == {"india", "pakistan"}
    assert matching(region_id=regions["Middle East"]) == {"houthi"}
    assert matching(region_id=regions["North America"]) == {"unplaced"}
    assert matching(region_id=regions["Global"]) == {"somalia"}


def test_country_and_region_filters_combine(stories) -> None:
    matching, countries, regions = stories
    assert matching(country_id=countries["India"], region_id=regions["South Asia"]) == {"india"}
    assert matching(country_id=countries["India"], region_id=regions["Middle East"]) == set()


def test_unknown_country_or_region_matches_nothing(stories) -> None:
    matching, _, _ = stories
    assert matching(country_id=999999) == set()
    assert matching(region_id=999999) == set()


def test_no_filter_still_returns_everything(stories) -> None:
    matching, _, _ = stories
    assert matching() == {"india", "pakistan", "houthi", "unplaced", "somalia"}
