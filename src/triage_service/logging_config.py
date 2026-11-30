"""JSON logs, one object per line, so a log platform can filter on fields."""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import datetime, timezone

# Set by the request middleware. A ContextVar keeps the value separate for each
# request even when several are being handled at once.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Attributes every LogRecord has. Anything else was passed with `extra=` and is
# copied into the JSON output as its own field.
_STANDARD_ATTRS = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
# Uvicorn attaches a copy of some messages with terminal colour codes. Not wanted in JSON.
_SKIPPED_ATTRS = _STANDARD_ATTRS | {"color_message"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            entry["request_id"] = request_id
        for key, value in record.__dict__.items():
            if key not in _SKIPPED_ATTRS:
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        # default=str so an unexpected type in `extra` cannot break logging.
        return json.dumps(entry, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())
    # Uvicorn installs its own plain-text handlers. Remove them so its messages go
    # through the root handler and come out as JSON like everything else.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    # Uvicorn's own access log is switched off: the request middleware already
    # writes one line per request, with the status, duration and request id.
    logging.getLogger("uvicorn.access").handlers = []
    logging.getLogger("uvicorn.access").propagate = False
