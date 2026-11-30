"""Day-0 experiments S0 to S11. Each step records raw evidence through common.record()."""
import concurrent.futures
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from common import (API, BASE, CONSOL_WAIT, OUT, POLL_S, PREFIX, build_seed_bank, call, consolidate, consolidated_at, delete_and_wait, wait_operation, pending_operations, llm_total,
                    create_bank, delete_bank, bank_exists, delta_calls, delta_tokens, docker_mem_mb, find_key,
                    first_list_of_dicts, item_id, llm_snapshot, median, pct, record, recall, retain, retained_ids,
                    revision_cases, say, seed_items, snap_delta, top_candidates, wait_idle)

SEED_BANK = PREFIX + "seed"
MODE = os.environ.get("SPIKE_MODE", "verbatim")
ALL_TYPES = ("observation", "world", "experience")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_seed_bank():
    if bank_exists(SEED_BANK):
        return None
    info = build_seed_bank(SEED_BANK, MODE)
    record("S5", "seed_build", info)
    return info


def do_clone(src, dst, timeout=120):
    """Clone with query parameters first, then as a JSON body. The clone is asynchronous (HTTP 202 plus an operation id), so wait for the
    operation to finish. Returns (resp, 'query'|'body', total_seconds); resp.op_state is completed, failed, timeout or none."""
    params = {"target_bank_id": dst, "include_data": True, "include_bank_config": True, "include_history": True}
    t0 = time.perf_counter()
    r, how = call("POST", f"/banks/{src}/clone", params=params, timeout=timeout), "query"
    if r.status in (400, 404, 405, 415, 422):
        r, how = call("POST", f"/banks/{src}/clone", body=params, timeout=timeout), "body"
    op = r.data.get("operation_id") if r.ok and isinstance(r.data, dict) else None
    r.op_state, r.op_final = "none", None
    if op:
        r.op_state, fin = wait_operation([src, dst], op, timeout)
        r.op_final = fin.raw[:400] if fin is not None else None
    elif r.ok:
        r.op_state = "completed" if bank_exists(dst) else "failed"
    return r, how, round(time.perf_counter() - t0, 3)


# ---------------------------------------------------------------------------------------- S0

def resolve(spec, node, depth=5):
    if depth == 0:
        return "..."
    if isinstance(node, dict):
        if "$ref" in node:
            target = spec
            for part in node["$ref"].lstrip("#/").split("/"):
                target = target.get(part, {}) if isinstance(target, dict) else {}
            keep = {k: resolve(spec, v, depth - 1) for k, v in target.items() if k in ("properties", "required", "type", "enum", "items", "anyOf", "oneOf", "description")}
            return {"$ref": node["$ref"].split("/")[-1], **keep}
        return {k: resolve(spec, v, depth - 1) for k, v in node.items() if k not in ("title", "examples", "example")}
    if isinstance(node, list):
        return [resolve(spec, x, depth - 1) for x in node]
    return node


