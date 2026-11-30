"""MediaPulse — Plex monitoring, library analytics, and notifications."""
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import db, update_check
from .api import router
from .auth import Auth
from .config import DATA_DIR, ensure_data_dir
from .poller import activity_poller, auto_sync_scheduler, health_monitor, newsletter_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

STATIC_DIR = Path(__file__).parent.parent / "static"

auth = Auth("MediaPulse", DATA_DIR, "MEDIAPULSE")


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_data_dir()
    auth.load()
    await db.get_db()
    tasks = [
        asyncio.create_task(activity_poller.run()),
        asyncio.create_task(health_monitor.run()),
        asyncio.create_task(newsletter_scheduler.run()),
        asyncio.create_task(auto_sync_scheduler.run()),
        asyncio.create_task(update_check.run()),
    ]
    yield
    for t in tasks:
        t.cancel()
    await db.close_db()


# API docs off: they advertise every endpoint to anyone who asks
app = FastAPI(title="MediaPulse", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
auth.install(app)
app.include_router(router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")
