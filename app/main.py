"""FastAPI surface: webhook for the two events plus the learner cancel endpoint."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from acad.config import Settings
from acad.consumers.academy_session_change import handle_event
from acad.db import make_engine, make_session_factory
from acad.events import EventFormatError
from acad.mocks.activity_module import ActivityStub
from acad.mocks.notifier import NotificationStub
from acad.models import AcademySession
from acad.services.learner_cancel import CancelRejected, cancel_enrollment

# Composition root. In production both stubs are swapped for the real clients.
activity_client = ActivityStub()
notifier_client = NotificationStub()


def create_app(*, settings: Settings | None = None, require_database: bool = True) -> FastAPI:
    """Build the ASGI app with one startup-validated, process-wide engine.

    Settings are resolved once at composition time. Tests can inject Settings and
    set require_database=False when they deliberately provide a SQLite test URL;
    the normal service app fails during startup, never on the first request.
    """
    runtime = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if require_database and not runtime.database_url.strip():
            raise RuntimeError("ACAD_DATABASE_URL is required at service startup")
        engine = None
        if runtime.database_url.strip():
            engine = make_engine(runtime.database_url)
            application.state.engine = engine
            application.state.session_factory = make_session_factory(engine)
        try:
            yield
        finally:
            if engine is not None:
                engine.dispose()

    application = FastAPI(title="academy-session-change", version="1.0.0", lifespan=lifespan)
    application.state.settings = runtime
    return application


app = create_app()


class EventEnvelope(BaseModel):
    event_id: str = Field(min_length=1, max_length=64)
    event_type: str
    session_id: str
    org_id: str
    occurred_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)


class CancelRequest(BaseModel):
    learner_id: uuid.UUID


def get_db(request: Request):
    factory = request.app.state.session_factory
    db = factory()
    try:
        yield db
    finally:
        db.close()


@app.get("/health")
def health() -> dict:
    return {"ok": True, "service": "academy-session-change"}


@app.post("/internal/events/academy")
def receive_event(request: Request, env: EventEnvelope, db: Session = Depends(get_db)) -> dict:
    try:
        result = handle_event(
            db,
            env.model_dump(),
            activity=activity_client,
            notifier=notifier_client,
            settings=request.app.state.settings,
            now=datetime.now(timezone.utc),
        )
    except EventFormatError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    status = 200 if result.outcome == "processed" else 208
    return {"outcome": result.outcome, "event_id": result.event_id, "stats": result.stats, "status": status}


@app.post("/api/v1/sessions/{session_id}/cancel")
def cancel(session_id: uuid.UUID, body: CancelRequest, db: Session = Depends(get_db)) -> dict:
    try:
        out = cancel_enrollment(
            db,
            learner_id=body.learner_id,
            session_id=session_id,
            now=datetime.now(timezone.utc),
        )
        db.commit()
    except CancelRejected as exc:
        db.rollback()
        raise HTTPException(status_code=exc.http_status, detail={"code": exc.code}) from exc
    return {
        "enrollment_id": str(out.enrollment_id),
        "status": out.status,
        "used_free_window": out.used_free_window,
        "refund_written": out.refund_written,
        "cancel_deadline": out.cancel_deadline.isoformat(),
    }


@app.get("/api/v1/sessions/{session_id}/free-cancel-window")
def free_cancel_window(session_id: uuid.UUID, db: Session = Depends(get_db)) -> dict:
    session = db.get(AcademySession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail={"code": "SESSION_NOT_FOUND"})
    until = session.free_cancel_until
    return {"session_id": str(session.id), "free_cancel_until": until.isoformat() if until else None}