def s00_discover():
    """Download the running server's own OpenAPI and extract the shapes the adapter needs."""
    spec = None
    for path in ("/openapi.json", "/docs/openapi.json"):
        r = call("GET", path, base=BASE)
        if r.ok and isinstance(r.data, dict) and "paths" in r.data:
            spec = r.data
            break
    if not spec:
        record("S0", "found", False)
        say("S0: server did not serve an OpenAPI file; check the docs page for request shapes by hand")
        return
    (OUT / "server-openapi.json").write_text(json.dumps(spec, indent=1))
    wanted = ("create_or_update_bank", "update_bank_config", "get_bank_config", "retain_memories", "recall_memories",
              "get_memory", "get_observation_history", "trigger_consolidation", "clone_bank", "list_operations",
              "get_operation_status", "list_llm_requests", "delete_bank", "list_memories", "get_observation_tree")
    out, summary = {}, {}
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            if not isinstance(op, dict):
                continue
            oid = op.get("operationId", "")
            hit = next((w for w in wanted if oid.startswith(w)), None)
            if not hit:
                continue
            body = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema")
            resp = ((((op.get("responses") or {}).get("200") or {}).get("content") or {}).get("application/json") or {}).get("schema")
            params = [{"name": p.get("name"), "in": p.get("in"), "required": p.get("required", False)} for p in op.get("parameters", [])]
            body_r = resolve(spec, body) if body else None
            out[hit] = {"method": method.upper(), "path": path, "params": params, "request": body_r, "response": resolve(spec, resp) if resp else None}
            fields = sorted((body_r or {}).get("properties", {}).keys()) if isinstance(body_r, dict) else []
            summary[hit] = {"method": method.upper(), "path": path, "query_params": [p["name"] for p in params if p["in"] == "query"], "body_fields": fields}
    (OUT / "schemas.json").write_text(json.dumps(out, indent=1))
    record("S0", "found", True)
    record("S0", "operations", summary)
    say(f"S0: wrote {OUT / 'schemas.json'} ({len(summary)} of {len(wanted)} operations found)")


# ---------------------------------------------------------------------------------------- S1

def s01_boot():
    t0, ready = time.time(), False
    while time.time() - t0 < 60:
        if call("GET", "/health/ready", base=BASE, timeout=5).ok:
            ready = True
            break
        time.sleep(2)
    record("S1", "ready", ready)
    record("S1", "seconds_until_ready_from_now", round(time.time() - t0, 1))
    record("S1", "ram_mb_idle", docker_mem_mb())
    record("S1", "list_banks_status", call("GET", "/banks").status)
    say(f"S1: ready={ready}")


# ---------------------------------------------------------------------------------------- S2 + S3

def s02_s03_modes():
    items = seed_items()[:5]
    for mode in ("verbatim", "concise"):
        bank = f"{PREFIX}mode-{mode}"
        record("S2", mode, create_bank(bank, mode))
        per = []
        for it in items:
            a = llm_snapshot(bank)
            r = retain(bank, [it])
            b = llm_snapshot(bank)
            d = snap_delta(a, b)
            calls, _ = delta_calls(d)
            tin, tout = delta_tokens(d)
            per.append({"status": r.status, "ms": round(r.ms), "llm_calls": calls, "tokens_in": tin, "tokens_out": tout, "stats_delta": d})
        good = [p for p in per if 200 <= p["status"] < 300]
        nums = [p["llm_calls"] for p in good if isinstance(p["llm_calls"], (int, float))]
        record("S3", mode, {
            "retain_ok": len(good), "of": len(per), "median_ms": median([p["ms"] for p in good]),
            "mean_llm_calls": round(sum(nums) / len(nums), 2) if nums else None,
            "mean_tokens_in": round(sum(p["tokens_in"] for p in good) / len(good), 1) if good else None,
            "mean_tokens_out": round(sum(p["tokens_out"] for p in good) / len(good), 1) if good else None,
            "stats_available": any(p["stats_delta"] for p in per), "per_item": per})
        say(f"S3 {mode}: median {median([p['ms'] for p in good])} ms, mean llm calls {round(sum(nums) / len(nums), 2) if nums else 'unknown'}")


# ---------------------------------------------------------------------------------------- S4

