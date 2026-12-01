"""The web dev fixtures (web/fixtures/graph.*.json) vs the seed and openapi.yaml GraphSnapshot."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from drift.contract_tools import REPO, openapi, openapi_validator

FIXTURE = REPO / "web" / "fixtures" / "graph.seed.json"
GHOSTS_FIXTURE = REPO / "web" / "fixtures" / "graph.ghosts.json"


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


def test_ghosts_fixture_is_regenerated_from_the_seed() -> None:
    builder = _builder()
    assert GHOSTS_FIXTURE.read_text(encoding="utf-8") == builder.render_ghosts(), (
        "web/fixtures/graph.ghosts.json is stale: run `python tools/graph_fixture.py`"
    )


@pytest.mark.parametrize("fixture", [FIXTURE, GHOSTS_FIXTURE], ids=["seed", "ghosts"])
def test_fixture_matches_the_graph_snapshot_schema(fixture: Path) -> None:
    schema = openapi()["components"]["schemas"]["GraphSnapshot"]
    snapshot = json.loads(fixture.read_text(encoding="utf-8"))
    errors = [e.message for e in openapi_validator(schema).iter_errors(snapshot)]
    assert errors == []


def test_fixture_renders_date_tokens_at_the_pinned_clock() -> None:
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))
    launch = {v["version"]: v["text"] for v in snapshot["versions"] if v["decision_id"] == "D-004"}
    assert "January 20" in launch[1] and "February 10" in launch[2] and "February 24" in launch[3]
    assert not any("{{" in v["text"] for v in snapshot["versions"])


def test_ghosts_fixture_holds_every_pending_ghost_shape() -> None:
    """Kinds and competition follow ghost-state-machine.md §2, so screenshots show each state."""
    snapshot = json.loads(GHOSTS_FIXTURE.read_text(encoding="utf-8"))
    seed = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert {k: v for k, v in snapshot.items() if k not in ("ghosts", "last_event_id")} == {
        k: v for k, v in seed.items() if k not in ("ghosts", "last_event_id")
    }
    current = {d["decision_id"]: d["current_version"] for d in snapshot["decisions"]}
    ghosts = snapshot["ghosts"]
    assert {g["status"] for g in ghosts} == {"pending"}
    assert {g["kind"] for g in ghosts} == {"revision", "cancellation", "new_decision"}
    by_id = {g["ghost_id"]: g for g in ghosts}
    for g in ghosts:
        if g["kind"] == "new_decision":
            assert g["target_decision_id"] is None and g["base_version"] is None
            assert g["proposed_title"] and g["competing_with"] == []
            continue
        assert g["base_version"] == current[g["target_decision_id"]]
        rivals = {
            o["ghost_id"]
            for o in ghosts
            if o is not g
            and o["kind"] != "new_decision"
            and o["target_decision_id"] == g["target_decision_id"]
        }
        assert set(g["competing_with"]) == rivals
        assert all(g["ghost_id"] in by_id[r]["competing_with"] for r in rivals)
    assert any(g["target_decision_id"] == "D-004" and g["kind"] == "revision" for g in ghosts)
    assert any(len(g["competing_with"]) == 1 for g in ghosts)
