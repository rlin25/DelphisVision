"""API responses vs contracts/openapi.yaml.

The real app is checked statically (declared routes and models) on every run. Tests that call
contract routes use ContractClient, which checks every response at runtime. The toy apps below
prove both checks fail when a response diverges.
"""

import json
from typing import Literal

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from jsonschema import Draft202012Validator
from pydantic import BaseModel

from drift.contract_tools import (
    API_PREFIX,
    ContractClient,
    ContractDriftError,
    _openapi_root,
    app_drift,
    match_path,
    oas_to_jsonschema,
    openapi,
    response_errors,
)
from dv_api.main import app as real_app

# ---------------------------------------------------------------------------
# The contract itself is usable
# ---------------------------------------------------------------------------


def _refs(node: object) -> list[str]:
    if isinstance(node, dict):
        found = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
        return found + [r for v in node.values() for r in _refs(v)]
    if isinstance(node, list):
        return [r for v in node for r in _refs(v)]
    return []


def test_every_ref_resolves() -> None:
    schemas = openapi()["components"]["schemas"]
    for ref in _refs(openapi()):
        assert ref.startswith("#/components/schemas/"), ref
        assert ref.rsplit("/", 1)[1] in schemas, f"dangling {ref}"


def test_every_schema_is_valid_json_schema() -> None:
    for schema in openapi()["components"]["schemas"].values():
        Draft202012Validator.check_schema({**_openapi_root(), **oas_to_jsonschema(schema)})


def test_path_templates_match_concrete_paths() -> None:
    assert match_path(f"{API_PREFIX}/decisions/D-004") == "/decisions/{decision_id}"
    assert match_path(f"{API_PREFIX}/messages/abc/retry") == "/messages/{message_id}/retry"
    assert match_path(f"{API_PREFIX}/live/decisions/D-004") == "/live/decisions/{decision_id}"
    assert match_path(f"{API_PREFIX}/live/graph") == "/live/graph"
    assert match_path(f"{API_PREFIX}/nope") is None


# Sandbox reads answer "no active session" with an Error body; /events can also be unavailable.
ERROR_RESPONSES = [
    ("/graph", 404, "not_found"),
    ("/usage", 404, "not_found"),
    ("/events", 404, "not_found"),
    ("/events", 503, "unavailable"),
    ("/live/graph", 404, "not_found"),
    ("/live/decisions/D-004", 404, "not_found"),
    ("/live/events", 404, "not_found"),
    ("/live/events", 503, "unavailable"),
]


@pytest.mark.parametrize(("path", "status", "code"), ERROR_RESPONSES)
def test_error_responses_accept_an_error_body(path: str, status: int, code: str) -> None:
    body = json.dumps({"code": code, "message": "why"}).encode()
    url = f"{API_PREFIX}{path}"
    assert response_errors("GET", url, status, "application/json", body) == []


@pytest.mark.parametrize(("path", "status", "code"), ERROR_RESPONSES)
def test_error_responses_reject_a_malformed_body(path: str, status: int, code: str) -> None:
    url = f"{API_PREFIX}{path}"
    for bad in ({"code": code}, {"message": "why"}, {"code": "exploded", "message": "why"}):
        body = json.dumps(bad).encode()
        assert response_errors("GET", url, status, "application/json", body), bad
    assert response_errors("GET", url, status, "application/json", b"not json")
    assert response_errors("GET", url, status, "text/plain", b"why")


def test_post_messages_documents_no_active_session() -> None:
    url = f"{API_PREFIX}/messages"
    body = json.dumps({"code": "not_found", "message": "why"}).encode()
    assert response_errors("POST", url, 404, "application/json", body) == []
    assert response_errors("POST", url, 404, "application/json", b'{"code": "not_found"}')


def test_decision_404_covers_no_active_session() -> None:
    url = f"{API_PREFIX}/decisions/D-004"
    body = json.dumps({"code": "not_found", "message": "why"}).encode()
    assert response_errors("GET", url, 404, "application/json", body) == []


# ---------------------------------------------------------------------------
# The real app
# ---------------------------------------------------------------------------


def test_live_routes_are_read_only() -> None:
    """The unlisted /live page only reads the owner sandbox: no write route, no review route."""
    live = {t: item for t, item in openapi()["paths"].items() if t.startswith("/live/")}
    assert set(live) == {"/live/graph", "/live/events", "/live/decisions/{decision_id}"}
    assert all(set(item) == {"get"} for item in live.values()), live


def test_real_app_routes_and_models_match_contract() -> None:
    assert app_drift(real_app) == []


def test_real_app_serves_contract_routes_only_under_the_api_prefix() -> None:
    contract_paths = set(openapi()["paths"])
    for route in real_app.routes:
        path = getattr(route, "path", "")
        bare = path.removeprefix("/delphisvision/api")
        assert not (bare in contract_paths and not path.startswith(API_PREFIX)), path


# ---------------------------------------------------------------------------
# Proof that divergence fails: toy apps
# ---------------------------------------------------------------------------


# Optional but not nullable in the contract: annotate the plain type with a None default (and
# serialize with response_model_exclude_none). `float | None` would let the code send null.
class Usage(BaseModel):
    used_usd: float
    limit_usd: float
    fraction_used: float = None  # type: ignore[assignment]
    state: Literal["ok", "near_cap", "at_capacity"]
    messages_remaining_estimate: int = None  # type: ignore[assignment]
    global_state: Literal["ok", "at_capacity"] = None  # type: ignore[assignment]


