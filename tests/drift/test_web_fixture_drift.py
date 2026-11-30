"""The web dev fixture (web/fixtures/graph.seed.json) vs the seed and openapi.yaml GraphSnapshot."""

import importlib.util
import json
from types import ModuleType

from drift.contract_tools import REPO, openapi, openapi_validator

FIXTURE = REPO / "web" / "fixtures" / "graph.seed.json"


def _builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "graph_fixture", REPO / "tools" / "graph_fixture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fixture_is_regenerated_from_the_seed() -> None:
    builder = _builder()
    assert FIXTURE.read_text(encoding="utf-8") == builder.render(), (
        "web/fixtures/graph.seed.json is stale: run `python tools/graph_fixture.py`"
    )


def test_fixture_matches_the_graph_snapshot_schema() -> None:
    schema = openapi()["components"]["schemas"]["GraphSnapshot"]
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))
    errors = [e.message for e in openapi_validator(schema).iter_errors(snapshot)]
    assert errors == []


def test_fixture_renders_date_tokens_at_the_pinned_clock() -> None:
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))
    launch = {v["version"]: v["text"] for v in snapshot["versions"] if v["decision_id"] == "D-004"}
    assert "January 20" in launch[1] and "February 10" in launch[2] and "February 24" in launch[3]
    assert not any("{{" in v["text"] for v in snapshot["versions"])
