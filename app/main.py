from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.api.tickets import router as tickets_router

app = FastAPI(
    title="ResolveAI API",
    description="Customer support ticket management for TaskFlow.",
    version="0.1.0",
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


@app.get("/inbox", include_in_schema=False)
def ticket_inbox() -> FileResponse:
    return FileResponse(INBOX_ASSETS / "inbox.html")