def s04_metadata():
    bank = f"{PREFIX}meta"
    create_bank(bank, MODE)
    variants = [
        ("metadata", {"metadata": {"decision_id": "zqmeta903"}}, "zqmeta903"),
        ("tags", {"tags": ["zqtag902"]}, "zqtag902"),
        ("document_id", {"document_id": "zqdoc904"}, "zqdoc904"),
        ("context", {"context": "decision:D-901;marker:zqctx901"}, "zqctx901"),
    ]
    results = {}
    for n, (name, extra, marker) in enumerate(variants, start=1):
        item = {"content": f"[D-90{n} v1] Marker statement {n} about vendor zeppelin{n}.", "timestamp": now_iso(), **extra}
        r = retain(bank, [item])
        entry = {"accepted": r.ok, "status": r.status, "error": None if r.ok else r.raw[:200], "field_roundtrip": False, "prefix_roundtrip": False}
        if r.ok:
            time.sleep(POLL_S)
            rec = recall(bank, f"zeppelin{n}", ALL_TYPES)
            entry["field_roundtrip"] = marker in (rec.raw or "")
            ids, _ = top_candidates(rec.data, 3)
            entry["prefix_roundtrip"] = f"D-90{n}" in ids
        results[name] = entry
    best = next((k for k in ("metadata", "tags", "document_id", "context") if results[k]["field_roundtrip"]), None)
    record("S4", "variants", results)
    record("S4", "best_field", best)
    record("S4", "prefix_parse_works", all(v["prefix_roundtrip"] for v in results.values() if v["accepted"]) and any(v["accepted"] for v in results.values()))
    say(f"S4: best structured field = {best}")


# ---------------------------------------------------------------------------------------- S5

def s05_recall():
    ensure_seed_bank()
    cases = revision_cases()
    table, missing_total = {}, 0
    for label, types in (("observation", ("observation",)), ("world", ("world",)), ("both", ("observation", "world"))):
        hits3, hits5, lat, rows = 0, 0, [], []
        for c in cases:
            r = recall(SEED_BANK, c["text"], types)
            lat.append(r.ms)
            ids, missing = top_candidates(r.data, 5)
            missing_total += missing
            ok3 = any(i in c["acceptable_targets"] for i in ids[:3])
            ok5 = any(i in c["acceptable_targets"] for i in ids[:5])
            hits3, hits5 = hits3 + ok3, hits5 + ok5
            rows.append({"case": c["id"], "top": ids, "hit_top3": ok3, "status": r.status})
        table[label] = {"hits_top3": hits3, "hits_top5": hits5, "of": len(cases), "recall_p50_ms": median(lat), "recall_p95_ms": pct(lat, 95), "cases": rows}
        say(f"S5 {label}: {hits3}/{len(cases)} in top 3")
    record("S5", "by_types", table)
    record("S5", "items_without_decision_id", missing_total)
    best = max(table, key=lambda k: table[k]["hits_top3"])
    record("S5", "best_types", best)
    record("S5", "best_hits_top3", table[best]["hits_top3"])


# ---------------------------------------------------------------------------------------- S6

def find_observation(bank, query="Public launch date"):
    r = recall(bank, query, ("observation",))
    items = first_list_of_dicts(r.data)
    pick = next((i for i in items if "D-004" in json.dumps(i)), items[0] if items else None)
    return item_id(pick) if pick else None


def history_len(bank, obs):
    if not obs:
        return None
    h = call("GET", f"/banks/{bank}/memories/{obs}/history")
    return len(first_list_of_dicts(h.data)) if h.ok else None


def wait_consolidation(bank, obs, before):
    """The retain response carries no memory IDs, so detect consolidation by the observation's history growing,
    or by the pending-operations list going from busy to idle. Returns (seconds or None, how it was detected)."""
    t0, saw_pending = time.time(), False
    while time.time() - t0 < CONSOL_WAIT:
        n = pending_operations(bank)
        now = history_len(bank, obs)
        if now is not None and before is not None and now > before:
            return round(time.time() - t0, 1), "history_grew"
        if n:
            saw_pending = True
        elif saw_pending:
            return round(time.time() - t0, 1), "operations_idle"
        elif time.time() - t0 > 10:
            return None, "no_operation_seen"
        time.sleep(0.5)
    return None, "timeout"


