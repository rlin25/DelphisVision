"""Delphi's Vision API (DV-012 stub).

Every route is served under BASE_PATH so the same URLs work behind Caddy
(which forwards /delphisvision/api/* unchanged) and when the container is hit
directly. Contract routes from contracts/openapi.yaml will mount at
BASE_PATH + "/v1" in later issues.
"""

from fastapi import APIRouter, FastAPI

BASE_PATH = "/delphisvision/api"

app = FastAPI(
    title="Delphi's Vision API",
    docs_url=f"{BASE_PATH}/docs",
    openapi_url=f"{BASE_PATH}/openapi.json",
    redoc_url=None,
)

router = APIRouter(prefix=BASE_PATH)


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """Process liveness for Compose healthchecks. Not the contract's /v1/health panel."""
    return {"status": "ok"}


app.include_router(router)
