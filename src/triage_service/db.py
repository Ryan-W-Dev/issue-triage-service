"""Engine and session setup."""

from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from triage_service.config import get_settings


@lru_cache
def get_engine() -> Engine:
    # pool_pre_ping tests a pooled connection before using it. Serverless Postgres
    # closes idle connections when it scales to zero, and without the ping the first
    # request after a pause would fail.
    return create_engine(get_settings().sqlalchemy_url, pool_pre_ping=True)


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    # expire_on_commit=False keeps loaded objects readable after commit, so a route
    # can commit and then return the object without another query.
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request, always closed."""
    with get_sessionmaker()() as session:
        yield session