def s06_consolidation():
    ensure_seed_bank()
    obs = find_observation(SEED_BANK)
    record("S6", "observation_id", obs)
    if obs:
        h0 = call("GET", f"/banks/{SEED_BANK}/memories/{obs}/history")
        (OUT / "history-before.json").write_text(h0.raw)
    trials = []
    revisions = ["Public launch moved to March 3.", "Public launch moved to March 10.", "Public launch moved to April 7.",
                 "Public launch moved to April 14.", "Public launch moved to May 5.", "Public launch moved to May 19."]
    for i, text in enumerate(revisions):
        explicit = i % 2 == 1
        item = {"content": f"[D-004 v{4 + i}] {text} Source: Elena Rossi said \"spike trial {i}\"", "context": f"decision:D-004;v{4 + i};team:product;src:spike", "timestamp": now_iso()}
        before = history_len(SEED_BANK, obs)
        r = retain(SEED_BANK, [item])
        if explicit:
            consolidate(SEED_BANK)
        seconds, how = wait_consolidation(SEED_BANK, obs, before)
        trials.append({"trial": i, "explicit_consolidate": explicit, "retain_status": r.status, "seconds_to_consolidated": seconds, "detected_by": how})
        say(f"S6 trial {i} ({'explicit' if explicit else 'auto'}): {seconds} s ({how})")
    auto = [t["seconds_to_consolidated"] for t in trials if not t["explicit_consolidate"] and t["seconds_to_consolidated"] is not None]
    expl = [t["seconds_to_consolidated"] for t in trials if t["explicit_consolidate"] and t["seconds_to_consolidated"] is not None]
    record("S6", "trials", trials)
    record("S6", "median_auto_seconds", median(auto))
    record("S6", "median_explicit_seconds", median(expl))
    obs = find_observation(SEED_BANK) or obs
    h = call("GET", f"/banks/{SEED_BANK}/memories/{obs}/history") if obs else None
    if h is not None:
        (OUT / "history-after.json").write_text(h.raw)
        record("S6", "history_status", h.status)
        record("S6", "history_entries", len(first_list_of_dicts(h.data)) if h.ok else None)
        record("S6", "history_mentions_old_values", [v for v in ("January 20", "February 10", "February 24") if v in h.raw])
        record("S6", "history_has_quote_like_field", bool(re.search(r"quote|evidence|source", h.raw, re.I)))


# ---------------------------------------------------------------------------------------- S7 + S8

def s07_clone():
    ensure_seed_bank()
    src, dst = SEED_BANK, PREFIX + "clone1"
    g01 = next(c for c in revision_cases() if c["id"] == "G01")
    src_top, _ = top_candidates(recall(src, g01["text"], ("observation", "world")).data, 3)
    # 1. The source observation needs real history first, or "history intact in the clone" proves nothing.
    obs_src = find_observation(src)
    hl_src = history_len(src, obs_src)
    if not hl_src:
        retain(src, [{"content": "[D-004 v4] Public launch moved to March 3. Source: Elena Rossi said \"s7 history seed\"",
                      "context": "decision:D-004;v4;team:product;src:spike", "timestamp": now_iso()}])
        wait_consolidation(src, obs_src, hl_src or 0)
        obs_src = find_observation(src)
        hl_src = history_len(src, obs_src)
    record("S7", "source_history_len", hl_src)
    # 2. Control: how many LLM calls does the source make in 10 quiet seconds with no clone running?
    wait_idle(src, 30)
    time.sleep(5)
    c0 = llm_total(src)
    time.sleep(10)
    c1 = llm_total(src)
    record("S7", "llm_control_calls_10s", None if c0 is None or c1 is None else c1 - c0)
    # 3. The clone itself.
    a_tot = llm_total(src)
    r, how, seconds = do_clone(src, dst)
    time.sleep(3)  # let the stats settle
    b_tot = llm_total(src)
    clone_calls = None if a_tot is None or b_tot is None else b_tot - a_tot
    record("S7", "clone_http_status", r.status)
    record("S7", "clone_params_sent_as", how)
    record("S7", "clone_seconds", seconds)
    record("S7", "clone_response", r.raw[:400])
    record("S7", "clone_operation_state", getattr(r, "op_state", None))
    record("S7", "clone_operation_final", getattr(r, "op_final", None))
    record("S7", "llm_calls_during_clone", clone_calls)
    exists = bank_exists(dst)
    record("S7", "target_exists", exists)
    if not exists:
        return
    dst_top, _ = top_candidates(recall(dst, g01["text"], ("observation", "world")).data, 3)
    record("S7", "recall_same_top3", src_top == dst_top and bool(src_top))
    obs = find_observation(dst)
    hl_dst = history_len(dst, obs)
    record("S7", "clone_history_len", hl_dst)
    record("S7", "history_works_in_clone", None if not hl_src else (hl_dst or 0) >= hl_src)
    marker = "zqclonemarker"
    retain(dst, [{"content": f"[D-777 v1] {marker} isolation test.", "timestamp": now_iso()}])
    leak = marker in recall(src, marker, ALL_TYPES).raw
    found = marker in recall(dst, marker, ALL_TYPES).raw
    record("S7", "isolation_ok", (not leak) and found)
    say(f"S7: clone {seconds}s via {how}; recall same={src_top == dst_top}; isolation ok={(not leak) and found}")


