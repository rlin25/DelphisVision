#!/usr/bin/env python3
"""Agent mailbox and visibility page for the Delphi's Vision software factory. Standard library only.

One append-only file, ~/.dispatch/mailbox.jsonl (override the folder with DISPATCH_HOME). Agents and the dispatcher append
one JSON line per message; nothing else is needed, no server for agents, no credentials.

Agents (the dispatcher sets DISPATCH_AGENT in their environment):
    python3 agentmail.py send --to DV-014 --type handoff --subject "API shape" --body "..."     (body "-" reads stdin)
    python3 agentmail.py inbox            # unread messages for me and @all, then marks them read
    python3 agentmail.py inbox --peek     # read without marking
Owner:
    python3 agentmail.py list --limit 30
    python3 agentmail.py serve            # http://127.0.0.1:8787 : live timeline, who-talks-to-whom, agent status, send box

Types: info, status, handoff, question, escalation, spawn-request (to dispatcher: asks for a helper agent), event (dispatcher only). Messages to "owner" of type
question or escalation are mirrored by the dispatcher as comments on the sender's Linear issue.
"""
import argparse, datetime as dt, json, os, pathlib, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TYPES = ("info", "status", "handoff", "question", "escalation", "event", "spawn-request")
MAX_BODY = 8000


def home():
    return pathlib.Path(os.environ.get("DISPATCH_HOME", str(pathlib.Path.home() / ".dispatch")))


def box():
    return home() / "mailbox.jsonl"


def me():
    return os.environ.get("DISPATCH_AGENT", "")


def append(frm, to, typ="info", subject="", body="", thread=None):
    """Append one message; safe for many writers at once. Returns the record."""
    if typ not in TYPES:
        raise ValueError(f"type must be one of {', '.join(TYPES)}")
    rec = {"id": f"{int(time.time() * 1000):013d}-{os.urandom(2).hex()}", "ts": dt.datetime.now().isoformat(timespec="seconds"),
           "from": str(frm)[:80], "to": str(to)[:80], "type": typ, "subject": str(subject)[:200], "body": str(body)[:MAX_BODY]}
    if thread:
        rec["thread"] = str(thread)[:80]
    home().mkdir(parents=True, exist_ok=True)
    fd = os.open(box(), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (json.dumps(rec) + "\n").encode())
    finally:
        os.close(fd)
    return rec


