"""DV-020: config loader with env substitution and validation.

Every case starts from the real contracts/config.yaml so the tests track the contract.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from config_values import CONTRACT, ENV
from fastapi.testclient import TestClient

from dv_api.config import Config, ConfigError, load_config, parse_config
from dv_api.main import app


def contract_data() -> dict[str, Any]:
    return yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))


def problems_for(mutate: Callable[[dict[str, Any]], None], env: dict[str, str] = ENV) -> list[str]:
    data = contract_data()
    mutate(data)
    with pytest.raises(ConfigError) as caught:
        parse_config(yaml.safe_dump(data), env, source="test.yaml")
    assert str(caught.value).startswith("Invalid configuration in test.yaml:\n")
    return caught.value.problems


def test_contract_config_loads_with_env_substituted() -> None:
    config = load_config(CONTRACT, ENV)
    assert isinstance(config, Config)
    assert config.app.public_base_url == "https://app.test"
    assert config.llm.classifier_model == "claude-haiku-5-5"
    prices = config.llm.prices_usd_per_mtok[config.llm.classifier_model]
    assert (prices.input, prices.output) == (0.10, 0.50)
    assert config.hindsight.base_url == "http://hindsight.test:8888"
    assert config.slack.channel_id == "C0TEST"
    assert config.app.api_base_path == "/delphisvision/api"
    assert config.classifier.candidates.mode == "recall"
    assert config.hindsight.retain.async_ is True
    assert config.budget.global_daily_usd == 5.0


def test_config_path_comes_from_environment() -> None:
    config = load_config(env={**ENV, "DV_CONFIG_PATH": str(CONTRACT)})
    assert config.seed.seed_bank_id == "dv-seed"


def test_unset_and_empty_variables_are_each_named_once() -> None:
    env = {**ENV, "CLASSIFIER_MODEL": ""}
    del env["HINDSIGHT_URL"]
    with pytest.raises(ConfigError) as caught:
        load_config(CONTRACT, env)
    assert caught.value.problems == [
        "llm.classifier_model: environment variable CLASSIFIER_MODEL is not set",
        "hindsight.base_url: environment variable HINDSIGHT_URL is not set",
    ]


def test_substitution_inside_a_longer_string() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["seed"]["path"] = "${SEED_DIR}/seed.json"

    data = contract_data()
    mutate(data)
    config = parse_config(yaml.safe_dump(data), {**ENV, "SEED_DIR": "/srv/seed"})
    assert config.seed.path == "/srv/seed/seed.json"


def test_invalid_placeholder_name() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["seed"]["path"] = "${not valid}"

    assert problems_for(mutate) == ["seed.path: invalid environment variable name ${not valid}"]


def test_environment_values_are_never_echoed() -> None:
    secret_looking = "xoxb-should-not-appear"
    env = {**ENV, "HINDSIGHT_URL": secret_looking}
    with pytest.raises(ConfigError) as caught:
        load_config(CONTRACT, env)
    assert secret_looking not in str(caught.value)
    assert "hindsight.base_url" in str(caught.value)
    assert "value comes from the environment" in str(caught.value)


def test_wrong_type_out_of_range_and_bad_enum() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["review"]["ghost_ttl_seconds"] = "600"
        data["classifier"]["floor"] = 1.5
        data["classifier"]["candidates"]["mode"] = "everything"
        data["budget"]["per_session_usd"] = 0

    problems = problems_for(mutate)
    assert problems == [
        "classifier.floor: Input should be less than or equal to 1 (got 1.5)",
        "classifier.candidates.mode: Input should be 'recall' or 'all_active' (got 'everything')",
        "review.ghost_ttl_seconds: Input should be a valid integer (got '600')",
        "budget.per_session_usd: Input should be greater than 0 (got 0)",
    ]


def test_missing_and_unknown_keys() -> None:
    def mutate(data: dict[str, Any]) -> None:
        del data["rate_limits"]["messages_per_session_per_hour"]
        data["sandbox"]["idle_ttl"] = 3600
        del data["monitoring"]

    assert problems_for(mutate) == [
        "sandbox.idle_ttl: unknown key",
        "rate_limits.messages_per_session_per_hour: required key is missing",
        "monitoring: required key is missing",
    ]


def test_floor_above_auto_apply() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["classifier"]["floor"] = 0.95

    assert problems_for(mutate) == [
        "classifier: floor (0.95) must not be greater than auto_apply (0.9)"
    ]


@pytest.mark.parametrize(
    ("variables", "names"),
    [
        (["CLASSIFIER_MODEL"], "classifier_model"),
        (["ADVERSARY_MODEL"], "adversary_model"),
        (["CLASSIFIER_MODEL", "ADVERSARY_MODEL"], "classifier_model, adversary_model"),
    ],
)
def test_every_configured_model_needs_a_price(variables: list[str], names: str) -> None:
    env = {**ENV, **dict.fromkeys(variables, "unpriced-model-id")}
    with pytest.raises(ConfigError) as caught:
        load_config(CONTRACT, env)
    assert caught.value.problems == [f"llm: no prices_usd_per_mtok entry for {names}"]


def test_prices_must_be_positive_and_complete() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["llm"]["prices_usd_per_mtok"]["claude-haiku-5-5"] = {"input": 0}

    path = "llm.prices_usd_per_mtok.claude-haiku-5-5"
    assert problems_for(mutate) == [
        f"{path}.input: Input should be greater than 0 (got 0)",
        f"{path}.output: required key is missing",
    ]


def test_paths_must_sit_under_base_path() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["app"]["api_base_path"] = "/api"

    assert problems_for(mutate) == ["app: api_base_path must sit under base_path '/delphisvision'"]


def test_cookie_path_must_match_base_path() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["sessions"]["cookie_path"] = "/"

    problems = problems_for(mutate)
    assert len(problems) == 1
    assert problems[0].startswith("sessions.cookie_path: String should match pattern")


@pytest.mark.parametrize("key", ["bot_token_env", "signing_secret_env"])
@pytest.mark.parametrize("pasted", ["fake-token", "fake-Token-Not-Real", "0fake1Secret2"])
def test_secret_env_names_must_be_names_and_are_never_echoed(key: str, pasted: str) -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["slack"][key] = pasted

    assert problems_for(mutate) == [
        f"slack.{key}: must be the name of an environment variable (value not shown)"
    ]


def test_infinite_numbers_are_rejected() -> None:
    def mutate(data: dict[str, Any]) -> None:
        data["budget"]["global_daily_usd"] = float("inf")

    assert problems_for(mutate) == [
        "budget.global_daily_usd: Input should be a finite number (got inf)"
    ]


def test_invalid_yaml_date_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="not valid YAML: month must be in 1..12"):
        parse_config("seed: 2026-99-99", ENV)


def test_file_that_is_not_utf8(tmp_path: Path) -> None:
    bad = tmp_path / "config.yaml"
    bad.write_bytes(b"app: \xff\xfe")
    with pytest.raises(ConfigError, match="file is not valid UTF-8"):
        load_config(bad, ENV)


def test_not_yaml_and_not_a_mapping() -> None:
    with pytest.raises(ConfigError, match="not valid YAML"):
        parse_config("app: [unclosed", ENV)
    with pytest.raises(ConfigError, match="top level must be a mapping"):
        parse_config("- a\n- b\n", ENV)


def test_missing_file() -> None:
    with pytest.raises(ConfigError, match="cannot read file: No such file or directory"):
        load_config(Path("/nonexistent/config.yaml"), ENV)


def test_startup_loads_config(config_env: None) -> None:
    with TestClient(app) as client:
        assert client.get("/delphisvision/api/healthz").status_code == 200
        assert app.state.config.slack.channel_id == "C0TEST"


def test_bad_config_fails_startup_with_clear_message(
    config_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SLACK_CHANNEL_ID")
    with pytest.raises(ConfigError), TestClient(app):
        pass
    err = capsys.readouterr().err
    assert f"Startup aborted. Invalid configuration in {CONTRACT}:" in err
    assert "slack.channel_id: environment variable SLACK_CHANNEL_ID is not set" in err


def test_startup_rejects_an_api_base_path_the_app_does_not_serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = contract_data()
    data["app"]["api_base_path"] = "/delphisvision/backend"
    bad = tmp_path / "config.yaml"
    bad.write_text(yaml.safe_dump(data), encoding="utf-8")
    for name, value in {**ENV, "DV_CONFIG_PATH": str(bad)}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError), TestClient(app):
        pass
    assert "app.api_base_path must be '/delphisvision/api'" in capsys.readouterr().err
