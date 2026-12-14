from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import session


@pytest.fixture
def sqlite_engine(monkeypatch: pytest.MonkeyPatch) -> Any:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(session, "engine", engine)
    monkeypatch.setattr(session, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(session.time, "sleep", lambda seconds: None)
    return engine


def _create_all_failing(times: int, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real_create_all = session.Base.metadata.create_all

    def create_all(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) <= times:
            raise ProgrammingError("CREATE TABLE companies", {}, Exception('relation "companies" already exists'))
        real_create_all(*args, **kwargs)

    monkeypatch.setattr(session.Base.metadata, "create_all", create_all)
    return calls


def test_another_process_creating_a_table_first_does_not_disable_the_database(sqlite_engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _create_all_failing(1, monkeypatch)

    session.init_db()

    assert len(calls) == 2
    assert session.SessionLocal is not None
    assert session.engine is sqlite_engine


def test_a_database_that_keeps_failing_falls_back_to_memory(sqlite_engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _create_all_failing(99, monkeypatch)

    session.init_db()

    assert len(calls) == 3
    assert session.SessionLocal is None
    assert session.engine is None
