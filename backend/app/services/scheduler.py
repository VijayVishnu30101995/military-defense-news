import logging
from datetime import datetime, timezone
from urllib import request

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func

from app.config import settings
from app.database import SessionLocal
from app.models.source import Source
from app.models.source_collection_job import SourceCollectionJob
from app.services.collection_run import collection_lock
from app.services.collector import SourceCollectorService
from app.services.memory import release_memory
from app.services.retention import run_nightly_cleanup
from app.services.watchlists import DAILY_DIGEST_HOUR, run_daily_digest, run_watchlist_pass


logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler()
RETENTION_JOB_ID = "news-retention-cleanup"


def next_retention_run_at() -> datetime | None:
    job = scheduler.get_job(RETENTION_JOB_ID) if scheduler.running else None
    return job.next_run_time if job is not None else None


def ensure_collection_jobs(db) -> None:
    """Give every active source with a feed a collection job so the scheduler picks it up.

    Seeded and newly added sources start without one; next_run_at=None makes them due at once.
    """
    missing = (
        db.query(Source)
        .outerjoin(SourceCollectionJob, SourceCollectionJob.source_id == Source.id)
        .filter(SourceCollectionJob.id.is_(None))
        .filter(Source.is_active.is_(True))
        .filter(Source.feed_url.isnot(None))
        .all()
    )
    for source in missing:
        db.add(
            SourceCollectionJob(
                source_id=source.id,
                is_enabled=True,
                interval_minutes=source.collection_frequency or 360,
                next_run_at=None,
            )
        )
    if missing:
        db.commit()


def run_due_collection_jobs() -> None:
    # A manual "Collect latest news" run is already fetching feeds; collecting the same
    # sources alongside it would race the duplicate check. The next tick picks up anything due.
    if not collection_lock.acquire(blocking=False):
        logger.info("Skipping scheduled collection: a manual collection run is in progress")
        return
    try:
        _run_due_collection_jobs()
    finally:
        collection_lock.release()
        release_memory()


def _run_due_collection_jobs() -> None:
    with SessionLocal() as db:
        ensure_collection_jobs(db)
        now = datetime.now(timezone.utc)
        due_jobs = (
            db.query(SourceCollectionJob)
            .join(Source, Source.id == SourceCollectionJob.source_id)
            .filter(SourceCollectionJob.is_enabled.is_(True))
            .filter(Source.is_active.is_(True))
            .filter(
                (SourceCollectionJob.next_run_at.is_(None))
                | (SourceCollectionJob.next_run_at <= now)
            )
            .all()
        )

        for job in due_jobs:
            source = db.query(Source).filter(Source.id == job.source_id).first()
            if source is None or not source.feed_url or not source.is_active:
                continue
            try:
                SourceCollectorService(db).collect_source(job.source_id)
            except Exception:
                # Feed fetch/parse failures are already recorded on the job run; this catches
                # anything unexpected so it is at least visible in the logs.
                logger.exception("Scheduled collection crashed for source %s (%s)", source.id, source.name)
                db.rollback()


def run_watchlist_alerts() -> None:
    """Match newly collected stories to watchlists and send instant alerts.

    Skipped while a collection is running, so stories are matched once their text is in;
    the next tick catches up.
    """
    if not collection_lock.acquire(blocking=False):
        return
    try:
        with SessionLocal() as db:
            run_watchlist_pass(db)
    except Exception:
        logger.exception("Watchlist alert pass failed")
    finally:
        collection_lock.release()


def run_watchlist_daily_digest() -> None:
    # Waits for a running collection rather than skipping: a digest missed is a day late.
    with collection_lock:
        try:
            with SessionLocal() as db:
                run_daily_digest(db)
        except Exception:
            logger.exception("Watchlist daily digest failed")


def keep_alive_url() -> str | None:
    base = settings.keep_alive_url or settings.render_external_url
    return f"{base.rstrip('/')}/health" if base else None


def ping_self() -> None:
    """Request this app's own public /health, so a host that sleeps when idle sees traffic.

    /health does not touch the database, so this keeps the web service up without keeping
    a scale-to-zero database awake.
    """
    url = keep_alive_url()
    if not url:
        return
    try:
        req = request.Request(url, headers={"User-Agent": "defense-brief-keep-alive"})
        with request.urlopen(req, timeout=30) as response:
            response.read(256)
    except Exception as exc:
        logger.warning("Keep-alive request to %s failed: %s", url, exc)


