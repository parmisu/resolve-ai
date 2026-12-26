from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.api.tickets import router as tickets_router
from app.config import get_settings

app = FastAPI(
    title="ResolveAI API",
    description="Customer support ticket management for TaskFlow.",
    version="0.1.0",
)


if allowed_origins := get_settings().inbox_allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )


class HealthResponse(BaseModel):
    status: str


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["Health"],
    summary="Check whether the API is running",
)
def health_check() -> HealthResponse:
    return HealthResponse(status="ok")


app.include_router(tickets_router)


INBOX_ASSETS = Path(__file__).with_name("frontend")
app.mount("/inbox-assets", StaticFiles(directory=INBOX_ASSETS), name="inbox-assets")


class InboxConfig(BaseModel):
    api_base_url: str


@app.get("/inbox-config", response_model=InboxConfig, include_in_schema=False)
def inbox_config(response: Response) -> InboxConfig:
    response.headers["Cache-Control"] = "no-store"
    return InboxConfig(api_base_url=get_settings().inbox_api_base_url)


@app.get("/inbox", include_in_schema=False)
def ticket_inbox() -> FileResponse:
    return FileResponse(INBOX_ASSETS / "inbox.html")
