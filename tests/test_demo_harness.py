"""DV-052: the local demo harness (``tools/demo/serve.py``) fakes only behind ``DV_DEMO=1``.

The recording itself is reviewed by the owner (docs/checkpoint/README.md). These tests pin the
parts of the harness that must never drift: it refuses to start without the flag, its classifier
replies are the golden cases' recorded outputs, and its fake Slack never reaches the network.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from dv_api.classifier import ModelRequest

REPO = Path(__file__).resolve().parents[1]


def _serve() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dv_demo_serve", REPO / "tools/demo/serve.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


serve = _serve()


def _request(text: str) -> ModelRequest:
    return ModelRequest(model="m", system="s", user="u", max_tokens=200, message_text=text)


def test_refuses_to_start_without_the_demo_flag() -> None:
    with pytest.raises(SystemExit, match="DV_DEMO=1"):
        serve.require_demo_flag({})
    with pytest.raises(SystemExit):
        serve.require_demo_flag({"DV_DEMO": "true"})
    serve.require_demo_flag({"DV_DEMO": "1"})


def test_classifier_replays_golden_outputs_and_drops_anything_else() -> None:
    client = serve.DemoModelClient(serve.golden_replies())
    reply = client.complete(_request("Actually, let's push the launch back a month"))
    out = json.loads(reply.text)
    assert (out["label"], out["target_decision_id"]) == ("revision", "D-004")
    assert json.loads(client.complete(_request("anyone want lunch?")).text)["label"] == (
        "not_decision"
    )


def test_fake_slack_records_and_answers_like_slack() -> None:
    slack = serve.FakeSlack()
    posted = slack.call("chat.postMessage", {"channel": "C0TEST", "text": "Review"})
    assert posted["ok"] and posted["channel"] == "C0TEST" and posted["ts"]
    updated = slack.call("chat.update", {"channel": "C0TEST", "ts": posted["ts"], "text": "Done"})
    assert updated["ts"] == posted["ts"]
    assert [c["method"] for c in slack.calls] == ["chat.postMessage", "chat.update"]


def test_demo_secret_matches_the_recorder() -> None:
    recorder = (REPO / "tools/demo/record.mjs").read_text(encoding="utf-8")
    assert f'"{serve.DEMO_SIGNING_SECRET}"' in recorder
    assert "/live" in recorder and "dv_session" not in recorder
