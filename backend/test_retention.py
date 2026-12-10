"""News retention: the admin setting, the nightly cleanup, and the collector's age check.

These tests write to the database DATABASE_URL points at. Their stories are dated in
2000-2001, and cleanups are run with cutoffs in that range, so real stories are untouched.
"""
from datetime import date, datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import settings
from app.core.jwt import create_access_token
from app.core.security import hash_password
from app.database import SessionLocal, engine
from app.main import app
from app.models.article import Article
from app.models.article_category import ArticleCategory
from app.models.category import Category
from app.models.newsletter import Newsletter
from app.models.newsletter_article import NewsletterArticle
from app.models.retention_run import RetentionRun
from app.models.source import Source
from app.models.system_setting import SystemSetting
from app.models.user import ROLE_VIEWER, User
from app.repositories.article import ArticleRepository
from app.services import retention
from app.services.collector import SourceCollectorService

UTC = timezone.utc


@pytest.fixture(autouse=True)
def fast_cleanup(monkeypatch):
    monkeypatch.setattr(settings, "retention_batch_pause_seconds", 0)
    monkeypatch.setattr(settings, "retention_retry_delay_seconds", 0)


@pytest.fixture
def saved_setting():
    """Restore the real retention setting after the test, whatever the test stored."""
    db = SessionLocal()
    row = db.query(SystemSetting).filter(SystemSetting.key == retention.SETTING_KEY).first()
    original = (row.value,) if row is not None else None
    try:
        yield
    finally:
        row = db.query(SystemSetting).filter(SystemSetting.key == retention.SETTING_KEY).first()
        if original is None and row is not None:
            db.delete(row)
        elif original is not None:
            row.value = original[0]
        db.commit()
        db.close()


@pytest.fixture
def source():
    db = SessionLocal()
    row = Source(
        name=f"Retention Test Source {uuid4().hex[:10]}", website_url="https://example.com",
        feed_url="https://example.com/rss.xml", source_type="rss", is_active=True,
    )
    db.add(row)
    db.commit()
    try:
        yield row.id
    finally:
        db.rollback()
        db.query(Source).filter(Source.id == row.id).delete()
        db.commit()
        db.close()


def _story(db, source_id: int, published_at: datetime | None) -> int:
    title = f"Navy frigate retention story {uuid4().hex}"
    row = Article(
        source_id=source_id, title=title, normalized_title=ArticleRepository.normalize_title(title),
        original_url=f"https://example.com/{uuid4().hex}", relevance_score=80, published_at=published_at,
    )
    db.add(row)
    db.flush()
    return row.id


def _exists(db, article_id: int) -> bool:
    return db.get(Article, article_id) is not None


def _admin_client() -> TestClient:
    db = SessionLocal()
    admin = db.query(User).filter(User.email == settings.admin_email).first() or db.get(User, 1)
    db.close()
    client = TestClient(app)
    client.headers["Authorization"] = f"Bearer {create_access_token(str(admin.id))}"
    return client


# --- cutoff ---------------------------------------------------------------------------

def test_cutoff_keeps_whole_days_in_the_news_timezone(monkeypatch) -> None:
    monkeypatch.setattr(settings, "news_timezone", "Asia/Kolkata")
    # 01:30 on 20 March in India is still 19 March in UTC; the day is India's.
    now = datetime(2026, 3, 19, 20, 0, tzinfo=UTC)
    cutoff = retention.retention_cutoff(7, now)
    assert cutoff.isoformat() == "2026-03-13T00:00:00+05:30"


def test_validation_accepts_the_range_and_rejects_everything_else() -> None:
    assert retention.validate_retention_days(None) is None
    assert retention.validate_retention_days(1) == 1
    assert retention.validate_retention_days(365) == 365
    for bad in (0, -5, 366, 7.5, "7", True):
        with pytest.raises(retention.RetentionValidationError):
            retention.validate_retention_days(bad)


# --- batch deletion -------------------------------------------------------------------

