"""The worker: takes jobs off the queue, runs triage, stores the decision."""

import logging
import threading

from sqlalchemy.orm import Session, sessionmaker

from triage_service import jobs
from triage_service.config import Settings
from triage_service.models import Decision, Job
from triage_service.triage import Runner

logger = logging.getLogger(__name__)


def process_one(session_factory: sessionmaker[Session], runner: Runner, settings: Settings) -> bool:
    """Run one job if there is one. Returns False when the queue is empty."""
    with session_factory() as session:
        job = jobs.claim_next(session, settings)
        if job is None:
            return False
        log = {"job_id": job.id, "repo": job.repo, "issue_number": job.issue_number}
        logger.info("job started", extra={**log, "attempt": job.attempts})

        try:
            outcome = runner(job)
        except Exception as exc:  # noqa: BLE001 - deliberate, see below
            # Any failure (GitHub down, model error, a bug in a runner) is recorded on
            # the job and retried later. One bad job must not stop the worker.
            jobs.mark_failed(session, job, f"{type(exc).__name__}: {exc}", settings)
            session.commit()
            logger.warning("job failed", extra={**log, "status": job.status, "error": str(exc)})
            return True

        session.add(_decision_from(job, outcome))
        jobs.mark_done(session, job)
        # The decision and the job's "done" status are saved in one transaction: either
        # both are stored or neither is.
        session.commit()
        logger.info("job done", extra={**log, "category": outcome.category})
        return True


def _decision_from(job: Job, outcome) -> Decision:
    return Decision(
        job_id=job.id,
        repo=job.repo,
        issue_number=job.issue_number,
        issue_title=job.issue_title,
        category=outcome.category,
        priority=outcome.priority,
        duplicate_of=outcome.duplicate_of,
        summary=outcome.summary,
        actions=outcome.actions,
        source=outcome.source,
        input_tokens=outcome.input_tokens,
        output_tokens=outcome.output_tokens,
        cost_usd=outcome.cost_usd,
    )


def run_forever(
    session_factory: sessionmaker[Session],
    runner: Runner,
    settings: Settings,
    stop: threading.Event,
) -> None:
    logger.info("worker started", extra={"triage_mode": settings.triage_mode})
    while not stop.is_set():
        try:
            worked = process_one(session_factory, runner, settings)
        except Exception:
            # Most likely the database is unreachable. Log it and try again after the
            # usual pause instead of crashing the loop.
            logger.exception("worker loop error")
            worked = False
        if not worked:
            # Queue is empty: sleep, but wake at once when asked to stop.
            stop.wait(settings.worker_poll_seconds)
    logger.info("worker stopped")
