"""The drawer's dev fixture (web/fixtures/decisions.seed.json) vs the seed and openapi.yaml
DecisionDetail."""

import importlib.util
import json
from types import ModuleType

from drift.contract_tools import REPO, openapi, openapi_validator

FIXTURE = REPO / "web" / "fixtures" / "decisions.seed.json"


def _builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "detail_fixture", REPO / "tools" / "detail_fixture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_detail_fixture_is_regenerated_from_the_seed() -> None:
    assert FIXTURE.read_text(encoding="utf-8") == _builder().render(), (
        "web/fixtures/decisions.seed.json is stale: run `python tools/detail_fixture.py`"
    )


def test_every_detail_matches_the_decision_detail_schema() -> None:
    schema = openapi()["components"]["schemas"]["DecisionDetail"]
    details = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert len(details) >= 20
    for decision_id, detail in details.items():
        errors = [e.message for e in openapi_validator(schema).iter_errors(detail)]
        assert errors == [], decision_id
        assert detail["decision"]["decision_id"] == decision_id


def test_detail_versions_match_the_graph_fixture() -> None:
    details = json.loads(FIXTURE.read_text(encoding="utf-8"))
    graph = json.loads((REPO / "web" / "fixtures" / "graph.seed.json").read_text(encoding="utf-8"))
    by_decision: dict[str, list[dict[str, object]]] = {}
    for v in graph["versions"]:
        by_decision.setdefault(v["decision_id"], []).append(v)
    for decision_id, detail in details.items():
        assert detail["versions"] == by_decision[decision_id]
