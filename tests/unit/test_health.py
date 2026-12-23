from fastapi.testclient import TestClient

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
        for asset in ("inbox.css", "inbox.js"):
            path = f"/inbox-assets/{asset}"
            assert path in response.text
            assert client.get(path).status_code == 200
