import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import clock, config
from app import engagement, notify, pipeline  # noqa: F401  (registers job handlers)
from app.db import Base, engine, session_scope
from app.jobs import Worker
from app.models import Setting
from app.routes import admin, public, webhooks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def init_db() -> None:
    Base.metadata.create_all(engine)
    with session_scope() as s:
        row = s.get(Setting, "clock_offset_seconds")
        clock.load(float(row.value) if row else 0.0)
        pipeline.seed(s)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    worker = Worker()
    if config.WORKER_ENABLED:
        worker.start()  # resumes any pending/expired-lease jobs left by a previous run
    yield
    worker.stop()


app = FastAPI(title="Alcovia Onboarding Engine", lifespan=lifespan)
app.include_router(webhooks.router)
app.include_router(admin.router)
app.include_router(public.router)

STATIC = Path(__file__).resolve().parent / "static"
app.mount("/admin", StaticFiles(directory=STATIC / "admin", html=True), name="admin")
app.mount("/static", StaticFiles(directory=STATIC / "public"), name="public-static")


@app.get("/")
def root():
    return RedirectResponse("/admin/")


@app.get("/healthz")
def healthz():
    return {"ok": True, "now": clock.now().isoformat()}
