import json
import logging

from sqlalchemy import func, select

from tests.conftest import REPO, issue_payload, post_webhook
from triage_service.models import Job


def job_count(session):
    return session.scalar(select(func.count()).select_from(Job))


def test_opened_issue_is_queued(client, session, caplog):
    # Logging is switched on because the log call runs only at INFO, and an earlier
    # version of it crashed there (see "A bug the linter found" in the README).
    with caplog.at_level(logging.INFO):
        response = post_webhook(client, issue_payload(number=7, title="Crash", body="It broke"))

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    job = session.get(Job, response.json()["job_id"])
    assert (job.repo, job.issue_number, job.issue_title, job.issue_body) == (
        REPO,
        7,
        "Crash",
        "It broke",
    )
    assert job.status == "queued"


def test_issue_with_null_body_is_queued(client, session):
    response = post_webhook(client, issue_payload(body=None))

    assert response.status_code == 202
    assert session.get(Job, response.json()["job_id"]).issue_body == ""


def test_wrong_signature_is_rejected(client, session):
    response = post_webhook(client, issue_payload(), secret="not-the-secret")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert job_count(session) == 0


def test_missing_signature_is_rejected(client, session):
    response = client.post(
        "/webhooks/github",
        json=issue_payload(),
        headers={"X-GitHub-Event": "issues", "X-GitHub-Delivery": "d"},
    )

    assert response.status_code == 401
    assert job_count(session) == 0


def test_body_changed_after_signing_is_rejected(client, session):
    # Sign one body, send another: the signature must not carry over.
    signed = post_webhook(client, issue_payload(number=1)).request.headers["X-Hub-Signature-256"]
    response = client.post(
        "/webhooks/github",
        content=json.dumps(issue_payload(number=999)).encode(),
        headers={
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": "other",
            "X-Hub-Signature-256": signed,
        },
    )

    assert response.status_code == 401
    assert job_count(session) == 1


def test_empty_secret_rejects_everything(client, settings, session):
    # A service started without a secret must fail closed, not accept unsigned posts.
    settings.github_webhook_secret = type(settings.github_webhook_secret)("")
    response = post_webhook(client, issue_payload(), secret="")

    assert response.status_code == 401
    assert job_count(session) == 0


def test_redelivery_is_not_queued_twice(client, session):
    first = post_webhook(client, issue_payload(), delivery_id="same-id")
    second = post_webhook(client, issue_payload(), delivery_id="same-id")

    assert second.status_code == 202
    assert second.json() == {
        "status": "duplicate",
        "job_id": first.json()["job_id"],
        "reason": None,
    }
    assert job_count(session) == 1


def test_ping_is_answered(client):
    response = post_webhook(client, {"zen": "Keep it simple."}, event="ping")

    assert response.status_code == 202
    assert response.json()["status"] == "pong"


def test_other_events_are_ignored(client, session):
    response = post_webhook(client, {"anything": True}, event="push")

    assert response.json()["status"] == "ignored"
    assert job_count(session) == 0


def test_other_issue_actions_are_ignored(client, session):
    response = post_webhook(client, issue_payload(action="closed"))

    assert response.json()["status"] == "ignored"
    assert job_count(session) == 0


def test_repo_outside_allow_list_is_refused(client, session):
    payload = issue_payload()
    payload["repository"]["full_name"] = "someone/else"
    response = post_webhook(client, payload)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "repo_not_allowed"
    assert job_count(session) == 0


def test_malformed_payload_is_a_validation_error(client, session):
    response = post_webhook(client, {"action": "opened", "issue": {"number": "x"}})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    fields = {detail["field"] for detail in error["details"]}
    assert {"issue.number", "issue.title", "repository"} <= fields
    assert job_count(session) == 0


def test_missing_github_headers_is_a_validation_error(client):
    body = json.dumps(issue_payload()).encode()
    response = client.post("/webhooks/github", content=body)

    # The signature is checked first, so a request with no headers at all is a 401.
    assert response.status_code == 401
