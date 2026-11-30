"""Scenario suite S01 to S16 (ACCEPTANCE.md "Automated gates", item 3).

Each scenario in ``seed/golden-cases.json`` ``scenario_cases`` has one module here,
``test_sNN_<name>.py``, whose docstring copies the scenario's steps and expectations. Until the
issue that implements a scenario lands, its test is a placeholder marked
``pytest.mark.skip(reason="lands with DV-0XX")`` naming that issue.

Filling one in (the implementing issue's agent):

- Remove the skip marker and replace the placeholder body. Keep the module name and test name so
  the catalog check (``test_catalog.py``) and CI history stay stable; add more tests in the same
  module if the scenario needs them.
- Run against a real Postgres and Redis (the ``db_url``/``conn`` fixtures in ``tests/conftest.py``
  and ``REDIS_URL``). Fake Hindsight at the ``MemoryLayer`` protocol and never call a paid model:
  use recorded fixtures. Pin ``SEED_CLOCK=2026-12-02`` when loading the seed.
- CI (``.github/workflows/ci.yml``, job ``test``) runs this suite with the rest of pytest on every
  pull request and push to main.

Owners: S02, S03 DV-022; S16 DV-023; S11 DV-024; S12 DV-030; S13 DV-031; S09 DV-040;
S01, S04, S05, S07, S08, S14 DV-041; S06 DV-042; S10 DV-071; S15 DV-073.
"""