def test_purge_deletes_only_older_stories_in_batches_and_cascades(source) -> None:
    db = SessionLocal()
    cutoff = datetime(2001, 1, 1, tzinfo=UTC)
    old = [_story(db, source, datetime(2000, 12, day, tzinfo=UTC)) for day in (1, 2, 3)]
    at_cutoff = _story(db, source, cutoff)
    newer = _story(db, source, datetime(2001, 6, 1, tzinfo=UTC))
    undated = _story(db, source, None)
    category = db.query(Category).first()
    db.add(ArticleCategory(article_id=old[0], category_id=category.id))
    db.add(ArticleCategory(article_id=newer, category_id=category.id))
    brief = Newsletter(newsletter_date=date(2000, 12, 3), title="Retention test brief", status="draft")
    db.add(brief)
    db.flush()
    brief_id = brief.id
    db.add(NewsletterArticle(newsletter_id=brief_id, article_id=old[1], position=0))
    db.commit()

    deleted, batches = retention.purge_articles_published_before(db, cutoff, batch_size=2, pause_seconds=0)

    assert deleted >= 3 and batches >= 2
    assert not any(_exists(db, article_id) for article_id in old)
    assert all(_exists(db, article_id) for article_id in (at_cutoff, newer, undated))
    # Related rows went with their story; the newer story's link is untouched.
    assert db.query(ArticleCategory).filter(ArticleCategory.article_id == old[0]).count() == 0
    assert db.query(ArticleCategory).filter(ArticleCategory.article_id == newer).count() == 1
    assert db.query(NewsletterArticle).filter(NewsletterArticle.newsletter_id == brief_id).count() == 0
    # The brief, now empty and dated before the cutoff, is removed by the brief sweep.
    assert retention.purge_empty_briefs_before(db, cutoff) >= 1
    db.expunge_all()
    assert db.get(Newsletter, brief_id) is None
    db.close()


# --- the nightly job ------------------------------------------------------------------

def test_cleanup_uses_the_saved_period_and_logs_the_run(source, saved_setting, monkeypatch) -> None:
    monkeypatch.setattr(settings, "news_timezone", "Asia/Kolkata")
    db = SessionLocal()
    retention.set_retention_days(db, 7)
    # On 8 January the cutoff is 00:00 IST on 1 January = 18:30 UTC on 31 December.
    expired = _story(db, source, datetime(2000, 12, 31, 18, 0, tzinfo=UTC))
    kept = _story(db, source, datetime(2000, 12, 31, 19, 0, tzinfo=UTC))
    db.commit()

    result = retention.run_retention_cleanup(trigger="test", now=datetime(2001, 1, 8, 12, 0, tzinfo=UTC))

    assert result["status"] == "succeeded", result
    assert result["retention_days"] == 7
    assert result["deleted_articles"] >= 1
    db.expire_all()
    assert not _exists(db, expired)
    assert _exists(db, kept)
    run = db.query(RetentionRun).filter(RetentionRun.trigger == "test").order_by(RetentionRun.id.desc()).first()
    assert run.status == "succeeded" and run.retention_days == 7 and run.attempts == 1
    assert run.finished_at is not None and run.duration_ms is not None
    db.query(RetentionRun).filter(RetentionRun.id == run.id).delete()
    db.commit()
    db.close()


def test_cleanup_does_nothing_while_retention_is_off(source, saved_setting) -> None:
    db = SessionLocal()
    retention.set_retention_days(db, None)
    ancient = _story(db, source, datetime(2000, 1, 1, tzinfo=UTC))
    db.commit()

    result = retention.run_retention_cleanup(trigger="test")

    assert result["status"] == "skipped"
    db.expire_all()
    assert _exists(db, ancient)
    db.query(RetentionRun).filter(RetentionRun.trigger == "test").delete()
    db.commit()
    db.close()


def test_a_second_cleanup_is_refused_while_one_runs(saved_setting) -> None:
    db = SessionLocal()
    retention.set_retention_days(db, 30)
    db.close()

    # Another run in this process.
    assert retention._process_lock.acquire(blocking=False)
    try:
        assert retention.run_retention_cleanup(trigger="test")["status"] == "skipped"
    finally:
        retention._process_lock.release()

    # Another app instance, holding the database lock.
    if engine.dialect.name == "postgresql":
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as other:
            assert other.execute(select(func.pg_try_advisory_lock(retention.ADVISORY_LOCK_KEY))).scalar()
            try:
                result = retention.run_retention_cleanup(trigger="test")
            finally:
                other.execute(select(func.pg_advisory_unlock(retention.ADVISORY_LOCK_KEY)))
        assert result == {"status": "skipped", "message": "Another cleanup was already running."}

    db = SessionLocal()
    db.query(RetentionRun).filter(RetentionRun.trigger == "test").delete()
    db.commit()
    db.close()


