"""News retention: the admin-set retention period and the nightly cleanup that applies it.

A story expires when it was *published* before the start of the day `retention_days`
ago, in NEWS_TIMEZONE. Whole days are kept, so nothing inside the period is ever removed:
with 7 days, a run on 20 March removes stories published before 00:00 on 13 March.
Stories with no publication date are never removed, because their age is unknown.

Retention is off until an admin saves a period, so deploying this deletes nothing.
Saving a period only stores it; the next scheduled run reads it and does the work.

Deleting a story removes its category links, related-story links, brief entries and
watchlist matches through the database's ON DELETE CASCADE foreign keys. Briefs dated
before the cutoff that are left with no stories are removed too.
"""
from __future__ import annotations

import logging
import threading
import time as time_module
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, engine
from app.models.article import Article
from app.models.newsletter import Newsletter
from app.models.newsletter_article import NewsletterArticle
from app.models.retention_run import (
    RUN_FAILED,
    RUN_INTERRUPTED,
    RUN_RUNNING,
    RUN_SKIPPED,
    RUN_SUCCEEDED,
    RetentionRun,
)
from app.models.system_setting import SystemSetting

logger = logging.getLogger(__name__)

SETTING_KEY = "news_retention_days"
SETTING_DESCRIPTION = "Days of news to keep; older stories are deleted by the nightly cleanup. Empty means keep all."
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 365
PRESET_DAYS = (7, 10, 15, 30, 60, 90)

# Arbitrary, but must stay unique among advisory locks this database sees. Held for the
# whole run, so two app instances (e.g. old and new during a deploy) never clean at once.
ADVISORY_LOCK_KEY = 74_201_001

# Guards against a second run inside this process, before the database is even asked.
_process_lock = threading.Lock()


class RetentionValidationError(ValueError):
    pass


def validate_retention_days(days: int | None) -> int | None:
    if days is None:
        return None
    if isinstance(days, bool) or not isinstance(days, int):
        raise RetentionValidationError("The retention period must be a whole number of days.")
    if not MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS:
        raise RetentionValidationError(
            f"The retention period must be between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS} days."
        )
    return days


def _setting_row(db: Session) -> SystemSetting | None:
    return db.query(SystemSetting).filter(SystemSetting.key == SETTING_KEY).first()


def get_retention_days(db: Session) -> int | None:
    """The saved period, or None when retention is off. A corrupt value counts as off."""
    row = _setting_row(db)
    if row is None or row.value in (None, ""):
        return None
    try:
        return validate_retention_days(int(row.value))
    except (TypeError, ValueError):
        logger.error("Ignoring invalid %s setting %r; retention is treated as off", SETTING_KEY, row.value)
        return None


def get_setting_updated_at(db: Session) -> datetime | None:
    row = _setting_row(db)
    return row.updated_at if row is not None else None


def set_retention_days(db: Session, days: int | None) -> int | None:
    """Validate and store the period. Deletes nothing: the next scheduled run applies it."""
    days = validate_retention_days(days)
    row = _setting_row(db)
    if row is None:
        row = SystemSetting(key=SETTING_KEY, description=SETTING_DESCRIPTION)
        db.add(row)
    row.value = None if days is None else str(days)
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    logger.info("News retention period set to %s", f"{days} days" if days else "off (keep all news)")
    return days


def retention_cutoff(days: int, now: datetime | None = None) -> datetime:
    """Start of the day `days` ago in NEWS_TIMEZONE; stories published before it expire."""
    tz = ZoneInfo(settings.news_timezone)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    return datetime.combine(today - timedelta(days=days), time.min, tzinfo=tz)


def current_cutoff(db: Session, now: datetime | None = None) -> datetime | None:
    days = get_retention_days(db)
    return retention_cutoff(days, now) if days is not None else None


def count_expired(db: Session, cutoff: datetime) -> int:
    return db.query(func.count(Article.id)).filter(Article.published_at < cutoff).scalar() or 0


def purge_articles_published_before(
    db: Session,
    cutoff: datetime,
    *,
    batch_size: int | None = None,
    pause_seconds: float | None = None,
    on_batch=None,
) -> tuple[int, int]:
    """Delete stories published before `cutoff`, oldest first, one committed batch at a time.

    Small batches keep each transaction short, so readers and the collector are never
    blocked for long; the pause between batches leaves the database room for them. Every
    batch is committed on its own, so if a run fails part-way the next one simply carries on.
    Returns (stories deleted, batches).
    """
    batch_size = batch_size or settings.retention_batch_size
    pause_seconds = settings.retention_batch_pause_seconds if pause_seconds is None else pause_seconds
    deleted_total = 0
    batches = 0
    while True:
        ids = [
            article_id
            for (article_id,) in db.query(Article.id)
            .filter(Article.published_at < cutoff)
            .order_by(Article.published_at.asc(), Article.id.asc())
            .limit(batch_size)
        ]
        if not ids:
            break
        deleted = db.query(Article).filter(Article.id.in_(ids)).delete(synchronize_session=False)
        deleted_total += deleted
        batches += 1
        if on_batch is not None:
            on_batch(deleted_total, batches)
        db.commit()
        if len(ids) < batch_size:
            break
        if pause_seconds:
            time_module.sleep(pause_seconds)
    return deleted_total, batches