def read_all(after=""):
    out = []
    try:
        with open(box(), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue  # a torn or foreign line is skipped, never fatal
                if isinstance(m, dict) and m.get("id", "") > after:
                    out.append(m)
    except OSError:
        pass
    return out


def _cursor(agent):
    return home() / "cursors" / agent.replace("/", "_")


def inbox(agent, peek=False, everything=False):
    cur = "" if everything or not _cursor(agent).exists() else _cursor(agent).read_text().strip()
    msgs = [m for m in read_all(cur) if m["from"] != agent and (m["to"] in (agent, "@all"))]
    if msgs and not peek and not everything:
        _cursor(agent).parent.mkdir(parents=True, exist_ok=True)
        # advance to the newest message seen in the whole box, so unrelated traffic is not rescanned
        _cursor(agent).write_text(read_all(cur)[-1]["id"])
    return msgs


def fmt(m):
    head = f"[{m['ts']}] {m['from']} -> {m['to']}  ({m['type']})  {m['subject']}"
    return head + ("\n" + "\n".join("    " + l for l in m["body"].splitlines()) if m.get("body") else "")


# ---- visibility page
PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Factory mail</title><style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2230;--mut:#667085;--line:#e3e6ec;--acc:#2f5bea}
@media(prefers-color-scheme:dark){:root{--bg:#12151c;--card:#1b2029;--ink:#e8ebf2;--mut:#98a2b3;--line:#2a313d;--acc:#7da2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,sans-serif}
header{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:12px 16px;border-bottom:1px solid var(--line);background:var(--card)}
h1{font-size:16px;margin:0 8px 0 0}input,select,textarea,button{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:5px 8px}
button{background:var(--acc);color:#fff;border:0;cursor:pointer}a{color:var(--acc)}
main{display:grid;grid-template-columns:260px 1fr 300px;gap:12px;padding:12px 16px;align-items:start}
@media(max-width:1000px){main{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px}.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:0 0 8px}
.msg{border-bottom:1px solid var(--line);padding:8px 0;cursor:pointer}.msg:last-child{border:0}.meta{color:var(--mut);font-size:12px}
.chip{display:inline-block;border-radius:10px;padding:0 8px;font-size:11px;border:1px solid var(--line);margin-right:6px}
.t-escalation{border-color:#d92d20;color:#d92d20}.t-question{border-color:#b54708;color:#b54708}.t-handoff{border-color:#067647;color:#067647}.t-event{color:var(--mut)}
.body{white-space:pre-wrap;margin-top:6px;display:none}.msg.open .body{display:block}
.ag{display:flex;justify-content:space-between;gap:6px;padding:3px 0;font-size:13px;cursor:pointer}.st-running{color:#067647}.st-failed,.st-stale{color:#d92d20}.st-done{color:var(--mut)}
table{border-collapse:collapse;font-size:12px;width:100%}td,th{border:1px solid var(--line);padding:2px 5px;text-align:center}th{color:var(--mut);font-weight:500}
</style></head><body>
<header><h1>Factory mail</h1>
<select id="fa"><option value="">all agents</option></select><select id="ft"><option value="">all types</option></select>
<input id="q" placeholder="search" size="18"><label><input type="checkbox" id="ev" checked> dispatcher events</label>
<span class="meta" id="cnt"></span><span style="flex:1"></span><a id="obs" href="#" target="_blank" rel="noopener">tool-call view (agents-observe)</a></header>
<main><div class="card"><h2>Agents</h2><div id="agents"></div><h2 style="margin-top:14px">Main</h2><div id="health" class="meta"></div></div>
<div class="card"><h2>Timeline</h2><div id="tl"></div></div>
<div><div class="card"><h2>Who talks to whom</h2><div id="mx"></div></div>
<div class="card" style="margin-top:12px"><h2>Message an agent as owner</h2>
<input id="to" placeholder="to (DV-014, @all)" style="width:100%;margin-bottom:6px"><input id="sub" placeholder="subject" style="width:100%;margin-bottom:6px">
<textarea id="bd" rows="3" placeholder="body" style="width:100%"></textarea><button id="send" style="margin-top:6px">Send</button> <span id="sres" class="meta"></span></div></div></main>
<script>
const $=id=>document.getElementById(id);let all=[],last="";
document.getElementById("obs").href="http://"+location.hostname+":4981";
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e};
function render(){const fa=$("fa").value,ft=$("ft").value,q=$("q").value.toLowerCase(),ev=$("ev").checked;
 const v=all.filter(m=>(ev||m.type!=="event")&&(!fa||m.from===fa||m.to===fa)&&(!ft||m.type===ft)&&(!q||(m.subject+m.body+m.from+m.to).toLowerCase().includes(q)));
 $("cnt").textContent=v.length+" of "+all.length+" messages";const tl=$("tl");tl.textContent="";
 v.slice(-300).reverse().forEach(m=>{const d=el("div","msg");const h=el("div");h.append(el("span","chip t-"+m.type,m.type),el("b",0,m.from+" → "+m.to),el("span","meta","  "+m.ts.replace("T"," ")));
  d.append(h,el("div",0,m.subject),el("div","body",m.body||"(no body)"));d.onclick=()=>d.classList.toggle("open");tl.append(d)});
 const names=[...new Set(all.flatMap(m=>[m.from,m.to]))].sort(),cur=$("fa").value;
 if($("fa").options.length!==names.length+1){$("fa").textContent="";$("fa").append(new Option("all agents",""));names.forEach(n=>$("fa").append(new Option(n,n)));$("fa").value=cur}
 const types=[...new Set(all.map(m=>m.type))];if($("ft").options.length!==types.length+1){const c=$("ft").value;$("ft").textContent="";$("ft").append(new Option("all types",""));types.forEach(n=>$("ft").append(new Option(n,n)));$("ft").value=c}
 const cnt={},src=[...new Set(v.filter(m=>m.from!=="dispatcher").map(m=>m.from))].slice(0,12),dst=[...new Set(v.filter(m=>m.from!=="dispatcher").map(m=>m.to))].slice(0,12);
 v.filter(m=>m.from!=="dispatcher").forEach(m=>{cnt[m.from+"|"+m.to]=(cnt[m.from+"|"+m.to]||0)+1});
 const t=el("table"),hr=el("tr");hr.append(el("th",0,"from \\ to"));dst.forEach(x=>hr.append(el("th",0,x)));t.append(hr);
 src.forEach(s=>{const r=el("tr");r.append(el("th",0,s));dst.forEach(x=>r.append(el("td",0,cnt[s+"|"+x]||"")));t.append(r)});$("mx").textContent="";$("mx").append(src.length?t:el("span","meta","no agent-to-agent messages yet"))}
async function poll(){try{const r=await fetch("api/messages?after="+encodeURIComponent(last));const j=await r.json();if(j.length){all=all.concat(j);last=all[all.length-1].id;render()}
 const s=await (await fetch("api/agents")).json();const a=$("agents");a.textContent="";
 Object.entries(s.state).sort().forEach(([k,r])=>{const d=el("div","ag");d.append(el("span",0,k),el("span","st-"+r.status,r.status));d.onclick=()=>{$("fa").value=k;render()};a.append(d)});
 const h=s.health||{};$("health").textContent=h.status?("origin/main "+h.status+(h.sha?" at "+h.sha.slice(0,7):"")+(h.paused?" (launches paused)":"")):"not checked yet"}catch(e){}}
["fa","ft","q","ev"].forEach(i=>$(i).addEventListener("input",render));
$("send").onclick=async()=>{const r=await fetch("api/send",{method:"POST",headers:{"Content-Type":"application/json","X-Mail":"1"},body:JSON.stringify({to:$("to").value,subject:$("sub").value,body:$("bd").value})});
 $("sres").textContent=r.ok?"sent":"failed";if(r.ok){$("bd").value="";poll()}};
poll();setInterval(poll,3000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        h = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return h in ("127.0.0.1", "localhost", "::1")  # blocks DNS-rebinding pages from other sites

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "{}")
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html")
        if u.path.endswith("/api/messages"):
            after = parse_qs(u.query).get("after", [""])[0]
            return self._send(200, json.dumps(read_all(after)[-2000:]))
        if u.path.endswith("/api/agents"):
            out = {"state": {}, "health": {}}
            for name, key in (("state.json", "state"), ("meta.json", "meta")):
                try:
                    d = json.loads((home() / name).read_text())
                except (OSError, ValueError):
                    d = {}
                if key == "state":
                    out["state"] = {k: {"status": v.get("status", "?")} for k, v in d.items() if isinstance(v, dict)}
                else:
                    out["health"] = d.get("health", {})
            return self._send(200, json.dumps(out))
        self._send(404, "{}")

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Mail") != "1" or not self.path.endswith("/api/send"):
            return self._send(403, "{}")
        try:
            n = min(int(self.headers.get("Content-Length", "0")), 20000)
            d = json.loads(self.rfile.read(n) or b"{}")
            to = str(d.get("to", "")).strip()
            if not to:
                return self._send(400, '{"error":"to is required"}')
            m = append("owner", to, "info", d.get("subject", "") or "(from owner)", d.get("body", ""))
            self._send(200, json.dumps(m))
        except (ValueError, OSError):
            self._send(400, "{}")


def serve(port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"mail page on http://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
    srv.serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send")
    s.add_argument("--to", required=True, help="an agent id such as DV-014, owner, or @all")
    s.add_argument("--type", default="info", choices=TYPES)
    s.add_argument("--subject", required=True)
    s.add_argument("--body", default="", help='text, or "-" to read stdin')
    s.add_argument("--thread", default=None)
    s.add_argument("--from", dest="frm", default=None)
    i = sub.add_parser("inbox")
    i.add_argument("--peek", action="store_true")
    i.add_argument("--all", action="store_true", help="every message to me, read or not")
    i.add_argument("--as", dest="agent", default=None)
    l = sub.add_parser("list")
    l.add_argument("--limit", type=int, default=30)
    v = sub.add_parser("serve")
    v.add_argument("--port", type=int, default=8787)
    a = ap.parse_args(argv)
    if a.cmd == "send":
        frm = a.frm or me() or "owner"
        body = sys.stdin.read() if a.body == "-" else a.body
        m = append(frm, a.to, a.type, a.subject, body, a.thread)
        print(f"sent {m['id']} {frm} -> {a.to}")
    elif a.cmd == "inbox":
        agent = a.agent or me()
        if not agent:
            sys.exit("who are you? set DISPATCH_AGENT or pass --as")
        msgs = inbox(agent, a.peek, a.all)
        print("\n".join(fmt(m) for m in msgs) if msgs else "no new messages")
    elif a.cmd == "list":
        for m in read_all()[-a.limit:]:
            print(fmt(m))
    else:
        serve(a.port)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
