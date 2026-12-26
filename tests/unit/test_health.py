import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import main
from app.config import Settings
from app.main import app


def test_health_endpoint():
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_inbox_shell_serves_its_assets():
    with TestClient(app) as client:
        response = client.get("/inbox")
        assert response.status_code == 200
        for asset in (
            "inbox.css",
            "inbox-api.js",
            "inbox.js",
            "inbox-review.js",
            "inbox-analytics.js",
        ):
            path = f"/inbox-assets/{asset}"
            assert path in response.text
            assert client.get(path).status_code == 200


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("", ""),
        ("/gateway/", "/gateway"),
        ("http://127.0.0.1:8001/", "http://127.0.0.1:8001"),
    ],
)
def test_inbox_config_exposes_only_the_configured_base(
    monkeypatch, configured, expected
):
    monkeypatch.setenv("INBOX_API_BASE_URL", configured)
    settings = Settings()
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    with TestClient(app) as client:
        response = client.get("/inbox-config")
    assert response.status_code == 200
    assert response.json() == {"api_base_url": expected}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "base",
    [
        "//api.example.com",
        "https://u:p@api.example.com",
        "http://api.example.com",
        "/../api",
        "/api?key=value",
    ],
)
def test_inbox_config_rejects_unsafe_bases(base):
    with pytest.raises(ValidationError):
        Settings(inbox_api_base_url=base)
