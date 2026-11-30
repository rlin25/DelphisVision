from fastapi.testclient import TestClient

from dv_api.main import app

client = TestClient(app)


def test_healthz_is_served_under_base_path() -> None:
    response = client.get("/delphisvision/api/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_routes_are_not_served_outside_base_path() -> None:
    assert client.get("/healthz").status_code == 404
    assert client.get("/api/healthz").status_code == 404
