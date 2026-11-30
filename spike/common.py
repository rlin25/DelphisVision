"""Shared helpers for the Day-0 Hindsight spike. Standard library only.

Everything here is deliberately tolerant: Hindsight's request and response shapes are not fully
verified (see SPIKE.md), so helpers try likely shapes, log every call verbatim to out/calls.jsonl,
and record raw evidence next to each conclusion.
"""
import json
import os
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = pathlib.Path(os.environ.get("SPIKE_OUT", HERE / "out"))
OUT.mkdir(parents=True, exist_ok=True)

BASE = os.environ.get("HINDSIGHT_URL", "http://localhost:8888").rstrip("/")
API = BASE + "/v1/default"
API_KEY = os.environ.get("HINDSIGHT_API_KEY", "")
RUN = os.environ.get("SPIKE_RUN", time.strftime("%Y%m%d-%H%M%S"))
PREFIX = f"spike-{RUN}-"
POLL_S = float(os.environ.get("SPIKE_POLL_S", "1.0"))
CONSOL_WAIT = float(os.environ.get("SPIKE_CONSOL_WAIT", "120"))

MISSION = ("Track organizational decisions and how they changed over time. Each decision has an ID like D-004 "
           "and a version. Keep earlier states of a decision when a later version replaces it.")


class Resp:
    def __init__(self, status, data, ms, raw):
        self.status, self.data, self.ms, self.raw = status, data, ms, raw

    @property
    def ok(self):
        return 200 <= self.status < 300


def call(method, path, body=None, params=None, timeout=60, base=None):
    url = (base if base is not None else API) + path
    if params:
        url += "?" + urllib.parse.urlencode({k: (str(v).lower() if isinstance(v, bool) else v) for k, v in params.items()})
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method, headers=headers)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read().decode(errors="replace"), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode(errors="replace"), e.code
    except Exception as e:  # timeout, refused, DNS
        raw, status = f"{type(e).__name__}: {e}", 0
    ms = (time.perf_counter() - t0) * 1000
    try:
        data = json.loads(raw)
    except Exception:
        data = None
    with open(OUT / "calls.jsonl", "a") as f:
        f.write(json.dumps({"t": time.strftime("%H:%M:%S"), "method": method, "url": url, "status": status, "ms": round(ms, 1),
                            "request": (json.dumps(body)[:600] if body is not None else None), "response": raw[:1500]}) + "\n")
    return Resp(status, data, ms, raw)


def try_bodies(method, path, bodies, **kw):
    """Try each body until one succeeds. Returns (resp, index_of_body) or (last_resp, -1)."""
    last = None
    for i, b in enumerate(bodies):
        last = call(method, path, body=b, **kw)
        if last.ok:
            return last, i
    return last, -1


# --------------------------------------------------------------------------- results

def record(exp, key, value):
    p = OUT / "results.json"
    d = json.loads(p.read_text()) if p.exists() else {}
    d.setdefault(exp, {})[key] = value
    p.write_text(json.dumps(d, indent=2, default=str))
    return value


def results():
    p = OUT / "results.json"
    return json.loads(p.read_text()) if p.exists() else {}


