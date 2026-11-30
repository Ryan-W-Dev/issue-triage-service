"""The job queue, kept in a Postgres table.

A separate broker (Redis, RabbitMQ) would be one more thing to run and to keep
consistent with the database. At this scale a table is enough, and a job is
queued in the same transaction that records the webhook.
"""

from datetime import timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from triage_service.config import Settings
from triage_service.models import Job, utcnow

TITLE_MAX = 300


def enqueue(
    session: Session, delivery_id: str, repo: str, issue_number: int, title: str, body: str
) -> tuple[Job, bool]:
    """Queue a job. Returns (job, created); created is False for a repeated delivery."""
    job = Job(
        delivery_id=delivery_id,
        repo=repo,
        issue_number=issue_number,
        issue_title=title[:TITLE_MAX],
        issue_body=body,
    )
    session.add(job)
    try:
        session.commit()
    except IntegrityError:
        # The unique constraint on delivery_id fired: GitHub sent this delivery before.
        # Letting the database decide is safe even if two copies arrive at the same
        # moment, which a "check first, then insert" in Python would not be.
        session.rollback()
        existing = session.scalar(select(Job).where(Job.delivery_id == delivery_id))
        return existing, False
    return job, True


def claim_next(session: Session, settings: Settings) -> Job | None:
    """Take the oldest job that is due and mark it running."""
    now = utcnow()
    stale = now - timedelta(seconds=settings.job_timeout_seconds)
    statement = (
        select(Job)
        .where(
            or_(
                and_(Job.status == "queued", Job.run_after <= now),
                # A worker that crashed mid-job leaves it "running" for ever. After the
                # timeout, treat it as abandoned.
                and_(Job.status == "running", Job.locked_at < stale),
            )
        )
        .order_by(Job.id)
        .limit(1)
        # FOR UPDATE locks the row until commit. SKIP LOCKED makes a second worker
        # skip a row the first one holds instead of waiting for it, so two workers
        # never take the same job. (SQLite, used in the tests, ignores the clause.)
        .with_for_update(skip_locked=True)
    )
    job = session.scalar(statement)
    if job is None:
        return None
    job.status = "running"
    job.attempts += 1
    job.locked_at = now
    # Commit now, before the slow triage call, so the row lock is held for
    # milliseconds and not for the length of a model request.
    session.commit()
    return job


def mark_done(session: Session, job: Job) -> None:
    job.status = "done"
    job.last_error = None
    job.finished_at = utcnow()


def mark_failed(session: Session, job: Job, error: str, settings: Settings) -> None:
    job.last_error = error[:2000]
    if job.attempts >= settings.max_attempts:
        job.status = "failed"
        job.finished_at = utcnow()
        return
    # Back off 30s, then 60s, then 120s, so a short outage is not hammered.
    job.status = "queued"
    job.run_after = utcnow() + timedelta(seconds=30 * 2 ** (job.attempts - 1))