def test_a_failed_attempt_is_retried_and_a_final_failure_is_logged(source, saved_setting, monkeypatch) -> None:
    db = SessionLocal()
    retention.set_retention_days(db, 7)
    db.close()
    now = datetime(2001, 1, 8, 12, 0, tzinfo=UTC)
    real_purge = retention.purge_articles_published_before
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database went away")
        return real_purge(*args, **kwargs)

    monkeypatch.setattr(retention, "purge_articles_published_before", flaky)
    recovered = retention.run_retention_cleanup(trigger="test", now=now)
    assert recovered["status"] == "succeeded" and recovered["attempts"] == 2

    def broken(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(retention, "purge_articles_published_before", broken)
    monkeypatch.setattr(settings, "retention_max_attempts", 3)
    failed = retention.run_retention_cleanup(trigger="test", now=now)  # must not raise
    assert failed["status"] == "failed" and failed["attempts"] == 3
    assert "database went away" in failed["message"]

    db = SessionLocal()
    db.query(RetentionRun).filter(RetentionRun.trigger == "test").delete()
    db.commit()
    db.close()


def test_a_run_left_running_by_a_crash_is_marked_interrupted(saved_setting) -> None:
    db = SessionLocal()
    retention.set_retention_days(db, None)
    stale = RetentionRun(status="running", trigger="test", retention_days=7)
    db.add(stale)
    db.commit()

    retention.run_retention_cleanup(trigger="test")

    db.refresh(stale)
    assert stale.status == "interrupted"
    db.query(RetentionRun).filter(RetentionRun.trigger == "test").delete()
    db.commit()
    db.close()


# --- admin API ------------------------------------------------------------------------

def test_admin_can_read_and_save_the_period_without_deleting_anything(source, saved_setting) -> None:
    db = SessionLocal()
    ancient = _story(db, source, datetime(2000, 1, 1, tzinfo=UTC))
    db.commit()
    client = _admin_client()

    saved = client.put("/api/v1/settings/retention", json={"retention_days": 10})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["retention_days"] == 10 and body["enabled"] is True
    assert body["presets"] == [7, 10, 15, 30, 60, 90]
    assert body["expired_count"] >= 1  # the 2000 story is due at the next run...
    db.expire_all()
    assert _exists(db, ancient)  # ...but saving deleted nothing.

    assert client.get("/api/v1/settings/retention").json()["retention_days"] == 10
    off = client.put("/api/v1/settings/retention", json={"retention_days": None})
    assert off.status_code == 200 and off.json()["enabled"] is False
    db.close()


@pytest.mark.parametrize("bad", [0, 366, -1, "7", 7.5, "abc"])
def test_invalid_periods_are_rejected(bad, saved_setting) -> None:
    response = _admin_client().put("/api/v1/settings/retention", json={"retention_days": bad})
    assert response.status_code == 422


def test_viewers_cannot_change_the_period(saved_setting) -> None:
    db = SessionLocal()
    viewer = User(email=f"retention-viewer-{uuid4().hex[:8]}@example.com", password_hash=hash_password("x" * 12),
                  display_name="Viewer", role=ROLE_VIEWER, is_active=True)
    db.add(viewer)
    db.commit()
    try:
        client = TestClient(app)
        client.headers["Authorization"] = f"Bearer {create_access_token(str(viewer.id))}"
        assert client.get("/api/v1/settings/retention").status_code == 403
        assert client.put("/api/v1/settings/retention", json={"retention_days": 7}).status_code == 403
    finally:
        db.delete(viewer)
        db.commit()
        db.close()


# --- collector ------------------------------------------------------------------------

class _FakeFeedResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._payload


def test_collector_does_not_store_items_older_than_the_period(source, saved_setting, monkeypatch) -> None:
    import app.services.collector as collector_module

    tag = uuid4().hex[:10]
    recent = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S +0000")
    feed = f"""<rss><channel>
      <item><title>Navy frigate old story {tag}</title><link>https://example.com/old-{tag}</link>
        <pubDate>Mon, 01 Jan 2001 10:00:00 +0000</pubDate></item>
      <item><title>Navy frigate new story {tag}</title><link>https://example.com/new-{tag}</link>
        <pubDate>{recent}</pubDate></item>
    </channel></rss>"""
    monkeypatch.setattr(collector_module, "open_public_url", lambda *a, **k: _FakeFeedResponse(feed.encode()))
    for method in ("_fetch_article_html", "_best_article_image"):
        monkeypatch.setattr(SourceCollectorService, method, lambda *a, **k: None)
    for method in ("borrow_missing_images", "fill_missing_article_text", "borrow_from_syndicated_copies"):
        monkeypatch.setattr(SourceCollectorService, method, lambda *a, **k: 0)

    db = SessionLocal()
    retention.set_retention_days(db, 30)
    result = SourceCollectorService(db).collect_source(source)

    titles = [title for (title,) in db.query(Article.title).filter(Article.source_id == source)]
    assert result.articles_created == 1
    assert titles == [f"Navy frigate new story {tag}"]
    db.close()