def s08_delete():
    dst = PREFIX + "clone1"
    if not bank_exists(dst):
        record("S8", "skipped", "no clone bank (S7 did not run or failed)")
        return
    r, seconds, gone = delete_and_wait(dst)
    listing = call("GET", "/banks")
    record("S8", "delete_status", r.status)
    record("S8", "delete_seconds", seconds)
    record("S8", "gone", gone)
    record("S8", "still_in_listing", dst in listing.raw)
    record("S8", "ram_mb_after", docker_mem_mb())


# ---------------------------------------------------------------------------------------- S9

def s09_load(n=5):
    ensure_seed_bank()
    ops = {"clone": [], "recall": [], "retain": [], "delete": []}
    errors, ram, lock, stop = [], [], threading.Lock(), threading.Event()
    cases = revision_cases()[:3]

    def sampler():
        while not stop.is_set():
            m = docker_mem_mb()
            if m is not None:
                ram.append(m)
            stop.wait(2)

    def visitor(i):
        dst = f"{PREFIX}load{i}"
        r, _, seconds = do_clone(SEED_BANK, dst)
        with lock:
            ops["clone"].append(seconds * 1000)
        if not r.ok or r.op_state != "completed":
            with lock:
                errors.append(("clone", r.status, r.op_state))
            return
        for c in cases:
            rr = recall(dst, c["text"], ("observation", "world"))
            with lock:
                ops["recall"].append(rr.ms)
                if not rr.ok:
                    errors.append(("recall", rr.status))
        for j in range(2):
            rr = retain(dst, [{"content": f"[D-8{i}{j} v1] Load test statement {i}-{j}.", "timestamp": now_iso()}], sync=False)
            with lock:
                ops["retain"].append(rr.ms)
                if not rr.ok:
                    errors.append(("retain", rr.status))
        rr, secs, gone = delete_and_wait(dst)
        with lock:
            ops["delete"].append(secs * 1000)
            if not rr.ok or not gone:
                errors.append(("delete", rr.status, "gone" if gone else "still there"))

    t = threading.Thread(target=sampler, daemon=True)
    t.start()
    with concurrent.futures.ThreadPoolExecutor(n) as ex:
        list(ex.map(visitor, range(n)))
    stop.set()
    record("S9", "visitors", n)
    record("S9", "errors", errors)
    record("S9", "peak_ram_mb", max(ram) if ram else None)
    for k, v in ops.items():
        record("S9", f"{k}_p50_ms", median(v))
        record("S9", f"{k}_p95_ms", pct(v, 95))
    say(f"S9: {n} visitors, {len(errors)} errors, recall p95 {pct(ops['recall'], 95)} ms")


# ---------------------------------------------------------------------------------------- S10

