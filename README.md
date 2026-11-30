# issue-triage-service

[![CI](https://github.com/Ryan-W-Dev/issue-triage-service/actions/workflows/ci.yml/badge.svg)](https://github.com/Ryan-W-Dev/issue-triage-service/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A backend service that turns my [issue triage agent](https://github.com/Ryan-W-Dev/issue-triage-agent)
from a command you run by hand into something that runs on every new issue, with a
person approving the result before anything is written to GitHub.

It does four things:

1. Receives GitHub's "issue opened" webhook and checks its signature.
2. Puts a triage job on a queue (a Postgres table) and answers GitHub straight away.
3. A worker takes the job, runs triage as a dry run and stores the decision.
4. An API, protected by API keys, lists the decisions and lets a reviewer approve or
   reject each one. Approval is the only step that can write to GitHub.

**Live:** https://issue-triage-service.onrender.com ([health](https://issue-triage-service.onrender.com/health),
[API docs](https://issue-triage-service.onrender.com/docs)). It runs on a free instance
that sleeps when idle, so the first request can take up to a minute. It runs in stub
mode and everything except `/health` and the docs needs a key or a signed webhook.

The agent's README lists "triage on every new issue would need a webhook" as a
limitation. This project is that webhook, and the review step I would want before
letting a model label and comment on issues unattended.

## Architecture

```mermaid
flowchart LR
    GH[GitHub] -- "issue opened webhook<br/>HMAC-signed" --> API

    subgraph service [issue-triage-service]
        API[API<br/>FastAPI]
        W[Worker]
        DB[(Postgres<br/>jobs, decisions, api_keys)]
        API -- "insert job" --> DB
        W -- "claim job<br/>FOR UPDATE SKIP LOCKED" --> DB
        W -- "store decision" --> DB
        API -- "read and review decisions" --> DB
    end

    W -- "dry run" --> AG[triage agent<br/>or keyword stub]
    R[Reviewer] -- "X-API-Key" --> API
    API -. "on approve, if enabled:<br/>labels and comment" .-> GH
```

The API and the worker are the same code and the same Docker image, started with
different commands. They share nothing but the database.

| File | What it holds |
| --- | --- |
| [api.py](src/triage_service/api.py) | Routes, the auth dependency, the request-logging middleware |
| [jobs.py](src/triage_service/jobs.py) | The queue: enqueue, claim, retry with back-off |
| [worker.py](src/triage_service/worker.py) | The loop that runs jobs and stores decisions |
| [triage.py](src/triage_service/triage.py) | The two triage runners (stub and agent) and the GitHub write |
| [models.py](src/triage_service/models.py) | The three tables |
| [schemas.py](src/triage_service/schemas.py) | Request and response validation |
| [security.py](src/triage_service/security.py) | API key hashing, webhook signature check |
| [errors.py](src/triage_service/errors.py) | The single error format |
| [logging_config.py](src/triage_service/logging_config.py) | JSON logs |
| [config.py](src/triage_service/config.py) | Settings from environment variables |
| [cli.py](src/triage_service/cli.py) | `migrate`, `worker`, `create-key`, `revoke-key`, `send-test-webhook` |
| [migrations/](src/triage_service/migrations) | Alembic migrations |

## Run it locally

You need Docker. This starts Postgres, the API and the worker:

```
docker compose up --build
```

The API is then on http://localhost:8000, with interactive docs at `/docs`. By default
it runs in **stub mode**: triage is a keyword match, so the whole flow works with no
API keys and costs nothing.

Create an API key (it is printed once; only its hash is stored):

```
docker compose exec api triage-service create-key ryan
```

Send a signed test webhook, the way GitHub would:

```
docker compose exec api triage-service send-test-webhook --repo Ryan-W-Dev/triage-playground --number 101 --title "App crashes when saving a large file"
```

### Without Docker

```
uv sync
uv run triage-service migrate
uv run uvicorn triage_service.api:app
uv run triage-service worker
```

With no `DATABASE_URL` set this uses a local SQLite file. That is fine for trying the
API, but the queue's locking only does anything on Postgres.

### Using the real agent

Copy `.env.example` to `.env` and set `TRIAGE_MODE=agent`, `ANTHROPIC_API_KEY` and
`GITHUB_TOKEN`. Each triage is then a real model run, about $0.06 per issue with the
agent's default model. Set `APPLY_ON_APPROVE=true` if approving a decision should
write its labels and comment to GitHub.

**I have not yet run agent mode end to end.** The wiring to the agent is covered by
tests that replace the model call, and I have checked that the runner loads inside the
Docker image, but every request and response in this README comes from stub mode.

## API

| Method and path | Auth | Purpose |
| --- | --- | --- |
| `GET /health` | none | Liveness, including a database check |
| `POST /webhooks/github` | webhook signature | Receive a GitHub webhook |
| `GET /jobs` | API key | List queue jobs, filter by `status` |
| `POST /jobs/{id}/retry` | API key | Re-queue a job that failed for good |
| `GET /decisions` | API key | List decisions, filter by `status` and `repo`, paged |
| `GET /decisions/{id}` | API key | One decision |
| `POST /decisions/{id}/approve` | API key | Approve, with an optional note |
| `POST /decisions/{id}/reject` | API key | Reject, with an optional note |

The examples below are real requests against the Docker Compose stack on my machine,
in stub mode. Long responses are reformatted and trimmed where marked; nothing else is
edited.

A webhook is accepted and queued. Sending the same delivery again does not queue it twice:

```
$ triage-service send-test-webhook --repo Ryan-W-Dev/triage-playground --number 101 \
    --title "App crashes when saving a large file" --delivery-id demo-1
202 {"status":"queued","job_id":1,"reason":null}

$ # the same command again
202 {"status":"duplicate","job_id":1,"reason":null}
```

A webhook with a wrong signature, and one from a repository that is not on the allow list:

```
$ curl -X POST localhost:8000/webhooks/github -H "X-GitHub-Event: issues" \
    -H "Content-Type: application/json" -H "X-GitHub-Delivery: demo-4" \
    -H "X-Hub-Signature-256: sha256=0000" -d '{"action":"opened"}'
{"error":{"code":"invalid_signature","message":"The webhook signature is missing or wrong.","details":[]},"request_id":"19bd9153-2f50-42ad-8f5d-65e5222257e3"}

$ triage-service send-test-webhook --repo someone/else --number 1 --title "x"
403 {"error":{"code":"repo_not_allowed","message":"someone/else is not on this service's allow list.","details":[]},"request_id":"2280d649-c64d-454c-8075-5a7f984df872"}
```

A few seconds later the worker has produced a decision:

```
$ curl "localhost:8000/decisions?status=pending" -H "X-API-Key: $KEY"
{
  "items": [
    {
      "id": 1,
      "job_id": 1,
      "repo": "Ryan-W-Dev/triage-playground",
      "issue_number": 101,
      "issue_title": "App crashes when saving a large file",
      "category": "bug",
      "priority": "high",
      "duplicate_of": null,
      "summary": "Keyword match on 'crash'.",
      "actions": [{"type": "labels", "labels": ["bug"]}],
      "source": "stub",
      "input_tokens": 0,
      "output_tokens": 0,
      "cost_usd": null,
      "status": "pending",
      "reviewed_by": null,
      "reviewed_at": null,
      "review_note": null,
      "applied_at": null,
      "created_at": "2026-11-30T06:15:00.841503Z"
    }
  ],
  "total": 2,
  "limit": 20,
  "offset": 0
}
```

(Trimmed: the second item, for a second test issue, is left out.)

Approving it records who reviewed it. Approving it a second time is refused:

```
$ curl -X POST localhost:8000/decisions/1/approve -H "X-API-Key: $KEY" \
    -H "Content-Type: application/json" -d '{"note":"Confirmed, same crash I saw."}'
{"id":1, ... "status":"approved","reviewed_by":"ryan","reviewed_at":"2026-11-30T06:15:06.542752Z","review_note":"Confirmed, same crash I saw.","applied_at":null, ...}

$ curl -X POST localhost:8000/decisions/1/approve -H "X-API-Key: $KEY"
{"error":{"code":"conflict","message":"This decision was already approved.","details":[]},"request_id":"b05715c2-ae36-4e64-8e8e-e88393a16239"}
```

No key, and a bad query value:

```
$ curl -i localhost:8000/decisions
HTTP/1.1 401 Unauthorized
www-authenticate: APIKey
{"error":{"code":"unauthorized","message":"Send your API key in the X-API-Key header.","details":[]},"request_id":"2fb24430-7724-4079-bacd-9dbbe9a06650"}

$ curl "localhost:8000/decisions?limit=500" -H "X-API-Key: $KEY"
{"error":{"code":"validation_error","message":"The request is not valid.","details":[{"field":"query.limit","problem":"Input should be less than or equal to 100"}]},"request_id":"463f1f98-9708-430e-a3a5-826946e7b868"}
```

Every error, from a bad key to an unknown URL to an unhandled exception, has that same
shape: a stable `code` for programs, a `message` for people, and the `request_id` that
also appears in the `X-Request-ID` header and in the logs.

### Logs

One JSON object per line. These are the worker's lines for the job above and the API's
line for the approval:

```
{"time": "2026-11-30T06:15:00.840322+00:00", "level": "INFO", "logger": "triage_service.worker", "message": "job started", "job_id": 1, "repo": "Ryan-W-Dev/triage-playground", "issue_number": 101, "attempt": 1}
{"time": "2026-11-30T06:15:00.843447+00:00", "level": "INFO", "logger": "triage_service.worker", "message": "job done", "job_id": 1, "repo": "Ryan-W-Dev/triage-playground", "issue_number": 101, "category": "bug"}
{"time": "2026-11-30T06:15:06.545007+00:00", "level": "INFO", "logger": "triage_service.api", "message": "request", "request_id": "b93732c4-4b7b-4153-8e4d-5a86a6fc1543", "method": "POST", "path": "/decisions/1/approve", "status": 200, "duration_ms": 5.6}
```

## Design decisions

**The queue is a Postgres table, not Redis or RabbitMQ.** A broker would be a second
system to run, and a second place for state that has to agree with the database. With
a table, queueing the job is one insert. The worker claims a job with
`SELECT ... FOR UPDATE SKIP LOCKED`, which lets several workers poll the same table
without ever taking the same row. The cost is polling (a query every two seconds per
idle worker) and a ceiling on throughput that a few issues a day will never reach.

**The webhook answers before triage runs.** GitHub expects a reply within ten seconds
and a model run can take longer, so the webhook only validates, stores and returns
`202`. A slow or failing model then affects the queue, not GitHub's view of the webhook.

**Webhook deliveries are idempotent.** GitHub can deliver the same event more than
once. Each delivery has an id, the `jobs.delivery_id` column is unique, and the code
relies on the database rejecting the second insert. Checking "does it exist?" in
Python first would leave a gap between the check and the insert.

**The row lock is held for milliseconds.** The worker marks a job `running` and
commits before it calls the model. Holding a transaction open across a network call
that can take a minute ties up a connection and a lock for no benefit. The price is
that a worker can die and leave a job stuck in `running`, so a job that has been
running longer than `JOB_TIMEOUT_SECONDS` is treated as abandoned and picked up again.

**Failures retry with back-off, then stop.** A failed job goes back on the queue after
30 seconds, then 60, and is marked `failed` after three attempts, with the last error
stored on the row. `POST /jobs/{id}/retry` puts it back by hand.

**Nothing reaches GitHub without a person.** The worker always runs the agent as a dry
run. The proposed labels and comment are stored with the decision, and only an
approval, with `APPLY_ON_APPROVE=true`, sends them. Approve and reject lock the
decision row first, so two reviewers acting at once cannot both succeed.

**API keys are stored as SHA-256 hashes.** A database leak does not leak usable keys.
A plain fast hash is right here, where it would be wrong for passwords, because the
key is 256 random bits and cannot be guessed. Each key has a name, which is recorded
as the reviewer on every approval and rejection.

**The service fails closed.** No webhook secret configured means every webhook is
refused, and an empty allow list means every repository is refused. The allow list
exists because in agent mode each accepted webhook costs money.

**Migrations ship inside the package and run on start.** `triage-service migrate`
works from the installed image with no extra files. A test migrates an empty database
and then asks Alembic whether the models and the migrations still agree, so a model
change without a migration fails CI.

**Sync, not async.** The routes and the database layer are synchronous; FastAPI runs
them in a thread pool. For a service whose work is short SQL queries this is simpler
to read and to debug, and I would rather explain blocking code I understand than
async code I half understand.

## Two bugs the checks found

**A log call that would have broken every webhook.** My first version of the webhook
route logged `extra={"created": created}`. `created` is already an attribute of
Python's `LogRecord`, and the logging module raises `KeyError` when `extra` tries to
overwrite one. All 82 tests passed anyway, because pytest leaves the log level at
WARNING, so the INFO call never built a record. In production, at INFO, every accepted
webhook would have returned a 500. The linter flagged it (ruff rule G101) before I ran
the service. I renamed the field, and the webhook test now runs with INFO logging
switched on; I checked that it fails with the old name. The lesson I took: a test
suite can be green while a code path it "covers" has never actually run.

**A column type that depended on the Python version.** I develop on Python 3.14, where
the lock file resolves SQLAlchemy 2.1. On Python 3.10 it resolves 2.0, which maps a
bare `float` annotation to a different column type. The migration-drift test caught it
on 3.10 only: the models no longer matched the migration. The fix was to name the
column type explicitly. I found it only because I ran the tests on the oldest
supported Python before pushing instead of leaving that to CI.

## Deployment

The service runs on [Render](https://render.com) (free web service, built from the
Dockerfile) with a [Neon](https://neon.com) Postgres database (free plan), both in
Ohio. [render.yaml](render.yaml) describes the Render side; the database URL and the
webhook secret are entered in Render's dashboard and are not in the repository.

Render's free plan shaped two things:

- It has no background workers, so `RUN_WORKER_IN_API=true` runs the worker loop in a
  thread inside the API process. Locally, and on any paid host, it is a separate process.
- It has no pre-deploy step and no shell, so migrations run when the container starts,
  and I create API keys by running `triage-service create-key` on my machine with
  `DATABASE_URL` pointed at the Neon database.

After deploying I sent the live service the same requests as in the examples above: a
signed webhook (202, queued), the same delivery again (duplicate), a wrong signature
(401), a repository off the allow list (403), then listed the decision, approved it,
and was refused on the second approval (409).

The first attempt did not work. Every signed webhook came back `invalid_signature`,
because the secret I had pasted into Render was not the one in my local `.env`. I
confirmed the code was not at fault by running the same image locally with the same
secret, where the webhook was accepted, then re-entered the value in Render.

## Tests

```
uv run pytest
```

84 tests. 82 run offline against in-memory SQLite and cover the webhook (signature,
duplicates, allow list, malformed payloads), authentication on every protected route,
validation and the error format, the review flow, the worker (success, retry, back-off,
giving up, abandoned jobs), the CLI, the migrations and the JSON log format.

Two more need a real Postgres and are skipped without one, because SQLite has no row
locks: one checks that a locked job is skipped instead of waited for, and one runs
four worker threads over twenty jobs and checks each job ran exactly once. Run them with:

```
TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/dbname uv run pytest
```

CI runs lint and the SQLite suite on Python 3.10 and 3.13, the full suite plus the
migrations against a Postgres service container, and a Docker build.

What I ran locally before publishing: the SQLite suite on Python 3.10, 3.13 and 3.14,
the full 84 against Postgres 18 in Docker, and the Compose stack by hand as shown above.

## Limitations

- **Agent mode has not been run end to end**, as said above. Stub mode's keyword rules
  are a placeholder that makes the service demonstrable for free; they are not a
  triage method.
- **No rate limiting.** A valid API key can call as often as it likes, and nothing
  throttles failed key attempts. In front of real users I would put this at the proxy.
- **API keys are all-or-nothing.** Every key can read and review everything. There are
  no roles and no per-repository scoping.
- **Approving with `APPLY_ON_APPROVE` calls GitHub inside the request**, while holding
  the row lock. If GitHub is slow, so is the approval. If the labels are written and
  the comment then fails, the decision stays pending; approving again re-sends the
  labels (harmless) and the comment. Moving this onto the queue would be the proper fix.
- **A job that times out can run twice.** If a worker is only slow, not dead, a second
  worker will repeat its job after the timeout. The unique constraint on
  `decisions.job_id` stops a second decision being stored, but in agent mode the
  second model run is still paid for.
- **Migrations run when the API starts.** Fine for one instance. With several
  instances starting together they would race, and migrations should become a
  separate deploy step.
- **Only `issues.opened` is handled.** Edits, reopens and comments are ignored.
- **Job ids can skip a number.** A refused duplicate delivery still uses up a value
  from the Postgres sequence. It is harmless but visible in the examples above
  (jobs 1 and 3).
- **No request size limit** on the webhook body beyond what the server in front
  provides, and **no metrics endpoint**; the logs are the only observability.
- **The free host sleeps.** Render stops the instance after 15 idle minutes and takes
  about a minute to start it again. GitHub waits ten seconds for a webhook answer, so
  a webhook that arrives while the service is asleep is recorded by GitHub as failed
  and has to be redelivered by hand. The worker sleeps with it. A paid instance, or a
  queue in front of the service, would remove this.
- **Deploys are manual.** Render pulls from the public repository URL instead of a
  connected GitHub account, so a push does not deploy by itself.
- **The live service has only been exercised with my test sender**, not with a real
  webhook configured on a GitHub repository.

## License

MIT
