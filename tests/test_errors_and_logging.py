import json
import logging

from sqlalchemy.exc import OperationalError

from triage_service.api import app
from triage_service.db import get_session
from triage_service.logging_config import JsonFormatter, request_id_var


def assert_error_shape(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "request_id"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    # The id in the body matches the header, so a user can quote either.
    assert body["request_id"] == response.headers["X-Request-ID"]


def test_unknown_route_uses_the_error_format(client):
    assert_error_shape(client.get("/nope"), 404, "not_found")


def test_wrong_method_uses_the_error_format(client):
    assert_error_shape(client.delete("/health"), 405, "method_not_allowed")


def test_validation_error_uses_the_error_format(client, auth):
    assert_error_shape(client.get("/decisions?limit=abc", headers=auth), 422, "validation_error")


def test_unhandled_exception_is_a_500_without_internals(client, auth, caplog):
    def broken_session():
        raise RuntimeError("secret internal detail")
        yield

    app.dependency_overrides[get_session] = broken_session

    with caplog.at_level(logging.ERROR):
        response = client.get("/decisions", headers=auth)

    assert_error_shape(response, 500, "internal_error")
    assert "secret internal detail" not in response.text
    # The detail is in the log, where the operator can find it by request id.
    assert "secret internal detail" in caplog.text


def test_health_is_503_when_the_database_is_down(client):
    class DeadSession:
        def execute(self, *args):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    app.dependency_overrides[get_session] = lambda: DeadSession()

    assert_error_shape(client.get("/health"), 503, "database_unavailable")


def test_every_response_has_a_request_id(client):
    first = client.get("/health").headers["X-Request-ID"]
    second = client.get("/health").headers["X-Request-ID"]

    assert first and second and first != second


def test_each_request_is_logged_once_with_its_fields(client, caplog):
    with caplog.at_level(logging.INFO, logger="triage_service.api"):
        client.get("/health")

    records = [record for record in caplog.records if record.message == "request"]
    assert len(records) == 1
    assert (records[0].method, records[0].path, records[0].status) == ("GET", "/health", 200)
    assert records[0].duration_ms >= 0


def test_log_lines_are_json_with_extra_fields_and_request_id():
    record = logging.LogRecord("svc", logging.INFO, __file__, 1, "job %s", ("done",), None)
    record.job_id = 42
    token = request_id_var.set("req-1")
    try:
        entry = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)

    assert entry["message"] == "job done"
    assert entry["level"] == "INFO"
    assert entry["job_id"] == 42
    assert entry["request_id"] == "req-1"
    assert entry["time"].endswith("+00:00")


def test_log_line_includes_the_traceback():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord("svc", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())

    entry = json.loads(JsonFormatter().format(record))

    assert "ValueError: boom" in entry["exception"]
