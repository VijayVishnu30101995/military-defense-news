from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.dependencies import require_admin
from app.config import settings
from app.database import get_db
from app.models.article import Article
from app.models.retention_run import RetentionRun
from app.services import retention
from app.services.scheduler import next_retention_run_at

router = APIRouter(
    prefix="/settings",
    tags=["Settings"],
    dependencies=[Depends(require_admin)],
)


class RetentionUpdate(BaseModel):
    # null turns retention off (keep all news). Strict: "7" or 7.5 are rejected, not coerced.
    retention_days: StrictInt | None = Field(
        default=None,
        ge=retention.MIN_RETENTION_DAYS,
        le=retention.MAX_RETENTION_DAYS,
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _run_payload(run: RetentionRun) -> dict:
    return {
        "id": run.id,
        "status": run.status,
        "trigger": run.trigger,
        "retention_days": run.retention_days,
        "cutoff": _iso(run.cutoff),
        "deleted_articles": run.deleted_articles,
        "batches": run.batches,
        "attempts": run.attempts,
        "message": run.message,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_ms": run.duration_ms,
    }


def _retention_status(db: Session) -> dict:
    days = retention.get_retention_days(db)
    next_run = next_retention_run_at()
    # What the next scheduled run would remove, judged by the date it will run on.
    next_cutoff = retention.retention_cutoff(days, next_run) if days is not None else None
    return {
        "retention_days": days,
        "enabled": days is not None,
        "min_days": retention.MIN_RETENTION_DAYS,
        "max_days": retention.MAX_RETENTION_DAYS,
        "presets": list(retention.PRESET_DAYS),
        "updated_at": _iso(retention.get_setting_updated_at(db)),
        "cleanup_time": f"{settings.retention_cleanup_hour:02d}:{settings.retention_cleanup_minute:02d}",
        "timezone": settings.news_timezone,
        "next_run_at": _iso(next_run),
        "next_cutoff": _iso(next_cutoff),
        "expired_count": retention.count_expired(db, next_cutoff) if next_cutoff is not None else 0,
        "undated_count": db.query(func.count(Article.id)).filter(Article.published_at.is_(None)).scalar() or 0,
        "recent_runs": [_run_payload(run) for run in retention.recent_runs(db)],
    }


@router.get("/retention")
def get_retention(db: Session = Depends(get_db)) -> dict:
    return _retention_status(db)


@router.put("/retention")
def update_retention(payload: RetentionUpdate, db: Session = Depends(get_db)) -> dict:
    """Store the period. Nothing is deleted now; the next nightly cleanup applies it."""
    try:
        retention.set_retention_days(db, payload.retention_days)
    except retention.RetentionValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return _retention_status(db)
