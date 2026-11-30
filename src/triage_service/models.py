"""Database tables.

Three tables: api_keys (who may call the API), jobs (the queue) and decisions
(the result of each triage run, plus the human review).
"""

from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Double, ForeignKey, Index, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The name is recorded as the reviewer when this key approves or rejects a decision.
    name: Mapped[str] = mapped_column(String(100), unique=True)
    # Only the SHA-256 hash is stored. The key itself is shown once, at creation.
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Job(Base):
    __tablename__ = "jobs"
    # The worker looks for the oldest job that is due, so index what it filters on.
    __table_args__ = (Index("ix_jobs_status_run_after", "status", "run_after"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # GitHub's X-GitHub-Delivery id. Unique, so a redelivered webhook is not queued twice.
    delivery_id: Mapped[str] = mapped_column(String(100), unique=True)
    repo: Mapped[str] = mapped_column(String(200))
    issue_number: Mapped[int]
    # Copied from the webhook payload so the queue is readable without calling GitHub.
    issue_title: Mapped[str] = mapped_column(String(300))
    issue_body: Mapped[str] = mapped_column(Text, default="")
    # queued -> running -> done, or back to queued on a failure, or failed for good.
    status: Mapped[str] = mapped_column(String(20), default="queued")
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    # Not picked up before this time. Pushed into the future to back off after a failure.
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (Index("ix_decisions_status_created_at", "status", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # One decision per job. The unique constraint makes a repeated job run harmless.
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), unique=True)
    repo: Mapped[str] = mapped_column(String(200))
    issue_number: Mapped[int]
    issue_title: Mapped[str] = mapped_column(String(300))

    category: Mapped[str] = mapped_column(String(20))
    priority: Mapped[str] = mapped_column(String(20))
    duplicate_of: Mapped[int | None]
    summary: Mapped[str] = mapped_column(Text)
    # What the triage run wants to do on GitHub: [{"type": "labels", ...}, {"type": "comment", ...}].
    # Nothing here has been written to GitHub until the decision is approved.
    actions: Mapped[list] = mapped_column(JSON, default=list)
    # Which runner produced this ("stub" or a model name), and what it cost.
    source: Mapped[str] = mapped_column(String(50))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    # The type is spelled out because SQLAlchemy 2.0 and 2.1 pick different column
    # types for a bare `float`, and the migration must match on both.
    cost_usd: Mapped[float | None] = mapped_column(Double)

    # pending -> approved or rejected. A reviewed decision cannot be reviewed again.
    status: Mapped[str] = mapped_column(String(20), default="pending")
    reviewed_by: Mapped[str | None] = mapped_column(String(100))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_note: Mapped[str | None] = mapped_column(Text)
    # Set when the actions were written to GitHub after approval.
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
