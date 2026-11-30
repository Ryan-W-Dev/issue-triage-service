"""Request and response shapes. Pydantic validates input and filters output."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

JobStatus = Literal["queued", "running", "done", "failed"]
DecisionStatus = Literal["pending", "approved", "rejected"]


# --- The parts of GitHub's "issues" webhook payload this service reads. ---


class IssuePayload(BaseModel):
    number: int = Field(gt=0)
    title: str
    body: str | None = None


class RepositoryPayload(BaseModel):
    full_name: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")


class IssueEvent(BaseModel):
    action: str
    issue: IssuePayload
    repository: RepositoryPayload


# --- API ---


class WebhookResult(BaseModel):
    status: Literal["queued", "duplicate", "ignored", "pong"]
    job_id: int | None = None
    reason: str | None = None


class JobOut(BaseModel):
    # from_attributes lets Pydantic read these fields straight off an ORM object.
    model_config = ConfigDict(from_attributes=True)

    id: int
    repo: str
    issue_number: int
    issue_title: str
    status: JobStatus
    attempts: int
    last_error: str | None
    created_at: datetime
    finished_at: datetime | None


class DecisionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    repo: str
    issue_number: int
    issue_title: str
    category: str
    priority: str
    duplicate_of: int | None
    summary: str
    actions: list[dict]
    source: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    status: DecisionStatus
    reviewed_by: str | None
    reviewed_at: datetime | None
    review_note: str | None
    applied_at: datetime | None
    created_at: datetime


class JobPage(BaseModel):
    items: list[JobOut]
    total: int
    limit: int
    offset: int


class DecisionPage(BaseModel):
    items: list[DecisionOut]
    total: int
    limit: int
    offset: int


class ReviewRequest(BaseModel):
    # forbid: a misspelled field is an error instead of being silently dropped.
    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=2000)


class Health(BaseModel):
    status: Literal["ok"]
    database: Literal["ok"]
