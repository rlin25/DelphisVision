#!/usr/bin/env python3
"""Run the Day-0 Hindsight spike.

  python3 spike/run_spike.py                 # all steps S0..S10, then write spike-results.md
  python3 spike/run_spike.py s05 s07         # selected steps
  python3 spike/run_spike.py --phase s11     # outage drill, after breaking the LLM key (set SPIKE_RUN to the earlier run id)
  python3 spike/run_spike.py --keep          # do not delete spike banks afterwards

Environment: HINDSIGHT_URL (default http://localhost:8888), HINDSIGHT_API_KEY, SPIKE_MODE (verbatim|concise),
PRICE_IN_PER_MTOK, PRICE_OUT_PER_MTOK, SPIKE_RUN, SPIKE_OUT, SPIKE_REPORT.
"""
import argparse
import os
import re
import sys
import time
import traceback

import common
import report
import steps

ORDER = [
    ("s00", steps.s00_discover),
    ("s01", steps.s01_boot),
    ("s02", steps.s02_s03_modes),      # covers S2 and S3
    ("s04", steps.s04_metadata),
    ("s05", steps.s05_recall),         # builds the seed bank, then recall quality
    ("s06", steps.s06_consolidation),
    ("s07", steps.s07_clone),
    ("s08", steps.s08_delete),
    ("s09", steps.s09_load),
    ("s10", steps.s10_cost),
]


def cleanup():
    r = common.call("GET", "/banks")
    ids = set(re.findall(re.escape(common.PREFIX) + r"[\w-]+", r.raw or ""))
    for b in sorted(ids):
        common.call("DELETE", f"/banks/{b}")
    common.say(f"cleanup: removed {len(ids)} spike banks")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("steps", nargs="*")
    ap.add_argument("--phase", choices=["s11"])
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()

    common.say(f"run {common.RUN}  server {common.BASE}  output {common.OUT}")
    wait = float(os.environ.get("SPIKE_BOOT_WAIT", "20"))
    end = time.time() + wait
    while True:
        probe = common.call("GET", "/health/ready", base=common.BASE, timeout=5)
        if probe.status != 0 or time.time() >= end:
            break
        time.sleep(2)
    if probe.status == 0:
        common.say(f"Cannot reach Hindsight at {common.BASE} ({probe.raw}).\n"
                   "Start it (see spike/README.md) or set HINDSIGHT_URL, then run again. Nothing was changed.")
        return 2
    if a.phase == "s11":
        todo = [("s11", steps.s11_failure)]
    elif a.steps:
        wanted = {s.lower() for s in a.steps}
        todo = [(n, f) for n, f in ORDER if n in wanted]
    else:
        todo = ORDER

    for name, fn in todo:
        common.say(f"--- {name}")
        try:
            fn()
        except Exception:
            common.record("ERRORS", name, traceback.format_exc())
            common.say(f"{name} crashed; traceback saved in results.json")

    path = report.write_report()
    common.say(f"report: {path}")
    if not a.keep and not a.phase and not a.steps:
        cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