def s10_cost():
    ensure_seed_bank()
    dst = PREFIX + "cost"
    do_clone(SEED_BANK, dst)
    s0 = llm_snapshot(dst)
    item = {"content": "[D-004 v99] Public launch moved to June 2. Source: Elena Rossi said \"cost trial\"", "context": "decision:D-004;v99;team:product;src:spike", "timestamp": now_iso()}
    retain(dst, [item])
    consolidate(dst)
    wait_idle(dst, 90)
    s1 = llm_snapshot(dst)
    for c in revision_cases()[:5]:
        recall(dst, c["text"], ("observation", "world"))
    s2 = llm_snapshot(dst)
    rc = snap_delta(s0, s1)
    rec = snap_delta(s1, s2)
    tin, tout = delta_tokens(rc)
    calls, _ = delta_calls(rc)
    p_in = float(os.environ.get("PRICE_IN_PER_MTOK", "0") or 0)
    p_out = float(os.environ.get("PRICE_OUT_PER_MTOK", "0") or 0)
    c_in = float(os.environ.get("CLS_PRICE_IN_PER_MTOK", p_in) or 0)
    c_out = float(os.environ.get("CLS_PRICE_OUT_PER_MTOK", p_out) or 0)
    per_approved = (tin * p_in + tout * p_out) / 1e6 if (p_in or p_out) else None
    cls = (1500 * c_in + 100 * c_out) / 1e6 if (c_in or c_out) else None   # worst case: every active decision in the prompt
    adv = (700 * c_in + 80 * c_out) / 1e6 if (c_in or c_out) else None
    session = (8 * cls + 3 * adv + 3 * per_approved) if None not in (cls, adv, per_approved) else None
    record("S10", "retain_plus_consolidation_delta", rc)
    record("S10", "recall_delta", rec)
    record("S10", "hindsight_llm_calls_per_approved_change", calls)
    record("S10", "hindsight_tokens_in_per_approved_change", tin)
    record("S10", "hindsight_tokens_out_per_approved_change", tout)
    record("S10", "hindsight_usd_per_approved_change", per_approved)
    record("S10", "classifier_usd_per_message_worst_case", cls)
    record("S10", "adversary_usd_per_ghost", adv)
    record("S10", "session_usd_8_msgs_3_approved", session)
    record("S10", "suggested_per_session_usd", round(session * 1.5, 3) if session else None)
    record("S10", "suggested_global_daily_usd", round(session * 1.5 * 30, 2) if session else None)
    call("DELETE", f"/banks/{dst}")
    say(f"S10: per approved change ${per_approved}, session ${session}" if session else "S10: set PRICE_IN_PER_MTOK and PRICE_OUT_PER_MTOK to turn tokens into dollars")


# ---------------------------------------------------------------------------------------- S11 (separate phase)

def s11_failure():
    """Run AFTER restarting Hindsight with an invalid LLM key. Needs an existing seed bank: set SPIKE_RUN to the earlier run id."""
    if not bank_exists(SEED_BANK):
        record("S11", "skipped", f"seed bank {SEED_BANK} not found; rerun with SPIKE_RUN set to the run id used before the key was broken")
        say("S11: seed bank not found, see results")
        return
    out = {}
    r = retain(SEED_BANK, [{"content": "[D-004 v50] Outage test statement.", "timestamp": now_iso()}])
    out["retain"] = {"status": r.status, "ms": round(r.ms), "body": r.raw[:300]}
    r = recall(SEED_BANK, "Actually, let's push the launch to March", ("observation", "world"), timeout=20)
    out["recall"] = {"status": r.status, "ms": round(r.ms), "body": r.raw[:300]}
    r, how, seconds = do_clone(SEED_BANK, PREFIX + "outage-clone", timeout=30)
    out["clone"] = {"status": r.status, "seconds": seconds, "body": r.raw[:300]}
    out["ready"] = call("GET", "/health/ready", base=BASE, timeout=10).status
    call("DELETE", f"/banks/{PREFIX}outage-clone")
    record("S11", "with_broken_llm_key", out)
    say(f"S11: retain {out['retain']['status']}, recall {out['recall']['status']}, clone {out['clone']['status']}")