def purge_empty_briefs_before(db: Session, cutoff: datetime) -> int:
    """Remove briefs dated before the cutoff whose stories have all been deleted."""
    has_stories = select(NewsletterArticle.newsletter_id).where(NewsletterArticle.newsletter_id == Newsletter.id).exists()
    deleted = (
        db.query(Newsletter)
        .filter(Newsletter.newsletter_date < cutoff.date(), ~has_stories)
        .delete(synchronize_session=False)
    )
    db.commit()
    return deleted


@contextmanager
def _database_lock():
    """Yield True if this run holds the cluster-wide cleanup lock, False if another run does."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    # A dedicated autocommit connection: the session commits per batch and may switch
    # connections, but a session-level advisory lock belongs to one connection. If the
    # process dies, Postgres drops the connection and the lock with it.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        acquired = bool(conn.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK_KEY))).scalar())
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK_KEY)))


def _record_skip(db: Session, trigger: str, message: str, days: int | None = None) -> dict:
    now = datetime.now(timezone.utc)
    db.add(RetentionRun(status=RUN_SKIPPED, trigger=trigger, retention_days=days, message=message,
                        started_at=now, finished_at=now, duration_ms=0))
    db.commit()
    logger.info("News cleanup skipped: %s", message)
    return {"status": RUN_SKIPPED, "message": message}


def run_retention_cleanup(trigger: str = "schedule", now: datetime | None = None) -> dict:
    """The nightly job. Safe to call at any time: it never runs twice at once and never raises."""
    if not _process_lock.acquire(blocking=False):
        logger.info("News cleanup skipped: a cleanup is already running in this process")
        return {"status": RUN_SKIPPED, "message": "A cleanup is already running."}
    try:
        with _database_lock() as acquired, SessionLocal() as db:
            if not acquired:
                return _record_skip(db, trigger, "Another cleanup was already running.")
            # Holding the lock means no other run is live, so any "running" row was cut off.
            db.query(RetentionRun).filter(RetentionRun.status == RUN_RUNNING).update(
                {RetentionRun.status: RUN_INTERRUPTED, RetentionRun.finished_at: datetime.now(timezone.utc)},
                synchronize_session=False,
            )
            db.commit()
            return _run_locked(db, trigger, now)
    except Exception as exc:  # the lock or the run log itself failed (e.g. database unreachable)
        logger.exception("News cleanup could not run")
        return {"status": RUN_FAILED, "message": str(exc)}
    finally:
        _process_lock.release()


def _run_locked(db: Session, trigger: str, now: datetime | None) -> dict:
    # Read at run time, so the latest saved value always applies.
    days = get_retention_days(db)
    if days is None:
        return _record_skip(db, trigger, "Retention is off; all news is kept.")

    cutoff = retention_cutoff(days, now)
    started = time_module.monotonic()
    run = RetentionRun(status=RUN_RUNNING, trigger=trigger, retention_days=days, cutoff=cutoff, attempts=0)
    db.add(run)
    db.commit()
    logger.info("News cleanup started: removing stories published before %s (%d-day retention)", cutoff.isoformat(), days)

    def progress(total: int, batches: int) -> None:
        # Saved with each batch's commit, so the admin screen shows a live count.
        run.deleted_articles = base_deleted + total
        run.batches = base_batches + batches

    max_attempts = max(1, settings.retention_max_attempts)
    error: Exception | None = None
    briefs = 0
    for attempt in range(1, max_attempts + 1):
        run.attempts = attempt
        base_deleted, base_batches = run.deleted_articles, run.batches
        db.commit()
        try:
            purge_articles_published_before(db, cutoff, on_batch=progress)
            briefs = purge_empty_briefs_before(db, cutoff)
            error = None
            break
        except Exception as exc:
            error = exc
            db.rollback()
            logger.exception("News cleanup attempt %d of %d failed", attempt, max_attempts)
            if attempt < max_attempts:
                time_module.sleep(settings.retention_retry_delay_seconds)

    run.finished_at = datetime.now(timezone.utc)
    run.duration_ms = int((time_module.monotonic() - started) * 1000)
    if error is None:
        run.status = RUN_SUCCEEDED
        run.message = f"Removed {briefs} empty brief(s)." if briefs else None
        logger.info(
            "News cleanup finished: %d stories deleted in %d batches, %d empty briefs removed, %.1fs",
            run.deleted_articles, run.batches, briefs, run.duration_ms / 1000,
        )
    else:
        run.status = RUN_FAILED
        run.message = f"{type(error).__name__}: {error}"[:2000]
        logger.error(
            "News cleanup failed after %d attempts; %d stories were deleted before the failure. "
            "The next run carries on from there.",
            run.attempts, run.deleted_articles,
        )
    db.commit()
    return {
        "status": run.status,
        "retention_days": days,
        "cutoff": cutoff.isoformat(),
        "deleted_articles": run.deleted_articles,
        "batches": run.batches,
        "attempts": run.attempts,
        "duration_ms": run.duration_ms,
        "message": run.message,
    }


def recent_runs(db: Session, limit: int = 10) -> list[RetentionRun]:
    return db.query(RetentionRun).order_by(RetentionRun.started_at.desc(), RetentionRun.id.desc()).limit(limit).all()


def run_nightly_cleanup() -> None:
    """Scheduler entry point."""
    run_retention_cleanup(trigger="schedule")

