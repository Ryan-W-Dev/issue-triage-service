"""The HTTP API."""

import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.security import APIKeyHeader
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from triage_agent.github import GitHubError

from triage_service import jobs, schemas
from triage_service.config import Settings, get_settings
from triage_service.db import get_session, get_sessionmaker
from triage_service.errors import ApiError, error_response, register_error_handlers
from triage_service.logging_config import configure_logging, request_id_var
from triage_service.models import ApiKey, Decision, Job, utcnow
from triage_service.security import hash_api_key, signature_is_valid
from triage_service.triage import apply_actions, make_runner
from triage_service.worker import run_forever

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    stop = threading.Event()
    thread = None
    if settings.run_worker_in_api:
        thread = threading.Thread(
            target=run_forever,
            args=(get_sessionmaker(), make_runner(settings), settings, stop),
            daemon=True,
        )
        thread.start()
    yield
    # Shutdown: let the worker finish the job it is on, within reason.
    stop.set()
    if thread:
        thread.join(timeout=10)


app = FastAPI(title="Issue Triage Service", version="0.1.0", lifespan=lifespan)
register_error_handlers(app)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Give each request an id, log one line for it, and catch anything unhandled."""
    request_id = str(uuid.uuid4())
    request_id_var.set(request_id)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        # A bug. Log the traceback with the request id and tell the client nothing
        # about the internals beyond that id.
        logger.exception("unhandled error")
        response = error_response(500, "internal_error", "Something went wrong on the server.")
    response.headers["X-Request-ID"] = request_id
    logger.info(
        "request",
        extra={
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        },
    )
    return response


# --- Dependencies ---

SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

# auto_error=False so a missing key produces this service's own error format.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(
    session: SessionDep, key: Annotated[str | None, Depends(api_key_header)]
) -> ApiKey:
    if not key:
        raise ApiError(401, "unauthorized", "Send your API key in the X-API-Key header.")
    api_key = session.scalar(
        select(ApiKey).where(ApiKey.key_hash == hash_api_key(key), ApiKey.revoked_at.is_(None))
    )
    if api_key is None:
        raise ApiError(401, "unauthorized", "The API key is not valid.")
    return api_key


ApiKeyDep = Annotated[ApiKey, Depends(require_api_key)]


async def verified_webhook_body(
    request: Request,
    settings: SettingsDep,
    signature: Annotated[str | None, Header(alias="X-Hub-Signature-256")] = None,
) -> bytes:
    # The signature covers the exact bytes GitHub sent, so it must be checked against
    # the raw body, before any JSON parsing.
    body = await request.body()
    secret = settings.github_webhook_secret.get_secret_value()
    if not signature_is_valid(secret, body, signature):
        raise ApiError(401, "invalid_signature", "The webhook signature is missing or wrong.")
    return body


def get_action_applier():
    """The function that writes approved actions to GitHub. Replaced in tests."""
    return apply_actions


# --- Routes ---


@app.get("/", include_in_schema=False)
def root():
    """There is nothing at the root, so send browsers to the API docs."""
    return RedirectResponse("/docs")


@app.get("/health", response_model=schemas.Health, tags=["ops"])
def health(session: SessionDep):
    """Used by the host to decide whether the service is up. Checks the database too."""
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        logger.error("health check failed", extra={"error": str(exc)})
        raise ApiError(503, "database_unavailable", "The database is not reachable.") from exc
    return {"status": "ok", "database": "ok"}


@app.post(
    "/webhooks/github", response_model=schemas.WebhookResult, status_code=202, tags=["webhooks"]
)
def github_webhook(
    session: SessionDep,
    settings: SettingsDep,
    body: Annotated[bytes, Depends(verified_webhook_body)],
    event: Annotated[str, Header(alias="X-GitHub-Event")],
    delivery_id: Annotated[str, Header(alias="X-GitHub-Delivery", max_length=100)],
):
    """Receive a GitHub webhook. A newly opened issue is queued for triage."""
    if event == "ping":
        # GitHub sends this once when the webhook is created.
        return {"status": "pong"}
    if event != "issues":
        return {"status": "ignored", "reason": f"event {event!r} is not handled"}

    try:
        payload = schemas.IssueEvent.model_validate_json(body)
    except ValidationError as exc:
        details = [
            {"field": ".".join(str(part) for part in err["loc"]), "problem": err["msg"]}
            for err in exc.errors()
        ]
        raise ApiError(
            422, "validation_error", "The webhook payload is not valid.", details
        ) from exc

    repo = payload.repository.full_name
    if repo.lower() not in settings.allowed_repo_set:
        raise ApiError(403, "repo_not_allowed", f"{repo} is not on this service's allow list.")
    if payload.action != "opened":
        return {"status": "ignored", "reason": f"action {payload.action!r} is not handled"}

    job, created = jobs.enqueue(
        session,
        delivery_id,
        repo,
        payload.issue.number,
        payload.issue.title,
        payload.issue.body or "",
    )
    logger.info("webhook accepted", extra={"job_id": job.id, "repo": repo, "new": created})
    # 202 Accepted: the work is queued, not done. GitHub expects an answer within
    # ten seconds, which a model call would not reliably meet.
    return {"status": "queued" if created else "duplicate", "job_id": job.id}


@app.get("/jobs", response_model=schemas.JobPage, tags=["jobs"])
def list_jobs(
    session: SessionDep,
    _: ApiKeyDep,
    status: schemas.JobStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    query = select(Job)
    if status:
        query = query.where(Job.status == status)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    items = session.scalars(query.order_by(Job.id.desc()).limit(limit).offset(offset)).all()
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.post("/jobs/{job_id}/retry", response_model=schemas.JobOut, tags=["jobs"])
def retry_job(job_id: int, session: SessionDep, _: ApiKeyDep):
    """Put a job that failed for good back on the queue."""
    job = session.get(Job, job_id, with_for_update=True)
    if job is None:
        raise ApiError(404, "not_found", f"There is no job {job_id}.")
    if job.status != "failed":
        raise ApiError(
            409, "conflict", f"Only failed jobs can be retried; this one is {job.status}."
        )
    job.status = "queued"
    job.attempts = 0
    job.run_after = utcnow()
    job.finished_at = None
    session.commit()
    return job


@app.get("/decisions", response_model=schemas.DecisionPage, tags=["decisions"])
def list_decisions(
    session: SessionDep,
    _: ApiKeyDep,
    status: schemas.DecisionStatus | None = None,
    repo: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    query = select(Decision)
    if status:
        query = query.where(Decision.status == status)
    if repo:
        query = query.where(Decision.repo == repo)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    items = session.scalars(query.order_by(Decision.id.desc()).limit(limit).offset(offset)).all()
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.get("/decisions/{decision_id}", response_model=schemas.DecisionOut, tags=["decisions"])
def get_decision(decision_id: int, session: SessionDep, _: ApiKeyDep):
    decision = session.get(Decision, decision_id)
    if decision is None:
        raise ApiError(404, "not_found", f"There is no decision {decision_id}.")
    return decision


def _pending_decision(session: Session, decision_id: int) -> Decision:
    # Lock the row so two reviewers acting at the same moment cannot both succeed:
    # the second waits here, then sees the decision is no longer pending.
    decision = session.get(Decision, decision_id, with_for_update=True)
    if decision is None:
        raise ApiError(404, "not_found", f"There is no decision {decision_id}.")
    if decision.status != "pending":
        raise ApiError(409, "conflict", f"This decision was already {decision.status}.")
    return decision


@app.post(
    "/decisions/{decision_id}/approve", response_model=schemas.DecisionOut, tags=["decisions"]
)
def approve_decision(
    decision_id: int,
    session: SessionDep,
    settings: SettingsDep,
    api_key: ApiKeyDep,
    apply: Annotated[object, Depends(get_action_applier)],
    review: schemas.ReviewRequest | None = None,
):
    """Approve a decision. With APPLY_ON_APPROVE=true this writes it to GitHub."""
    decision = _pending_decision(session, decision_id)
    if settings.apply_on_approve and decision.actions:
        token = settings.github_token.get_secret_value()
        try:
            apply(decision.repo, decision.issue_number, decision.actions, token)
        except GitHubError as exc:
            # Nothing is committed, so the decision stays pending and can be approved again.
            raise ApiError(502, "github_error", f"GitHub rejected the update: {exc}") from exc
        decision.applied_at = utcnow()
    decision.status = "approved"
    decision.reviewed_by = api_key.name
    decision.reviewed_at = utcnow()
    decision.review_note = review.note if review else None
    session.commit()
    logger.info("decision approved", extra={"decision_id": decision.id, "by": api_key.name})
    return decision


@app.post("/decisions/{decision_id}/reject", response_model=schemas.DecisionOut, tags=["decisions"])
def reject_decision(
    decision_id: int,
    session: SessionDep,
    api_key: ApiKeyDep,
    review: schemas.ReviewRequest | None = None,
):
    """Reject a decision. Nothing is written to GitHub."""
    decision = _pending_decision(session, decision_id)
    decision.status = "rejected"
    decision.reviewed_by = api_key.name
    decision.reviewed_at = utcnow()
    decision.review_note = review.note if review else None
    session.commit()
    logger.info("decision rejected", extra={"decision_id": decision.id, "by": api_key.name})
    return decision
