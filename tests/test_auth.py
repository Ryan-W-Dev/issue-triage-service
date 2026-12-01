import pytest

from triage_service.models import ApiKey, utcnow
from triage_service.security import (
    generate_api_key,
    hash_api_key,
    sign_payload,
    signature_is_valid,
)

PROTECTED = [
    ("GET", "/jobs"),
    ("POST", "/jobs/1/retry"),
    ("GET", "/decisions"),
    ("GET", "/decisions/1"),
    ("POST", "/decisions/1/approve"),
    ("POST", "/decisions/1/reject"),
]


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_every_api_route_needs_a_key(client, method, path):
    response = client.request(method, path)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert response.headers["WWW-Authenticate"] == "APIKey"


def test_unknown_key_is_rejected(client, auth):
    response = client.get("/decisions", headers={"X-API-Key": generate_api_key()})

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "The API key is not valid."


def test_valid_key_is_accepted(client, auth):
    assert client.get("/decisions", headers=auth).status_code == 200


def test_revoked_key_is_rejected(client, auth, session):
    session.query(ApiKey).update({ApiKey.revoked_at: utcnow()})
    session.commit()

    assert client.get("/decisions", headers=auth).status_code == 401


def test_health_needs_no_key(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_root_redirects_to_the_docs(client):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/docs"


def test_only_the_hash_of_a_key_is_stored(session, auth):
    stored = session.query(ApiKey).one()

    assert stored.key_hash == hash_api_key(auth["X-API-Key"])
    assert auth["X-API-Key"] not in stored.key_hash


def test_generated_keys_are_unique_and_prefixed():
    first, second = generate_api_key(), generate_api_key()

    assert first != second
    assert first.startswith("tsk_")


def test_signature_check():
    body = b'{"a": 1}'
    good = sign_payload("secret", body)

    assert signature_is_valid("secret", body, good)
    assert not signature_is_valid("other", body, good)
    assert not signature_is_valid("secret", b'{"a": 2}', good)
    assert not signature_is_valid("secret", body, None)
    assert not signature_is_valid("", body, sign_payload("", body))


def test_signature_matches_githubs_documented_example():
    # The secret, payload and expected value come from GitHub's "Validating webhook
    # deliveries" documentation, so this checks the algorithm against a known answer.
    expected = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"

    assert sign_payload("It's a Secret to Everybody", b"Hello, World!") == expected