def start_collection_scheduler() -> None:
    if scheduler.running:
        return

    scheduler.add_job(
        run_due_collection_jobs,
        trigger="interval",
        minutes=settings.scheduler_interval_minutes,
        id="source-collection-scheduler",
        replace_existing=True,
    )

    scheduler.add_job(
        run_watchlist_alerts,
        trigger="interval",
        minutes=settings.scheduler_interval_minutes,
        id="watchlist-alerts",
        replace_existing=True,
    )
    scheduler.add_job(
        run_watchlist_daily_digest,
        trigger="cron",
        hour=DAILY_DIGEST_HOUR,
        timezone=settings.news_timezone,
        id="watchlist-daily-digest",
        replace_existing=True,
    )

    # Health alert job: runs at configurable interval and sends aggregated alerts when threshold exceeded
    try:
        from app.services.alerts import notify_health_summary
        from datetime import datetime, timezone

        def _compute_health_summary() -> list[dict]:
            with SessionLocal() as db:
                now = datetime.now(timezone.utc)
                sources = db.query(Source).all()
                results = []
                for s in sources:
                    if not s.is_active:
                        status = "paused"
                    elif s.last_success_at is None:
                        status = "critical"
                    else:
                        delta_minutes = (now - s.last_success_at).total_seconds() / 60.0
                        if delta_minutes > (s.collection_frequency * 6):
                            status = "critical"
                        elif delta_minutes > (s.collection_frequency * 2):
                            status = "warning"
                        else:
                            status = "ok"
                    results.append(
                        {
                            "source_id": s.id,
                            "name": s.name,
                            "status": status,
                            "last_success_at": s.last_success_at,
                            "last_failure_at": s.last_failure_at,
                            "collection_frequency": s.collection_frequency,
                        }
                    )
                return results

        def run_health_alert_check() -> dict:
            """Compute health summary and send aggregated alert if threshold exceeded.

            Returns a dict with counts and whether an email was sent.
            """
            results = _compute_health_summary()
            critical = [r for r in results if r["status"] == "critical"]
            threshold = int(getattr(settings, "alert_critical_threshold", 3) or 3)
            sent = False
            if len(critical) >= threshold:
                sent = notify_health_summary(results)
            return {"critical_count": len(critical), "threshold": threshold, "sent": bool(sent), "total_sources": len(results)}

        # schedule background job calling run_health_alert_check
        scheduler.add_job(
            run_health_alert_check,
            trigger="interval",
            minutes=getattr(settings, "alert_check_interval_minutes", 60),
            id="source-health-alerts",
            replace_existing=True,
        )
    except Exception:
        # If config is unavailable for any reason, skip scheduling health alerts
        pass

    scheduler.add_job(
        run_nightly_cleanup,
        trigger="cron",
        hour=settings.retention_cleanup_hour,
        minute=settings.retention_cleanup_minute,
        timezone=settings.news_timezone,
        id=RETENTION_JOB_ID,
        replace_existing=True,
        # If the app was busy or restarting at the scheduled minute, still run within 6 hours.
        misfire_grace_time=6 * 60 * 60,
        coalesce=True,
        max_instances=1,
    )

    if keep_alive_url():
        scheduler.add_job(
            ping_self,
            trigger="interval",
            minutes=settings.keep_alive_interval_minutes,
            id="keep-alive",
            replace_existing=True,
        )

    scheduler.start()

# expose helper for manual triggering
def run_health_alert_check() -> dict:
    """Run a single health check & alert evaluation (used by manual API)."""
    try:
        from app.config import settings
        from app.services.alerts import notify_health_summary
        from datetime import datetime, timezone

        with SessionLocal() as db:
            now = datetime.now(timezone.utc)
            sources = db.query(Source).all()
            results = []
            for s in sources:
                if not s.is_active:
                    status = "paused"
                elif s.last_success_at is None:
                    status = "critical"
                else:
                    delta_minutes = (now - s.last_success_at).total_seconds() / 60.0
                    if delta_minutes > (s.collection_frequency * 6):
                        status = "critical"
                    elif delta_minutes > (s.collection_frequency * 2):
                        status = "warning"
                    else:
                        status = "ok"
                results.append(
                    {
                        "source_id": s.id,
                        "name": s.name,
                        "status": status,
                        "last_success_at": s.last_success_at,
                        "last_failure_at": s.last_failure_at,
                        "collection_frequency": s.collection_frequency,
                    }
                )

            critical = [r for r in results if r["status"] == "critical"]
            threshold = int(getattr(settings, "alert_critical_threshold", 3) or 3)
            sent = False
            if len(critical) >= threshold:
                sent = notify_health_summary(results)

            return {"critical_count": len(critical), "threshold": threshold, "sent": bool(sent), "total_sources": len(results)}
    except Exception as exc:
        return {"error": str(exc)}


def stop_collection_scheduler() -> None:
    if not scheduler.running:
        return

    scheduler.shutdown(wait=False)