class UsageMissingField(BaseModel):
    used_usd: float
    state: Literal["ok", "near_cap", "at_capacity"]


class UsageExtraEnum(Usage):
    state: Literal["ok", "near_cap", "at_capacity", "exploded"]  # type: ignore[assignment]


class UsageNullable(Usage):
    used_usd: float | None  # type: ignore[assignment]


def _toy_app(model: type[BaseModel]) -> FastAPI:
    toy = FastAPI()

    @toy.get(f"{API_PREFIX}/usage", response_model=model)
    def usage() -> dict[str, object]:
        return {"used_usd": 0.1, "limit_usd": 1.0, "state": "ok"}

    return toy


def test_static_check_passes_a_matching_model() -> None:
    assert app_drift(_toy_app(Usage)) == []


def test_static_check_catches_a_missing_field() -> None:
    errors = app_drift(_toy_app(UsageMissingField))
    assert "GET /usage 200.limit_usd: in contract, missing in code" in errors


def test_static_check_catches_an_enum_divergence() -> None:
    assert any("GET /usage 200.state: enum" in e for e in app_drift(_toy_app(UsageExtraEnum)))


def test_static_check_catches_a_null_the_contract_forbids() -> None:
    assert "GET /usage 200.used_usd: nullable in code only" in app_drift(_toy_app(UsageNullable))


def test_static_check_catches_an_undocumented_route_and_status() -> None:
    toy = FastAPI()

    @toy.get(f"{API_PREFIX}/secret")
    def secret() -> dict[str, str]:
        return {}

    @toy.get(f"{API_PREFIX}/health", responses={418: {"description": "teapot"}})
    def health() -> dict[str, str]:
        return {}

    errors = app_drift(toy)
    assert f"{API_PREFIX}/secret: route is not in contracts/openapi.yaml" in errors
    assert "GET /health: status 418 is not in contracts/openapi.yaml" in errors


def test_static_check_catches_a_request_body_divergence() -> None:
    class ReviewIn(BaseModel):
        action: Literal["approve"]  # contract also allows reject
        transaction_id: str
        origin: Literal["external", "system"]
        actor_id: str  # contract: optional

    toy = FastAPI()

    @toy.post(f"{API_PREFIX}/reviews/{{ghost_id}}")
    def review(ghost_id: str, body: ReviewIn) -> None:
        return None

    errors = app_drift(toy)
    assert any("request.action: enum" in e for e in errors), errors
    assert any("request.actor_id: required in one side only" in e for e in errors), errors


def _runtime_app(body: object, status: int = 200) -> ContractClient:
    toy = FastAPI()

    @toy.get(f"{API_PREFIX}/usage")
    def usage() -> JSONResponse:
        return JSONResponse(body, status_code=status)

    @toy.get(f"{API_PREFIX}/undocumented")
    def undocumented() -> dict[str, str]:
        return {}

    return ContractClient(toy)


def test_runtime_check_passes_a_valid_response() -> None:
    _runtime_app({"used_usd": 0, "limit_usd": 1, "state": "near_cap"}).get(f"{API_PREFIX}/usage")


@pytest.mark.parametrize(
    "body",
    [
        {"used_usd": 0, "state": "ok"},  # missing required field
        {"used_usd": 0, "limit_usd": 1, "state": "exploded"},  # value outside the enum
        {"used_usd": "0", "limit_usd": 1, "state": "ok"},  # wrong type
    ],
)
def test_runtime_check_catches_a_divergent_body(body: object) -> None:
    with pytest.raises(ContractDriftError):
        _runtime_app(body).get(f"{API_PREFIX}/usage")


def test_runtime_check_catches_a_bad_timestamp() -> None:
    def errors(value: str) -> list[str]:
        body = json.dumps({"last_synthetic_check": value}).encode()
        return response_errors("GET", f"{API_PREFIX}/health", 200, "application/json", body)

    assert errors("2026-12-02T10:00:00.123456+00:00") == []
    assert errors("2026-12-02T10:00:00")  # no UTC offset


def test_runtime_check_catches_an_undocumented_status_and_path() -> None:
    client = _runtime_app({"used_usd": 0, "limit_usd": 1, "state": "ok"}, status=201)
    with pytest.raises(ContractDriftError, match="status is not documented"):
        client.get(f"{API_PREFIX}/usage")
    with pytest.raises(ContractDriftError, match="path is not in contracts/openapi.yaml"):
        client.get(f"{API_PREFIX}/undocumented")


def test_every_429_has_an_error_body_and_retry_after() -> None:
    """DV-072: every rate or capacity refusal answers the same way."""
    found = []
    for template, item in openapi()["paths"].items():
        for method, operation in item.items():
            response = operation.get("responses", {}).get("429")
            if response is None:
                continue
            found.append(f"{method} {template}")
            schema = response["content"]["application/json"]["schema"]
            assert schema == {"$ref": "#/components/schemas/Error"}, template
            assert response["headers"]["Retry-After"]["schema"] == {"type": "integer"}, template
    assert {"post /reviews/{ghost_id}", "post /messages/{message_id}/retry"} <= set(found)
