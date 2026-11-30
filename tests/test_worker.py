import os
import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from tests.conftest import make_job
from triage_service import jobs
from triage_service.models import Decision, Job, utcnow
from triage_service.triage import TriageOutcome, stub_runner
from triage_service.worker import process_one, run_forever


def failing_runner(job):
    raise RuntimeError("model unavailable")


def reload(session, job):
    session.expire_all()
    return session.get(Job, job.id)


def test_empty_queue_does_nothing(session_factory, settings):
    assert process_one(session_factory, stub_runner, settings) is False


def test_job_becomes_a_decision(session_factory, session, settings):
    job = make_job(session, title="App crashes on save")

    assert process_one(session_factory, stub_runner, settings) is True

    job = reload(session, job)
    decision = session.scalar(select(Decision).where(Decision.job_id == job.id))
    assert (job.status, job.attempts) == ("done", 1)
    assert job.finished_at is not None
    assert (decision.category, decision.priority, decision.status) == ("bug", "high", "pending")
    assert decision.issue_title == "App crashes on save"
    assert decision.actions == [{"type": "labels", "labels": ["bug"]}]


def test_usage_and_cost_are_stored(session_factory, session, settings):
    job = make_job(session)

    def runner(job):
        return TriageOutcome(
            "bug",
            "low",
            "s",
            source="some-model",
            input_tokens=900,
            output_tokens=40,
            cost_usd=0.05,
        )

    process_one(session_factory, runner, settings)

    decision = session.scalar(select(Decision).where(Decision.job_id == job.id))
    assert (decision.source, decision.input_tokens, decision.output_tokens) == (
        "some-model",
        900,
        40,
    )
    assert decision.cost_usd == 0.05


def test_jobs_run_oldest_first(session_factory, session, settings):
    first = make_job(session, "d-1", number=1)
    second = make_job(session, "d-2", number=2)

    process_one(session_factory, stub_runner, settings)

    assert reload(session, first).status == "done"
    assert reload(session, second).status == "queued"


def test_failure_is_recorded_and_requeued_with_a_delay(session_factory, session, settings):
    job = make_job(session)

    assert process_one(session_factory, failing_runner, settings) is True

    job = reload(session, job)
    assert (job.status, job.attempts) == ("queued", 1)
    assert job.last_error == "RuntimeError: model unavailable"
    # Backed off into the future, so an immediate second pass finds nothing to do.
    assert process_one(session_factory, failing_runner, settings) is False
    assert session.scalar(select(Decision)) is None


def test_job_fails_for_good_after_max_attempts(session_factory, session, settings):
    job = make_job(session)

    for _ in range(settings.max_attempts):
        process_one(session_factory, failing_runner, settings)
        # Skip the back-off wait.
        session.query(Job).update({Job.run_after: utcnow() - timedelta(seconds=1)})
        session.commit()

    job = reload(session, job)
    assert (job.status, job.attempts) == ("failed", 3)
    assert process_one(session_factory, stub_runner, settings) is False


def test_backoff_doubles(session, settings):
    job = make_job(session)
    delays = []
    for attempt in (1, 2):
        job.attempts = attempt
        before = utcnow()
        jobs.mark_failed(session, job, "boom", settings)
        delays.append(round((job.run_after - before).total_seconds()))

    assert delays == [30, 60]


def test_job_not_yet_due_is_left_alone(session_factory, session, settings):
    make_job(session, run_after=utcnow() + timedelta(minutes=5))

    assert process_one(session_factory, stub_runner, settings) is False


def test_running_job_is_not_taken_by_a_second_worker(session_factory, session, settings):
    make_job(session, status="running", locked_at=utcnow(), attempts=1)

    assert process_one(session_factory, stub_runner, settings) is False


def test_abandoned_running_job_is_picked_up_again(session_factory, session, settings):
    long_ago = utcnow() - timedelta(seconds=settings.job_timeout_seconds + 1)
    job = make_job(session, status="running", locked_at=long_ago, attempts=1)

    assert process_one(session_factory, stub_runner, settings) is True
    assert (reload(session, job).status, reload(session, job).attempts) == ("done", 2)


def test_retry_endpoint_requeues_a_failed_job(client, auth, session, session_factory, settings):
    job = make_job(session, status="failed", attempts=3, last_error="boom")

    response = client.post(f"/jobs/{job.id}/retry", headers=auth)

    assert response.status_code == 200
    assert (response.json()["status"], response.json()["attempts"]) == ("queued", 0)
    assert process_one(session_factory, stub_runner, settings) is True


def test_retry_endpoint_refuses_jobs_that_did_not_fail(client, auth, session):
    job = make_job(session, status="done")

    assert client.post(f"/jobs/{job.id}/retry", headers=auth).status_code == 409
    assert client.post("/jobs/999/retry", headers=auth).status_code == 404


def test_jobs_endpoint_lists_and_filters(client, auth, session):
    make_job(session, "d-1", status="done")
    failed = make_job(session, "d-2", status="failed", last_error="boom")

    everything = client.get("/jobs", headers=auth).json()
    only_failed = client.get("/jobs", params={"status": "failed"}, headers=auth).json()

    assert everything["total"] == 2
    assert [item["id"] for item in only_failed["items"]] == [failed.id]
    assert only_failed["items"][0]["last_error"] == "boom"
    # The issue body can be long and is not part of the listing.
    assert "issue_body" not in only_failed["items"][0]


def test_loop_survives_errors_and_stops_when_asked(session_factory, session, settings):
    make_job(session, "d-1")
    make_job(session, "d-2", number=2)
    settings.worker_poll_seconds = 0.01
    stop = threading.Event()
    seen = []

    def runner(job):
        seen.append(job.issue_number)
        if len(seen) == 2:
            stop.set()
        if len(seen) == 1:
            raise RuntimeError("first job blows up")
        return stub_runner(job)

    run_forever(session_factory, runner, settings, stop)

    assert seen == [1, 2]


# --- Postgres only: SQLite has no row locks, so these would prove nothing there. ---

needs_postgres = pytest.mark.skipif(
    "postgresql" not in os.environ.get("TEST_DATABASE_URL", ""),
    reason="needs TEST_DATABASE_URL pointing at Postgres",
)


@needs_postgres
def test_a_locked_job_is_skipped_not_waited_for(session_factory, session, settings):
    job = make_job(session)

    with session_factory() as other_worker:
        # Another worker holds the row lock and has not committed yet.
        other_worker.scalar(select(Job).where(Job.id == job.id).with_for_update())

        # Without SKIP LOCKED this call would block until the lock is released.
        assert jobs.claim_next(session, settings) is None


@needs_postgres
def test_concurrent_workers_run_each_job_exactly_once(session_factory, session, settings):
    for number in range(1, 21):
        make_job(session, f"d-{number}", number=number)
    seen = []

    def runner(job):
        seen.append(job.issue_number)  # list.append is atomic, so threads can share it
        return stub_runner(job)

    def drain():
        while process_one(session_factory, runner, settings):
            pass

    workers = [threading.Thread(target=drain) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)

    assert sorted(seen) == list(range(1, 21))
    assert session.scalar(select(func.count()).select_from(Decision)) == 20
