#!/usr/bin/env python3
"""A MOCK of the Hindsight endpoints the spike uses. For testing the spike scripts only.

It encodes my assumptions about Hindsight's shapes, so a passing run proves the harness works, NOT that
Hindsight behaves this way. Never use its output as spike results.

  python3 spike/mock_hindsight.py 18888
Environment: MOCK_CONSOL_SECONDS (default 2) is how long consolidation takes.
"""
import copy
import json
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CONSOL = float(os.environ.get("MOCK_CONSOL_SECONDS", "2"))
LOCK = threading.Lock()
BANKS = {}
CLONE_OPS = {}   # async clones: the target bank appears only once the operation is polled after its ready time
ID_RE = re.compile(r"D-\d{3}")
OPS = {}


def new_bank():
    return {"config": {}, "memories": [], "calls": 0, "tin": 0, "tout": 0, "forced_due": None}


def tokens(s):
    return set(re.findall(r"[a-z0-9$]+", s.lower()))


def consolidated(bank, m):
    return time.time() >= m["due"]


def observations(bank):
    groups = {}
    for m in bank["memories"]:
        if not consolidated(bank, m):
            continue
        ids = ID_RE.findall(m["text"])
        if ids:
            groups.setdefault(ids[0], []).append(m)
    obs = []
    for did, ms in groups.items():
        ms.sort(key=lambda x: x["ts"])
        latest = ms[-1]
        obs.append({"id": "obs-" + did, "type": "observation", "text": f"{did}: {latest['text']}", "context": latest.get("context"),
                    "history": [{"text": x["text"], "at": x["ts"]} for x in ms[:-1]],
                    "evidence": [{"quote": x["text"], "memory_id": x["id"]} for x in ms], "proof_count": len(ms)})
    return obs


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, status, obj):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n)) if n else {}
        except Exception:
            return {}

    def route(self, method):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        body = self.body() if method in ("POST", "PUT", "PATCH") else {}
        with LOCK:
            return self.dispatch(method, p, q, body)

    def dispatch(self, method, p, q, body):
        if p == "/health/ready":
            return self.send(200, {"status": "ok"})
        if p == "/openapi.json":
            ops = {"/v1/default/banks/{bank_id}/memories": {"post": {"operationId": "retain_memories_x", "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RetainRequest"}}}}}},
                   "/v1/default/banks/{bank_id}/clone": {"post": {"operationId": "clone_bank", "parameters": [{"name": "target_bank_id", "in": "query", "required": True}]}}}
            return self.send(200, {"openapi": "3.1.0", "paths": ops, "components": {"schemas": {"RetainRequest": {"type": "object", "properties": {"items": {"type": "array"}, "async": {"type": "boolean"}}}}}})
        m = re.match(r"^/v1/default/banks(?:/([^/]+))?(.*)$", p)
        if not m:
            return self.send(404, {"detail": "no route"})
        bid, rest = m.group(1), m.group(2)
        if bid is None:
            return self.send(200, {"banks": [{"bank_id": b} for b in BANKS]}) if method == "GET" else self.send(405, {})
        if rest == "" and method == "PUT":
            BANKS.setdefault(bid, new_bank())
            return self.send(200, {"bank_id": bid})
        if rest == "" and method == "GET":
            return self.send(405, {"detail": "Method Not Allowed"})   # as on the real server
        if rest == "" and method == "DELETE":
            return self.send(200, {"deleted": BANKS.pop(bid, None) is not None})
        bank = BANKS.get(bid)
        if bank is None:
            return self.send(404, {"detail": "bank not found"})
        if rest == "/config":
            if method == "PATCH":
                bank["config"].update(body.get("config", body))
            return self.send(200, bank["config"])
        if rest == "/memories" and method == "POST":
            if os.environ.get("MOCK_BROKEN_LLM") == "1":
                return self.send(502, {"detail": "LLM provider rejected the API key (mock)"})
            mode = bank["config"].get("retain_extraction_mode", "concise")
            ids = []
            for it in body.get("items", []):
                if "document_id" in it:
                    return self.send(422, {"detail": "extra field document_id not permitted"})
                mid = str(uuid.uuid4())[:8]
                ids.append(mid)
                bank["memories"].append({"id": mid, "type": "world", "text": it["content"], "context": it.get("context"), "tags": it.get("tags"),
                                         "metadata": it.get("metadata"), "ts": it.get("timestamp") or time.strftime("%Y-%m-%dT%H:%M:%SZ"), "due": time.time() + CONSOL})
                if mode != "verbatim":
                    bank["calls"] += 1
                    bank["tin"] += 400
                    bank["tout"] += 120
                bank["calls"] += 1          # one consolidation call per retained fact
                bank["tin"] += 900
                bank["tout"] += 150
            if body.get("async"):
                OPS[len(OPS) + 1] = "x"
                return self.send(200, {"operation_id": f"op-{len(OPS)}"})
            return self.send(200, {"success": True, "memory_ids": ids})
        if rest == "/memories/recall" and method == "POST":
            qt = tokens(body.get("query", ""))
            types = set(body.get("types") or ["world"])
            cands = []
            if "world" in types:
                cands += [{k: v for k, v in x.items() if k in ("id", "type", "text", "context", "tags", "metadata")} for x in bank["memories"]]
            if "observation" in types:
                cands += [{k: v for k, v in o.items() if k in ("id", "type", "text", "context")} for o in observations(bank)]
            scored = sorted(((len(qt & tokens(c["text"])), c) for c in cands), key=lambda t: -t[0])
            return self.send(200, {"results": [c for s, c in scored if s > 0][:10]})
        if rest == "/memories/list":
            return self.send(200, {"items": [{"id": x["id"], "text": x["text"]} for x in bank["memories"]]})
        mm = re.match(r"^/memories/([^/]+)(/history)?$", rest)
        if mm and method == "GET":
            mid, hist = mm.group(1), mm.group(2)
            if mid.startswith("obs-"):
                o = next((x for x in observations(bank) if x["id"] == mid), None)
                if not o:
                    return self.send(404, {"detail": "observation not found"})
                return self.send(200, {"memory_id": mid, "history": o["history"], "evidence": o["evidence"]} if hist else o)
            x = next((y for y in bank["memories"] if y["id"] == mid), None)
            if not x:
                return self.send(404, {"detail": "memory not found"})
            return self.send(200, {"id": mid, "text": x["text"], "consolidated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ") if consolidated(bank, x) else None})
        if rest == "/consolidate" and method == "POST":
            for x in bank["memories"]:        # only memories that exist right now are pulled forward
                x["due"] = min(x["due"], time.time() + 0.3)
            return self.send(200, {"operation_id": "op-consol"})
        if rest == "/operations" and method == "GET":
            pending = any(not consolidated(bank, x) for x in bank["memories"])
            return self.send(200, {"operations": [{"id": "op-consol", "status": "pending" if pending else "completed"}]})
        if re.match(r"^/operations/[^/]+$", rest):
            opid = rest.rsplit("/", 1)[1]
            job = CLONE_OPS.get(opid)
            if job is None:
                return self.send(200, {"operation_id": opid, "status": "completed", "completed_at": "now"})
            if time.time() >= job["ready"]:
                BANKS[job["tgt"]] = job["nb"]
                return self.send(200, {"operation_id": opid, "status": "completed", "completed_at": "now"})
            return self.send(200, {"operation_id": opid, "status": "pending", "completed_at": None})
        if rest == "/clone" and method == "POST":
            tgt = q.get("target_bank_id") or body.get("target_bank_id")
            if not tgt:
                return self.send(422, {"detail": "target_bank_id required"})
            if os.environ.get("MOCK_CLONE") == "fail":
                return self.send(500, {"detail": "clone failed (mock)"})
            if os.environ.get("MOCK_CLONE") == "slow":
                time.sleep(4)
            nb = copy.deepcopy(bank)
            nb["calls"], nb["tin"], nb["tout"], nb["forced_due"] = 0, 0, 0, None
            if os.environ.get("MOCK_CLONE") == "sync":
                BANKS[tgt] = nb
                return self.send(200, {"target_bank_id": tgt})
            opid = f"clone-{tgt}"
            CLONE_OPS[opid] = {"ready": time.time() + float(os.environ.get("MOCK_CLONE_SECONDS", "0.6")), "tgt": tgt, "nb": nb}
            return self.send(202, {"operation_id": opid, "status": "pending"})
        if rest == "/llm-requests/stats":
            return self.send(200, {"total_requests": bank["calls"], "input_tokens": bank["tin"], "output_tokens": bank["tout"]})
        return self.send(404, {"detail": f"mock has no route {method} {rest}"})

    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def do_PUT(self): self.route("PUT")
    def do_PATCH(self): self.route("PATCH")
    def do_DELETE(self): self.route("DELETE")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18888
    print(f"mock hindsight on :{port} (consolidation {CONSOL}s)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
