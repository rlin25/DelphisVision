"""Every scenario in seed/golden-cases.json has exactly one module in this package, and no module
names a scenario that does not exist."""

import json
from pathlib import Path

HERE = Path(__file__).parent
GOLDEN = HERE.parents[1] / "seed" / "golden-cases.json"


def test_one_module_per_scenario() -> None:
    cases = json.loads(GOLDEN.read_text(encoding="utf-8"))["scenario_cases"]
    expected = sorted(case["id"].lower() for case in cases)
    found = sorted(p.name.split("_")[1] for p in HERE.glob("test_s[0-9][0-9]_*.py"))
    assert found == expected
