import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from triage_service import cli
from triage_service.config import get_settings
from triage_service.models import ApiKey, Base
from triage_service.security import hash_api_key


@pytest.fixture
def cli_db(monkeypatch, session_factory):
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: session_factory)


def test_create_key_prints_the_key_once_and_stores_its_hash(cli_db, session, capsys):
    assert cli.main(["create-key", "alice"]) == 0

    key = capsys.readouterr().out.strip()
    stored = session.query(ApiKey).one()
    assert key.startswith("tsk_")
    assert (stored.name, stored.key_hash) == ("alice", hash_api_key(key))


def test_create_key_refuses_a_duplicate_name(cli_db, session, capsys):
    cli.main(["create-key", "alice"])

    assert cli.main(["create-key", "alice"]) == 1
    assert session.query(ApiKey).count() == 1


def test_revoke_key(cli_db, session, client, capsys):
    cli.main(["create-key", "alice"])
    key = capsys.readouterr().out.strip()

    assert cli.main(["revoke-key", "alice"]) == 0
    assert cli.main(["revoke-key", "nobody"]) == 1
    assert client.get("/decisions", headers={"X-API-Key": key}).status_code == 401


@pytest.fixture
def empty_database(tmp_path, monkeypatch):
    """Point the service's settings at a brand-new SQLite file."""
    url = f"sqlite:///{(tmp_path / 'migrate.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    yield url
    get_settings.cache_clear()


def test_migrate_builds_the_schema_from_nothing(empty_database):
    assert cli.main(["migrate"]) == 0

    tables = set(inspect(create_engine(empty_database)).get_table_names())
    assert set(Base.metadata.tables) <= tables


def test_migrations_match_the_models(empty_database):
    # After migrating, autogenerate must find nothing left to do. This fails when a
    # model is changed without writing the migration for it.
    config = Config()
    config.set_main_option("script_location", "triage_service:migrations")
    command.upgrade(config, "head")

    command.check(config)


def test_migrations_can_be_rolled_back(empty_database):
    config = Config()
    config.set_main_option("script_location", "triage_service:migrations")
    command.upgrade(config, "head")
    command.downgrade(config, "base")

    tables = set(inspect(create_engine(empty_database)).get_table_names())
    assert tables == {"alembic_version"}
