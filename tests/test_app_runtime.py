"""Service startup validation and process-wide engine lifecycle."""

from __future__ import annotations

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.main as main
from acad.config import Settings
from acad.db import make_engine


def test_service_startup_requires_database_url(monkeypatch):
    monkeypatch.delenv("ACAD_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="ACAD_DATABASE_URL is required at service startup"):
        with TestClient(main.create_app()):
            pass


def test_engine_is_reused_for_requests_and_disposed_at_shutdown(monkeypatch, tmp_path):
    url = "sqlite+pysqlite:///" + str(tmp_path / "app.db")
    engine = make_engine(url)
    calls = {"made": 0, "disposed": 0}
    original_dispose = engine.dispose

    def tracked_engine(_url):
        calls["made"] += 1
        return engine

    def tracked_dispose(*args, **kwargs):
        calls["disposed"] += 1
        return original_dispose(*args, **kwargs)

    monkeypatch.setattr(main, "make_engine", tracked_engine)
    monkeypatch.setattr(engine, "dispose", tracked_dispose)
    application = main.create_app(settings=Settings(database_url=url))

    @application.get("/_test/db")
    def db_identity(request: Request, db: Session = Depends(main.get_db)) -> dict:
        assert db.get_bind() is engine
        return {"engine_id": id(request.app.state.engine)}

    with TestClient(application) as client:
        first = client.get("/_test/db")
        second = client.get("/_test/db")
    assert first.status_code == second.status_code == 200
    assert first.json()["engine_id"] == second.json()["engine_id"]
    assert calls == {"made": 1, "disposed": 1}
