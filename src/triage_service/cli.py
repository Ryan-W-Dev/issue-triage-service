"""Command line: migrations, API keys, the worker and a test webhook sender."""

import argparse
import json
import signal
import sys
import threading
import uuid

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from triage_service.config import get_settings
from triage_service.db import get_sessionmaker
from triage_service.logging_config import configure_logging
from triage_service.models import ApiKey, utcnow
from triage_service.security import generate_api_key, hash_api_key, sign_payload
from triage_service.triage import make_runner
from triage_service.worker import run_forever


def migrate(_args) -> int:
    # The migration scripts ship inside the package, so this works from an installed
    # copy (the Docker image) with no alembic.ini next to it.
    config = Config()
    config.set_main_option("script_location", "triage_service:migrations")
    command.upgrade(config, "head")
    return 0


def create_key(args) -> int:
    key = generate_api_key()
    with get_sessionmaker()() as session:
        if session.scalar(select(ApiKey).where(ApiKey.name == args.name)):
            print(f"A key named {args.name!r} already exists.", file=sys.stderr)
            return 1
        session.add(ApiKey(name=args.name, key_hash=hash_api_key(key)))
        session.commit()
    # Printed once. Only the hash is stored, so it cannot be shown again.
    print(key)
    return 0


def revoke_key(args) -> int:
    with get_sessionmaker()() as session:
        api_key = session.scalar(select(ApiKey).where(ApiKey.name == args.name))
        if api_key is None:
            print(f"No key named {args.name!r}.", file=sys.stderr)
            return 1
        api_key.revoked_at = utcnow()
        session.commit()
    print(f"Revoked {args.name}.")
    return 0


def worker(_args) -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    stop = threading.Event()
    # Docker stops a container with SIGTERM. Finish the current job, then exit.
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    run_forever(get_sessionmaker(), make_runner(settings), settings, stop)
    return 0


def send_test_webhook(args) -> int:
    """Send a signed "issue opened" webhook, the way GitHub would."""
    secret = get_settings().github_webhook_secret.get_secret_value()
    payload = {
        "action": "opened",
        "issue": {"number": args.number, "title": args.title, "body": args.body},
        "repository": {"full_name": args.repo},
    }
    body = json.dumps(payload).encode()
    response = httpx.post(
        args.url.rstrip("/") + "/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": args.delivery_id or str(uuid.uuid4()),
            "X-Hub-Signature-256": sign_payload(secret, body),
        },
        timeout=60,
    )
    print(response.status_code, response.text)
    return 0 if response.is_success else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="triage-service")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("migrate", help="apply database migrations").set_defaults(func=migrate)
    commands.add_parser("worker", help="run the queue worker").set_defaults(func=worker)

    create = commands.add_parser("create-key", help="create an API key and print it once")
    create.add_argument("name", help="who the key is for; recorded on reviews")
    create.set_defaults(func=create_key)

    revoke = commands.add_parser("revoke-key", help="revoke an API key")
    revoke.add_argument("name")
    revoke.set_defaults(func=revoke_key)

    send = commands.add_parser("send-test-webhook", help="post a signed test webhook")
    send.add_argument("--url", default="http://localhost:8000")
    send.add_argument("--repo", required=True, help="owner/name")
    send.add_argument("--number", type=int, required=True)
    send.add_argument("--title", required=True)
    send.add_argument("--body", default="")
    send.add_argument("--delivery-id", help="reuse an id to test duplicate handling")
    send.set_defaults(func=send_test_webhook)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
