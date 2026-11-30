"""Shared fixtures.

The tests run against an in-memory SQLite database by default, so they need no
network and no services. Set TEST_DATABASE_URL to run the same tests against
Postgres, which is what CI does in a second job.
"""

import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from triage_service.api import app, get_action_applier
from triage_service.config import Settings, get_settings
from triage_service.db import get_session
from triage_service.models import ApiKey, Base, Decision, Job
from triage_service.security import generate_api_key, hash_api_key, sign_payload

WEBHOOK_SECRET = "test-webhook-secret"
REPO = "acme/widgets"


@pytest.fixture
def engine():
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        engine = create_engine(url)
    else:
        # StaticPool shares one connection, so every session sees the same in-memory
        # database. check_same_thread is off because the test client runs routes in
        # a worker thread.
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def session_factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory):
    with session_factory() as session:
        yield session


@pytest.fixture
def settings():
    # _env_file=None: a developer's real .env must never leak into the tests.
    return Settings(
        _env_file=None,
        github_webhook_secret=WEBHOOK_SECRET,
        allowed_repos=REPO,
        max_attempts=3,
    )


class RecordingApplier:
    """Stands in for the function that writes to GitHub."""

    def __init__(self):
        self.calls = []
        self.error = None

    def __call__(self, repo, issue_number, actions, token):
        if self.error:
            raise self.error
        self.calls.append((repo, issue_number, actions))


@pytest.fixture
def applier():
    return RecordingApplier()


@pytest.fixture
def client(session_factory, settings, applier):
    def override_session():
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_action_applier] = lambda: applier
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def auth(session):
    """Headers carrying a valid API key that belongs to 'alice'."""
    key = generate_api_key()
    session.add(ApiKey(name="alice", key_hash=hash_api_key(key)))
    session.commit()
    return {"X-API-Key": key}


def issue_payload(number=1, title="App crashes on save", body="Steps...", action="opened"):
    return {
        "action": action,
        "issue": {"number": number, "title": title, "body": body},
        "repository": {"full_name": REPO},
    }


def post_webhook(client, payload, delivery_id="delivery-1", event="issues", secret=WEBHOOK_SECRET):
    """Post a payload signed the way GitHub signs it."""
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sign_payload(secret, body),
        },
    )


def make_job(session, delivery_id="d-1", number=1, title="App crashes on save", **fields):
    job = Job(delivery_id=delivery_id, repo=REPO, issue_number=number, issue_title=title, **fields)
    session.add(job)
    session.commit()
    return job


def make_decision(session, delivery_id="d-1", number=1, **fields):
    job = make_job(session, delivery_id=delivery_id, number=number, status="done")
    values = {
        "category": "bug",
        "priority": "high",
        "summary": "Crash on save.",
        "source": "stub",
        "actions": [{"type": "labels", "labels": ["bug"]}],
    }
    values.update(fields)
    decision = Decision(
        job_id=job.id, repo=REPO, issue_number=number, issue_title=job.issue_title, **values
    )
    session.add(decision)
    session.commit()
    return decision
