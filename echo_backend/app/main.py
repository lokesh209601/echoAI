from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.routers import journal, journal_ws
from app.core.config import settings

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="AI-powered conversational mental wellness diary backend.",
)

Path(settings.media_dir).mkdir(parents=True, exist_ok=True)
app.mount(settings.media_url_prefix, StaticFiles(directory=settings.media_dir), name="media")
demo_dir = Path(__file__).resolve().parent.parent / "demo"
app.mount("/demo", StaticFiles(directory=str(demo_dir), html=True), name="demo")
app.include_router(journal.router, prefix="/api/v1/journal", tags=["Journal"])
app.include_router(journal_ws.router, prefix="/api/v1/journal", tags=["JournalWS"])


@app.get("/", tags=["Health"])
async def root() -> dict[str, str]:
    return {"message": "Echo backend is running", "docs": "/docs", "health": "/health", "demo": "/demo"}


@app.get("/health", tags=["Health"])
async def healthcheck() -> dict[str, str]:
    return {"status": "ok"}
