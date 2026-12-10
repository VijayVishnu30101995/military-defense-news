from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


RUN_RUNNING = "running"
RUN_SUCCEEDED = "succeeded"
RUN_FAILED = "failed"
RUN_SKIPPED = "skipped"  # retention is off, or another cleanup held the lock
RUN_INTERRUPTED = "interrupted"  # the process stopped mid-run; the next run carries on


class RetentionRun(Base):
    """One execution of the nightly news cleanup, kept for the admin screen and for audits."""

    __tablename__ = "retention_runs"

    id: Mapped[int] = mapped_column(primary_key=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False)

    # "schedule" for the nightly job; tests and manual calls name themselves.
    trigger: Mapped[str] = mapped_column(String(20), nullable=False, default="schedule")

    # The setting as read when the run started; null when retention was off.
    retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Stories published before this moment were removed.
    cutoff: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    deleted_articles: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    batches: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