def say(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------- stats helpers

def pct(values, p):
    if not values:
        return None
    s = sorted(values)
    k = min(len(s) - 1, max(0, int(round((p / 100) * (len(s) - 1)))))
    return round(s[k], 1)


def median(values):
    return pct(values, 50)


def flatten_nums(obj, prefix=""):
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(flatten_nums(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            out.update(flatten_nums(v, f"{prefix}[{i}]"))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out[prefix] = obj
    return out


def llm_snapshot(bank):
    r = call("GET", f"/banks/{bank}/llm-requests/stats")
    return flatten_nums(r.data) if r.ok and r.data is not None else {}


def llm_total(bank):
    """Total LLM requests ever logged for a bank (the stats are time-bucketed, so sum the buckets)."""
    s = llm_snapshot(bank)
    if not s:
        return None
    buckets = [v for k, v in s.items() if re.search(r"buckets\[\d+\]\.total$", k)]
    if buckets:
        return sum(buckets)
    flat = [v for k, v in s.items() if k.split(".")[-1] in ("total_requests", "requests", "request_count", "total", "count", "calls", "total_calls")]
    return flat[0] if flat else None


def snap_delta(a, b):
    return {k: round(b[k] - a.get(k, 0), 6) for k in b if b[k] != a.get(k, 0)}


CALL_KEYS = ("total_requests", "requests", "request_count", "total", "count", "calls", "total_calls")


def delta_calls(delta):
    """Best guess at 'number of LLM requests' in a stats delta. Returns (value, key) or (None, None)."""
    for k, v in delta.items():
        if k.split(".")[-1] in CALL_KEYS:
            return v, k
    return (0, None) if not delta else (None, None)


def delta_tokens(delta):
    tin = sum(v for k, v in delta.items() if re.search(r"(input|prompt).*token|token.*(input|prompt)", k, re.I))
    tout = sum(v for k, v in delta.items() if re.search(r"(output|completion).*token|token.*(output|completion)", k, re.I))
    return tin, tout


# --------------------------------------------------------------------------- response digging

def first_list_of_dicts(obj):
    queue = [obj]
    while queue:
        cur = queue.pop(0)
        if isinstance(cur, list) and cur and all(isinstance(x, dict) for x in cur):
            return cur
        if isinstance(cur, dict):
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur)
    return []


def find_key(obj, names):
    """First value under any of the given key names, searched breadth-first."""
    queue = [obj]
    while queue:
        cur = queue.pop(0)
        if isinstance(cur, dict):
            for n in names:
                if n in cur and cur[n] not in (None, "", []):
                    return cur[n]
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur)
    return None


def item_id(item):
    return find_key(item, ["id", "memory_id", "node_id"])


ID_RE = re.compile(r"D-\d{3}")


def top_candidates(data, k=3):
    """Decision IDs in recall order, first ID per item. Returns (ids, items_without_id)."""
    seen, missing = [], 0
    for item in first_list_of_dicts(data):
        found = ID_RE.findall(json.dumps(item))
        if not found:
            missing += 1
            continue
        if found[0] not in seen:
            seen.append(found[0])
    return seen[:k], missing


# --------------------------------------------------------------------------- seed and golden data

def load_seed():
    return json.loads((ROOT / "seed" / "seed.json").read_text())


def load_golden():
    return json.loads((ROOT / "seed" / "golden-cases.json").read_text())


def render_seed_dates(text, clock="2026-12-02"):
    """Render {{date_long:+N}} / {{date_short:+N}} tokens. The spike pins the clock so results are reproducible."""
    import datetime as _dt
    base = _dt.date.fromisoformat(os.environ.get("SEED_CLOCK", clock))
    def one(m):
        d = base + _dt.timedelta(days=int(m.group(2)))
        return d.strftime("%B %-d") if m.group(1) == "long" else d.strftime("%b %-d")
    return re.sub(r"\{\{date_(long|short):\+(\d+)\}\}", one, text)


def seed_items():
    """Every seed version as a retain item, oldest first."""
    seed = load_seed()
    people = {p["person_id"]: p["name"] for p in seed["people"]}
    now = datetime.now(timezone.utc)
    rows = [(v["days_ago"], d, v) for d in seed["decisions"] for v in d["versions"]]
    rows.sort(key=lambda r: -r[0])
    items = []
    for days, d, v in rows:
        content = render_seed_dates(f"[{d['decision_id']} v{v['version']}] {v['text']} "
                                    f"Source: {people[v['author']]} said \"{v['source_quote']}\"")
        items.append({
            "content": content,
            "context": f"decision:{d['decision_id']};v{v['version']};team:{d['team']};src:seed",
            "timestamp": (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
    return items


def revision_cases():
    return [c for c in load_golden()["message_cases"] if c["id"] in {f"G{i:02d}" for i in range(1, 14)}]


# --------------------------------------------------------------------------- bank helpers

def create_bank(bank, mode="verbatim"):
    cfg = {"enable_observations": True, "observations_mission": MISSION, "retain_extraction_mode": mode}
    r, i = try_bodies("PUT", f"/banks/{bank}", [{}, {"name": bank}, {"config": cfg}])
    info = {"create_status": r.status, "create_body_index": i}
    c, j = try_bodies("PATCH", f"/banks/{bank}/config", [cfg, {"config": cfg}, {"updates": cfg}])
    info.update({"config_status": c.status, "config_body_index": j})
    rb = call("GET", f"/banks/{bank}/config")
    info["readback_status"] = rb.status
    info["readback_has_mode"] = mode in rb.raw
    info["readback_has_observations"] = "enable_observations" in rb.raw
    info["ok"] = r.ok and c.ok and info["readback_has_mode"]
    return info


def retain(bank, items, sync=True):
    body = {"items": [{k: v for k, v in it.items() if not k.startswith("_")} for it in items], "async": not sync}
    return call("POST", f"/banks/{bank}/memories", body=body, timeout=180)


def retained_ids(resp):
    found = find_key(resp.data, ["memory_ids", "ids", "memory_id", "id"]) if resp.data is not None else None
    if isinstance(found, list):
        return [str(x) for x in found]
    return [str(found)] if found else []


def recall(bank, query, types=("observation",), timeout=30):
    return call("POST", f"/banks/{bank}/memories/recall", body={"query": query, "types": list(types)}, timeout=timeout)


def consolidate(bank):
    return call("POST", f"/banks/{bank}/consolidate", body={}, timeout=60)


def pending_operations(bank):
    r = call("GET", f"/banks/{bank}/operations")
    if not r.ok:
        return None
    n = 0
    for op in first_list_of_dicts(r.data):
        if re.search(r"pending|running|in_progress|queued", json.dumps(op), re.I) and not re.search(r"completed|succeeded|failed", str(op.get("status", "")), re.I):
            n += 1
    return n


def wait_idle(bank, max_s=None):
    """Wait until no operations are pending. Falls back to a fixed wait if the listing is unusable."""
    max_s = CONSOL_WAIT if max_s is None else max_s
    t0 = time.time()
    seen_usable = False
    while time.time() - t0 < max_s:
        n = pending_operations(bank)
        if n is None:
            if seen_usable:
                break
            time.sleep(min(max_s, 10))
            return {"seconds": round(time.time() - t0, 1), "method": "fixed_sleep"}
        seen_usable = True
        if n == 0:
            return {"seconds": round(time.time() - t0, 1), "method": "operations_idle"}
        time.sleep(POLL_S)
    return {"seconds": round(time.time() - t0, 1), "method": "timeout"}


_DONE = {"completed", "complete", "succeeded", "success", "done", "finished"}
_FAILED = {"failed", "error", "cancelled", "canceled"}


def operation_state(bank, op):
    """Read the status FIELD of an operation. (Searching the raw text is wrong: a pending operation contains completed_at: null.)"""
    r = call("GET", f"/banks/{bank}/operations/{op}")
    if not r.ok or not isinstance(r.data, dict):
        return "unknown", r
    st = str(r.data.get("status") or r.data.get("state") or "").lower()
    return ("completed" if st in _DONE else "failed" if st in _FAILED else "pending" if st else "unknown"), r


def wait_operation(banks, op, timeout=120, interval=0.2):
    """Poll an operation under each candidate bank id until it completes or fails. Returns (state, last_response)."""
    t0, last = time.time(), None
    while time.time() - t0 < timeout:
        for b in banks:
            st, r = operation_state(b, op)
            if st != "unknown":
                last = r
            if st in ("completed", "failed"):
                return st, r
        time.sleep(interval)
    return "timeout", last


def delete_and_wait(bank, timeout=30, interval=0.2):
    """DELETE, then wait until the bank is really gone. Returns (response, seconds, gone)."""
    t0 = time.perf_counter()
    r = delete_bank(bank)
    end = time.time() + timeout
    while bank_exists(bank) and time.time() < end:
        time.sleep(interval)
    return r, round(time.perf_counter() - t0, 3), not bank_exists(bank)


def consolidated_at(bank, memory_id):
    r = call("GET", f"/banks/{bank}/memories/{memory_id}")
    if not r.ok:
        return None, r
    return find_key(r.data, ["consolidated_at"]), r


def build_seed_bank(bank, mode="verbatim"):
    info = create_bank(bank, mode)
    info["mode"] = mode
    t0 = time.time()
    n_ok = 0
    for it in seed_items():
        r = retain(bank, [it], sync=True)
        n_ok += 1 if r.ok else 0
    info["retained_ok"] = n_ok
    info["retain_seconds"] = round(time.time() - t0, 1)
    consolidate(bank)
    info["consolidation_wait"] = wait_idle(bank)
    return info


def delete_bank(bank):
    return call("DELETE", f"/banks/{bank}")


def bank_exists(bank):
    """GET /banks/{id} is 405 on the real server, so check the bank listing, falling back to the bank's config."""
    r = call("GET", "/banks")
    if r.ok and r.raw:
        return f'"{bank}"' in r.raw
    return call("GET", f"/banks/{bank}/config").ok


# --------------------------------------------------------------------------- environment probes

def docker_mem_mb(name_filter="hindsight"):
    """Total memory in MiB of containers whose name contains name_filter. None if docker is unavailable."""
    try:
        out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}"],
                             capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return None
    total, found = 0.0, False
    for line in out.splitlines():
        name, _, usage = line.partition("|")
        if name_filter.lower() in name.lower():
            m = re.match(r"([\d.]+)\s*([KMG]i?B)", usage.strip())
            if m:
                v, u = float(m.group(1)), m.group(2).upper()
                total += v * {"KIB": 1 / 1024, "KB": 1 / 1024, "MIB": 1, "MB": 1, "GIB": 1024, "GB": 1024}.get(u, 1)
                found = True
    return round(total, 1) if found else None
