"""The contract config and the variables it needs (DV-020), shared by every test that loads it."""

from pathlib import Path

CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "config.yaml"

ENV = {
    "PUBLIC_BASE_URL": "https://app.test",
    "CLASSIFIER_MODEL": "claude-haiku-5-5",
    "ADVERSARY_MODEL": "claude-haiku-5-5",
    "HINDSIGHT_URL": "http://hindsight.test:8888",
    "SLACK_CHANNEL_ID": "C0TEST",
}
