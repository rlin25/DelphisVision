"""Turn out/results.json into spike-results.md with pass or fail per experiment and a config.yaml recommendation."""
import os
import pathlib
import time

from common import RUN, ROOT, results

REPORT = pathlib.Path(os.environ.get("SPIKE_REPORT", ROOT / "spike-results.md"))


def verdict(ok):
    return "n/a" if ok is None else ("PASS" if ok else "FAIL")


def g(r, *path):
    cur = r
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def lt(v, limit):
    return None if v is None else v < limit


def write_report():
    r = results()
    rows, rec = [], {}

    # S1
    ram = g(r, "S1", "ram_mb_idle")
    ready = g(r, "S1", "ready")
    ok = None if ready is None else (ready and (ram is None or ram < 3072))
    rows.append(("S1", "Runs on the box, idle RAM under 3 GB", f"ready={ready}, idle RAM {ram if ram is None else round(ram)} MB" + (" (docker not visible)" if ram is None else ""), ok))

    # S2
    s2v, s2c = g(r, "S2", "verbatim"), g(r, "S2", "concise")
    rows.append(("S2", "Bank config persists (verbatim mode)", f"verbatim ok={g(s2v or {}, 'ok')}, concise ok={g(s2c or {}, 'ok')}; create/config body index {g(s2v or {}, 'create_body_index')}/{g(s2v or {}, 'config_body_index')}", None if s2v is None else bool(s2v.get("ok"))))

    # S3
    v3, c3 = g(r, "S3", "verbatim"), g(r, "S3", "concise")
    def s3txt(x):
        return "not run" if not x else f"{x['retain_ok']}/{x['of']} ok, median {x['median_ms']} ms, LLM calls/retain {x['mean_llm_calls']}, tokens in/out {x['mean_tokens_in']}/{x['mean_tokens_out']}"
    rows.append(("S3", "Retain cost per mode", f"verbatim: {s3txt(v3)}; concise: {s3txt(c3)}", None))
    seed_mode = g(r, "S5", "seed_build", "mode")
    if v3 and c3 and s2v and s2v.get("ok"):
        v_tokens = (v3.get("mean_tokens_in") or 0) + (v3.get("mean_tokens_out") or 0)
        c_tokens = (c3.get("mean_tokens_in") or 0) + (c3.get("mean_tokens_out") or 0)
        v_calls, c_calls = v3.get("mean_llm_calls"), c3.get("mean_llm_calls")
        cheaper = (v_calls is not None and c_calls is not None and v_calls < c_calls) or v_tokens < c_tokens
        rec["retain.extraction_mode"] = "verbatim" if cheaper else "concise"
        if not cheaper:
            rec["# extraction note"] = "verbatim saves nothing here, so concise is recommended for fact quality"
        if seed_mode and seed_mode != rec["retain.extraction_mode"]:
            rec["# rerun needed"] = f"S5, S6, S7 ran on a {seed_mode} seed bank; rerun them with SPIKE_MODE={rec['retain.extraction_mode']}"
    else:
        rec["retain.extraction_mode"] = "verbatim  # unverified: S2 or S3 incomplete"

    # S4
    best = g(r, "S4", "best_field")
    prefix = g(r, "S4", "prefix_parse_works")
    rows.append(("S4", "Decision ID survives the recall round trip", f"structured field: {best}; parsing the [D-nnn] prefix works: {prefix}", None if g(r, "S4") is None else bool(best or prefix)))

    # S5
    hits, types = g(r, "S5", "best_hits_top3"), g(r, "S5", "best_types")
    rows.append(("S5", "Recall finds an acceptable target in the top 3 for at least 11 of 13", f"best: {hits}/13 using types={types} on a {seed_mode} seed bank; items without a decision ID: {g(r, 'S5', 'items_without_decision_id')}; recall latency p50/p95 {g(r, 'S5', 'by_types', g(r, 'S5', 'best_types') or '', 'recall_p50_ms')}/{g(r, 'S5', 'by_types', g(r, 'S5', 'best_types') or '', 'recall_p95_ms')} ms", None if hits is None else hits >= 11))
    if hits is not None:
        rec["classifier.candidates.mode"] = "recall" if hits >= 11 else "all_active"
        rec["# recall types to use"] = types

    # S6
    auto, expl = g(r, "S6", "median_auto_seconds"), g(r, "S6", "median_explicit_seconds")
    old = g(r, "S6", "history_mentions_old_values")
    hist_ok = None if old is None else len(old) > 0
    rows.append(("S6", "Consolidation median under 30 s", f"auto median {auto} s, explicit-consolidate median {expl} s; detected by {sorted(set(t.get('detected_by') for t in (g(r, 'S6', 'trials') or [])))}", None if auto is None else auto < 30))
    rows.append(("S6", "History keeps earlier states and quotes", f"entries={g(r, 'S6', 'history_entries')}, earlier values present: {old}, quote-like field: {g(r, 'S6', 'history_has_quote_like_field')}", hist_ok))
    if auto is not None:
        rec["hindsight.consolidation.trigger_after_retain"] = "true" if (expl is not None and auto - expl > 5) else "false"
        rec["hindsight.consolidation.give_up_seconds"] = max(60, int(auto * 3 + 10))
    if hist_ok is False:
        rec["# provenance panel"] = "build from Postgres versions; use Hindsight only for quotes"

    # S7
    cs, calls = g(r, "S7", "clone_seconds"), g(r, "S7", "llm_calls_during_clone")
    http7 = g(r, "S7", "clone_http_status")
    op7 = g(r, "S7", "clone_operation_state")
    clone_done = bool(http7 and 200 <= http7 < 300 and op7 in ("completed", None))
    checks = {"clone_completed": (op7 == "completed") if op7 else None, "fast": lt(cs, 3) if clone_done else None, "no_llm": None if calls is None else calls == 0, "recall_same": g(r, "S7", "recall_same_top3"),
              "history": g(r, "S7", "history_works_in_clone"), "isolated": g(r, "S7", "isolation_ok")}
    s7_ok = None if cs is None else (all(v for v in checks.values() if v is not None) and clone_done)
    rows.append(("S7", "Clone: under 3 s, zero LLM calls, recall and history intact, isolated", f"{cs} s via {g(r, 'S7', 'clone_params_sent_as')} (operation {op7}; LLM calls during clone {calls} vs {g(r, 'S7', 'llm_control_calls_10s')} in a 10 s idle control; history entries source/clone {g(r, 'S7', 'source_history_len')}/{g(r, 'S7', 'clone_history_len')}); HTTP {g(r, 'S7', 'clone_http_status')}; checks {checks}", s7_ok))
    if cs is not None:
        if s7_ok:
            rec["hindsight.clone.warm_pool_size"] = 0
            rec["# clone branch"] = "1: clone per visitor"
        elif g(r, "S7", "clone_http_status") and 200 <= g(r, "S7", "clone_http_status") < 300 and cs < 10 and checks["recall_same"] and checks["history"] is not False:
            rec["hindsight.clone.warm_pool_size"] = 5
            rec["# clone branch"] = "1a: warm pool of 5 (clone works but is slow)"
        elif g(r, "S7", "clone_http_status") and 200 <= g(r, "S7", "clone_http_status") < 300:
            rec["# clone branch"] = "2: try transfer export/import; if that fails too, 3: shared read-only seed"
        else:
            rec["# clone branch"] = "2 or 3: clone failed outright; test transfer export/import, else shared read-only seed"

    # S8
    d8 = g(r, "S8", "delete_seconds")
    rows.append(("S8", "Delete under 3 s and the bank is gone", f"{d8} s, gone={g(r, 'S8', 'gone')}, still listed={g(r, 'S8', 'still_in_listing')}", None if d8 is None else (d8 < 3 and bool(g(r, "S8", "gone")))))

    # S9
    p95, errs = g(r, "S9", "recall_p95_ms"), g(r, "S9", "errors")
    rows.append(("S9", "5 visitors: recall p95 under 1.5 s, no errors", f"recall p50/p95 {g(r, 'S9', 'recall_p50_ms')}/{p95} ms, clone p95 {g(r, 'S9', 'clone_p95_ms')} ms, retain p95 {g(r, 'S9', 'retain_p95_ms')} ms, delete p95 {g(r, 'S9', 'delete_p95_ms')} ms, peak RAM {g(r, 'S9', 'peak_ram_mb')} MB, errors {errs}", False if errs else (None if p95 is None else p95 < 1500)))
    if g(r, "S9", "peak_ram_mb"):
        rec["sandbox.max_active_visitor_sandboxes"] = "20  # confirm against peak RAM above before raising"

    # S10
    sess = g(r, "S10", "session_usd_8_msgs_3_approved")
    rows.append(("S10", "Cost of one visitor session", f"Hindsight per approved change: {g(r, 'S10', 'hindsight_llm_calls_per_approved_change')} calls, {g(r, 'S10', 'hindsight_tokens_in_per_approved_change')} in / {g(r, 'S10', 'hindsight_tokens_out_per_approved_change')} out tokens, ${g(r, 'S10', 'hindsight_usd_per_approved_change')}; session estimate ${sess}", None if sess is None else sess <= 0.20))
    if g(r, "S10", "suggested_per_session_usd"):
        rec["budget.per_session_usd"] = g(r, "S10", "suggested_per_session_usd")
        rec["budget.global_daily_usd"] = g(r, "S10", "suggested_global_daily_usd")
    if sess is not None and sess > 0.20:
        rec["# budget"] = "session over $0.20: disable observations for visitor banks or lower message limits"

    # S11
    o = g(r, "S11", "with_broken_llm_key")
    if o:
        rows.append(("S11", "Outage behavior with an invalid LLM key", f"retain {o['retain']['status']} in {o['retain']['ms']} ms; recall {o['recall']['status']} in {o['recall']['ms']} ms; clone {o['clone']['status']}; ready {o['ready']}", None))
    else:
        rows.append(("S11", "Outage behavior with an invalid LLM key", "not run (python3 spike/run_spike.py --phase s11 after breaking the key)", None))

    lines = [f"# Spike results (run {RUN})", "", f"Generated {time.strftime('%Y-%m-%d %H:%M:%S')} by `spike/run_spike.py`. Raw calls are in `spike/out/calls.jsonl`; request shapes found on the live server are in `spike/out/schemas.json`.", "",
             "| # | Question | Measured | Verdict |", "|---|---|---|---|"]
    for i, q, m, ok in rows:
        lines.append(f"| {i} | {q} | {str(m).replace('|', '/')} | {verdict(ok)} |")
    errs_ = r.get("ERRORS")
    if errs_:
        lines += ["", "## Steps that crashed", ""] + [f"**{k}**\n```\n{v}\n```" for k, v in errs_.items()]
    lines += ["", "## Recommended values for `contracts/config.yaml`", "", "```yaml"]
    lines += [f"{k}: {v}" for k, v in rec.items()] or ["# nothing to recommend yet: run more steps"]
    lines += ["```", "", "## Still to do by hand", "",
              "- Copy the real request and response shapes from `spike/out/schemas.json` into `contracts/hindsight-adapter.md` and remove each `(?)`.",
              "- Record the model used for Hindsight's LLM and the date in this file.",
              "- If S7 is not a PASS, follow the fallback ladder in `SPIKE.md` and write the chosen branch into `DECISIONS.md`.",
              "- Run `--phase s11` after breaking the provider key, then restore it."]
    REPORT.write_text("\n".join(lines) + "\n")
    return REPORT
