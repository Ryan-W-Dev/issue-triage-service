from triage_agent.github import GitHubError

from tests.conftest import REPO, make_decision
from triage_service.models import Decision


def test_list_returns_newest_first_with_a_total(client, auth, session):
    first = make_decision(session, "d-1", number=1)
    second = make_decision(session, "d-2", number=2)

    body = client.get("/decisions", headers=auth).json()

    assert [item["id"] for item in body["items"]] == [second.id, first.id]
    assert (body["total"], body["limit"], body["offset"]) == (2, 20, 0)


def test_list_filters_by_status_and_repo(client, auth, session):
    make_decision(session, "d-1", number=1)
    approved = make_decision(session, "d-2", number=2, status="approved")

    by_status = client.get("/decisions", params={"status": "approved"}, headers=auth).json()
    by_repo = client.get("/decisions", params={"repo": "other/repo"}, headers=auth).json()

    assert [item["id"] for item in by_status["items"]] == [approved.id]
    assert by_repo["total"] == 0


def test_list_pages(client, auth, session):
    ids = [make_decision(session, f"d-{n}", number=n).id for n in range(1, 4)]

    body = client.get("/decisions", params={"limit": 1, "offset": 1}, headers=auth).json()

    assert [item["id"] for item in body["items"]] == [ids[1]]
    assert body["total"] == 3


def test_bad_query_values_are_validation_errors(client, auth):
    for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "maybe"}):
        response = client.get("/decisions", params=params, headers=auth)

        assert response.status_code == 422, params
        error = response.json()["error"]
        assert error["code"] == "validation_error"
        assert error["details"][0]["field"] == f"query.{next(iter(params))}"


def test_get_one(client, auth, session):
    decision = make_decision(session)

    body = client.get(f"/decisions/{decision.id}", headers=auth).json()

    assert body["repo"] == REPO
    assert body["category"] == "bug"
    assert body["actions"] == [{"type": "labels", "labels": ["bug"]}]
    assert body["status"] == "pending"


def test_get_missing_is_404(client, auth):
    response = client.get("/decisions/999", headers=auth)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_non_numeric_id_is_a_validation_error(client, auth):
    assert client.get("/decisions/abc", headers=auth).status_code == 422


def test_approve_records_the_reviewer(client, auth, session, applier):
    decision = make_decision(session)

    response = client.post(
        f"/decisions/{decision.id}/approve", json={"note": "Looks right."}, headers=auth
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert body["reviewed_by"] == "alice"
    assert body["review_note"] == "Looks right."
    assert body["reviewed_at"] is not None
    # APPLY_ON_APPROVE is off by default, so nothing was sent to GitHub.
    assert body["applied_at"] is None
    assert applier.calls == []


def test_approve_without_a_body(client, auth, session):
    decision = make_decision(session)

    response = client.post(f"/decisions/{decision.id}/approve", headers=auth)

    assert response.status_code == 200
    assert response.json()["review_note"] is None


def test_reject(client, auth, session, applier):
    decision = make_decision(session)

    response = client.post(
        f"/decisions/{decision.id}/reject", json={"note": "Not a bug."}, headers=auth
    )

    assert response.json()["status"] == "rejected"
    assert response.json()["review_note"] == "Not a bug."
    assert applier.calls == []


def test_a_decision_can_only_be_reviewed_once(client, auth, session):
    decision = make_decision(session)
    client.post(f"/decisions/{decision.id}/approve", headers=auth)

    for action in ("approve", "reject"):
        response = client.post(f"/decisions/{decision.id}/{action}", headers=auth)

        assert response.status_code == 409
        assert response.json()["error"]["code"] == "conflict"


def test_review_of_missing_decision_is_404(client, auth):
    assert client.post("/decisions/999/approve", headers=auth).status_code == 404
    assert client.post("/decisions/999/reject", headers=auth).status_code == 404


def test_review_body_is_validated(client, auth, session):
    decision = make_decision(session)
    url = f"/decisions/{decision.id}/approve"

    too_long = client.post(url, json={"note": "x" * 2001}, headers=auth)
    unknown_field = client.post(url, json={"notes": "typo"}, headers=auth)
    wrong_type = client.post(url, json={"note": 5}, headers=auth)

    for response in (too_long, unknown_field, wrong_type):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"
    session.expire_all()
    assert session.get(Decision, decision.id).status == "pending"


def test_approve_applies_actions_when_enabled(client, auth, session, settings, applier):
    settings.apply_on_approve = True
    decision = make_decision(session, number=12)

    body = client.post(f"/decisions/{decision.id}/approve", headers=auth).json()

    assert applier.calls == [(REPO, 12, [{"type": "labels", "labels": ["bug"]}])]
    assert body["applied_at"] is not None


def test_github_failure_leaves_the_decision_pending(client, auth, session, settings, applier):
    settings.apply_on_approve = True
    applier.error = GitHubError("GitHub returned 403: Resource not accessible")
    decision = make_decision(session)

    response = client.post(f"/decisions/{decision.id}/approve", headers=auth)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "github_error"
    session.expire_all()
    assert session.get(Decision, decision.id).status == "pending"
