#!/usr/bin/env python3
"""Dispatcher for the Delphi's Vision software factory. Standard library only (Python 3.8+).

Every tick it:
  1. reads the Linear team (issues, states, "blocks" relations),
  2. syncs from GitHub: a merged PR whose title contains DV-0XX marks that issue Done, an open one marks it In Review,
  3. frees slots for finished, failed or timed-out runs,
  4. starts agents on every issue that is ready, up to --max-active at once.

Ready means: not Done, no `human` label, not a CHECKPOINT or owner sign-off task, every blocker Done, never started
before. Agents are started in their own worktree, either as a visible Orca terminal (--launcher orca) or as a headless
`claude -p` process (--launcher headless). The agent merges its own PR (owner override in the prompt); this tool
never merges, deploys, or touches the production server, and it never reads or prints secrets.

Setup (WSL):
    export LINEAR_API_KEY=lin_api_...      # or put LINEAR_API_KEY=... in ~/.dispatch/env (chmod 600)
    python3 tools/dispatch.py status
    python3 tools/dispatch.py run --once --dry-run
    python3 tools/dispatch.py run                    # loops until Ctrl+C

State lives in ~/.dispatch/ (state.json, prompts/, dispatch.log, runs/). Safe to restart: a started issue is never
started twice. To retry an issue, run:  python3 tools/dispatch.py forget DV-013
"""
import argparse, datetime as dt, json, os, pathlib, re, subprocess, sys, time, urllib.error, urllib.request

URL = os.environ.get("LINEAR_API_URL", "https://api.linear.app/graphql")
DV = re.compile(r"\bDV-\d{3}\b")
HOME = pathlib.Path(os.environ.get("DISPATCH_HOME", str(pathlib.Path.home() / ".dispatch")))
SKIP_TITLE = re.compile(r"CHECKPOINT|owner sign-?off|owner review", re.I)

PROMPT = """You are an autonomous build agent for Delphi's Vision. Your task is {dv} ({ident}): {title}

Follow AGENTS.md and TASKS.md in this repository. Do this task only.

Owner override, taking priority over any "never merge" rule: when `make lint` and `make test` pass, run
`git pull --rebase origin main`, resolve any conflicts, re-run lint and tests, then
`gh pr merge --squash --delete-branch` your own PR. If main moved in the meantime, rebase and retry.
Also waived by the owner: the AGENTS.md rule about not starting Epics 6 to 9 before DV-052, and the screenshot and
400-line PR rules. Only the dependencies listed on {dv} in TASKS.md gate you.
Put {dv} at the start of the PR title and in the commit message.

Rules that stay in force:
- Never read, print, log or commit secrets. Do not contact the production server.
- Do not edit contracts/ without stopping: if a contract contradicts reality, open a needs-owner issue and stop.
- Other agents run in parallel on this machine: do not run `make up` and do not publish host ports. If you need
  Postgres, use a uniquely named compose project with no published ports.
- If a tool or permission prompt blocks you, stop and report the block instead of working around it.
When your PR is merged, print "{dv} merged" and stop.

Linear issue description:
{desc}
"""


class LinearError(Exception):
    pass


def log(msg, path=None):
    line = f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with open(path or HOME / "dispatch.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_key():
    key = os.environ.get("LINEAR_API_KEY", "").strip()
    if key:
        return key
    f = HOME / "env"
    if f.exists():
        if f.stat().st_mode & 0o077:
            sys.exit(f"{f} is readable by others; run: chmod 600 {f}")
        for line in f.read_text().splitlines():
            if line.startswith("LINEAR_API_KEY="):
                return line.split("=", 1)[1].strip()
    sys.exit("Set LINEAR_API_KEY in the environment or in ~/.dispatch/env (chmod 600). Never paste it into chat.")


def gql(key, query, variables=None, tries=4):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    for attempt in range(tries):
        req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json", "Authorization": key, "User-Agent": "dv-dispatch"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < tries - 1:
                time.sleep(2 ** attempt * 2)
                continue
            raise LinearError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}")
        except urllib.error.URLError as e:
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            raise LinearError(f"cannot reach Linear: {e.reason}")
        if data.get("errors"):
            raise LinearError("; ".join(x.get("message", "?") for x in data["errors"]))
        return data["data"]
    raise LinearError("gave up after retries")


Q_TEAM = "query($k:String!){ teams(filter:{key:{eq:$k}}){ nodes{ id key states{ nodes{ id name type } } } } }"
Q_ISSUES = ("query($k:String!,$after:String){ issues(first:100, after:$after, filter:{team:{key:{eq:$k}}}){ pageInfo{ hasNextPage endCursor } "
            "nodes{ id identifier title description priority state{ id name type } labels{ nodes{ name } } "
            "inverseRelations{ nodes{ type issue{ id identifier } } } } } }")
M_MOVE = "mutation($id:String!,$s:String!){ issueUpdate(id:$id, input:{stateId:$s}){ success } }"


def dv_of(text):
    m = DV.search(text or "")
    return m.group(0) if m else None


def find_key(obj, names):
    """First value found under any of `names`, searching nested dicts and lists (Orca's JSON shape is not documented)."""
    if isinstance(obj, dict):
        for n in names:
            if isinstance(obj.get(n), (str, int)) and obj[n] != "":
                return str(obj[n])
        for v in obj.values():
            r = find_key(v, names)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, names)
            if r:
                return r
    return None


class Dispatcher:
    def __init__(self, a):
        self.a = a
        self.key = load_key()
        self.repo = pathlib.Path(a.repo_path).expanduser()
        self.state_file = HOME / "state.json"
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        self.team = None
        self.exclude = {x.strip().upper() for x in a.exclude.split(",") if x.strip()}

    # ---- plumbing
    def save(self):
        if self.a.dry_run:
            return
        HOME.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.state_file)

    def run(self, cmd, cwd=None, check=True):
        r = subprocess.run(cmd, cwd=cwd or self.repo, capture_output=True, text=True, timeout=180)
        if check and r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd[:3])} failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
        return r

    # ---- Linear
    def load(self):
        t = gql(self.key, Q_TEAM, {"k": self.a.team})["teams"]["nodes"]
        if not t:
            raise LinearError(f"no team with key {self.a.team}")
        self.team = t[0]
        self.states = self.team["states"]["nodes"]
        issues, after = [], None
        while True:
            d = gql(self.key, Q_ISSUES, {"k": self.a.team, "after": after})["issues"]
            issues += d["nodes"]
            if not d["pageInfo"]["hasNextPage"]:
                break
            after = d["pageInfo"]["endCursor"]
        self.issues = {i["id"]: i for i in issues}

    def state_id(self, kind):
        names = {"started": ["in progress"], "review": ["in review", "in progress"], "done": ["done"], "backlog": ["backlog", "todo"]}[kind]
        types = {"started": "started", "review": "started", "done": "completed", "backlog": "backlog"}[kind]
        for n in names:
            for s in self.states:
                if s["name"].lower() == n:
                    return s
        return next((s for s in self.states if s["type"] == types), None)

    def move(self, issue, kind):
        s = self.state_id(kind)
        if not s or issue["state"]["id"] == s["id"]:
            return
        log(f"  {issue['identifier']} {dv_of(issue['title'])}: {issue['state']['name']} -> {s['name']}")
        if not self.a.dry_run:
            gql(self.key, M_MOVE, {"id": issue["id"], "s": s["id"]})
        issue["state"] = s

    # ---- GitHub
    def prs(self):
        r = self.run(["gh", "pr", "list", "--state", "all", "--limit", "300", "--json", "number,title,state,url"], check=False)
        if r.returncode != 0:
            log(f"  gh pr list failed, skipping GitHub sync: {(r.stderr or '').strip()[:160]}")
            return None
        out = {}
        for p in json.loads(r.stdout or "[]"):
            d = dv_of(p["title"])
            if d:
                out.setdefault(d, set()).add(p["state"].upper())
        return out

    # ---- selection
    def is_done(self, issue):
        return issue["state"]["type"] in ("completed", "canceled")

    def blockers_done(self, issue):
        for rel in issue["inverseRelations"]["nodes"]:
            if rel["type"] != "blocks":
                continue
            b = self.issues.get(rel["issue"]["id"])
            if b and not self.is_done(b):
                return False
        return True

    def eligible(self, issue):
        d = dv_of(issue["title"])
        if not d or self.is_done(issue):
            return False
        rec = self.state.get(d)
        if rec and not (rec["status"] == "retrying" and time.time() >= rec.get("retry_at", 0)):
            return False
        if issue["state"]["type"] not in ("backlog", "unstarted"):
            return False
        if self.a.require_todo and issue["state"]["name"].lower() != "todo":
            return False
        if any(l["name"].lower() == "human" for l in issue["labels"]["nodes"]):
            return False
        if SKIP_TITLE.search(issue["title"]) or d in self.exclude:
            return False
        return self.blockers_done(issue)

    # ---- launching
    def prompt_file(self, dv, issue):
        d = HOME / "prompts"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{dv}.md"
        f.write_text(PROMPT.format(dv=dv, ident=issue["identifier"], title=issue["title"], desc=issue.get("description") or "(none)"))
        return f

    def orca_repo(self):
        """`id:<repoId>` of this repo in Orca, found from `orca worktree ps --json` (the main worktree whose path is the repo)."""
        if self.a.orca_repo:
            return self.a.orca_repo
        if not hasattr(self, "_orca_repo"):
            self._orca_repo = f"path:{self.repo}"
            try:
                r = self.run(["orca", "worktree", "ps", "--json"], check=False)
                for w in (json.loads(r.stdout or "{}").get("result", {}).get("worktrees") or []):
                    if w.get("repoId") and os.path.realpath(w.get("path", "")) == os.path.realpath(str(self.repo)):
                        self._orca_repo = f"id:{w['repoId']}"
                        break
            except (ValueError, OSError, subprocess.TimeoutExpired):
                pass
            log(f"  orca repo selector: {self._orca_repo}")
        return self._orca_repo

    def launch(self, dv, issue):
        pf = self.prompt_file(dv, issue)
        name = dv.lower()
        extra = self.a.claude_args.strip()
        instr = f"Follow the instructions in {pf}"
        if self.a.launcher == "print":
            log(f"  [print] would launch {dv} with {pf}")
            return {"launcher": "print"}
        if self.a.launcher == "orca":
            cmd0 = ["orca", "worktree", "create", "--repo", self.orca_repo(), "--name", name, "--json"] + self.a.orca_worktree_args.split()
            r = self.run(cmd0)
            info = json.loads(r.stdout or "{}")
            if info.get("ok") is False:
                raise RuntimeError(f"orca worktree create refused: {r.stdout[:300]}")
            # the top-level "id" of Orca's JSON is the request id, so only look for worktree-specific keys
            path, wid = find_key(info.get("result", info), ("path", "worktreePath")), find_key(info.get("result", info), ("worktreeId",))
            if not (path or wid):
                raise RuntimeError(f"could not read a worktree path or id from: {r.stdout[:300]}")
            sel = f"path:{path}" if path else f"id:{wid}"
            cmd = f'claude {extra} "{instr}"'.replace("  ", " ")
            self.run(["orca", "terminal", "create", "--worktree", sel, "--command", cmd, "--json"])
            return {"launcher": "orca", "worktree": path or wid}
        # headless
        root = pathlib.Path(self.a.worktree_root).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        path = root / name
        if not path.exists():
            base = self.a.base
            if self.run(["git", "rev-parse", "--verify", "-q", base], check=False).returncode != 0:
                base = "HEAD"
            self.run(["git", "worktree", "add", "-b", name, str(path), base])
        self.run(["make", "dev-image"], cwd=path, check=False)
        runs = HOME / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        out = open(runs / f"{dv}.log", "ab")
        argv = ["claude", "-p", instr] + (extra.split() if extra else [])
        p = subprocess.Popen(argv, cwd=path, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        return {"launcher": "headless", "worktree": str(path), "pid": p.pid, "log": str(runs / f"{dv}.log")}

    def alive(self, rec):
        if rec.get("launcher") != "headless" or not rec.get("pid"):
            return True  # cannot tell, rely on timeout
        try:
            os.kill(rec["pid"], 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:  # an exited process nobody has reaped yet is a zombie: it is finished
            with open(f"/proc/{rec['pid']}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return False
        except (OSError, IndexError):
            pass
        # a finished child that was not reaped shows as a zombie; reap it if it is ours
        try:
            done, _ = os.waitpid(rec["pid"], os.WNOHANG)
            return done == 0
        except ChildProcessError:
            return True

    # ---- one tick
    def tick(self):
        self.load()
        by_dv = {dv_of(i["title"]): i for i in self.issues.values() if dv_of(i["title"])}
        prs = self.prs()
        now = time.time()
        if prs is not None:
            for dv, kinds in prs.items():
                i = by_dv.get(dv)
                if not i or self.is_done(i):
                    continue
                if "MERGED" in kinds:
                    self.move(i, "done")
                elif "OPEN" in kinds and i["state"]["type"] != "started" or ("OPEN" in kinds and i["state"]["name"].lower() == "in progress"):
                    self.move(i, "review")
        # slots
        for dv, rec in self.state.items():
            if rec["status"] != "running":
                continue
            i = by_dv.get(dv)
            if i and self.is_done(i):
                rec["status"] = "done"
                log(f"  {dv} finished (merged)")
            elif not self.alive(rec):
                rec["status"] = "failed"
                log(f"  WARNING {dv}: agent process ended without a merged PR; see {rec.get('log')}. Not retrying; run `forget {dv}` to retry.")
            elif now - rec["started"] > self.a.max_hours * 3600:
                rec["status"] = "stale"
                log(f"  WARNING {dv}: running for over {self.a.max_hours}h with no merged PR; slot freed, not retried. Check it in Orca.")
        active = sum(1 for r in self.state.values() if r["status"] == "running")
        today = sum(1 for r in self.state.values() if time.strftime("%Y-%m-%d", time.localtime(r["started"])) == time.strftime("%Y-%m-%d"))
        ready = sorted((i for i in self.issues.values() if self.eligible(i)),
                       key=lambda i: (i["priority"] or 9, int(dv_of(i["title"])[3:])))
        log(f"tick: {active} running, {len(ready)} ready, {sum(1 for i in self.issues.values() if self.is_done(i))}/{len(self.issues)} done")
        fails = 0
        for i in ready:
            if active >= self.a.max_active:
                break
            if today >= self.a.max_per_day:
                log(f"  daily launch limit {self.a.max_per_day} reached")
                break
            dv = dv_of(i["title"])
            log(f"  start {dv} ({i['identifier']}) {i['title'][len(dv):].strip()[:60]}")
            if self.a.dry_run:
                active += 1
                today += 1
                continue
            prev = i["state"]
            try:
                self.move(i, "started")
                info = self.launch(dv, i)
            except Exception as e:  # launcher or Linear failure: put the issue back and retry later with backoff
                tries = self.state.get(dv, {}).get("tries", 0) + 1
                gave_up = tries >= self.a.max_tries
                log(f"  FAILED to start {dv} (attempt {tries}/{self.a.max_tries}): {e}" + (" -- giving up; run `forget` to retry" if gave_up else ""))
                s = self.state_id("backlog") if prev["type"] == "backlog" else prev
                i["state"] = prev
                if s:
                    try:
                        gql(self.key, M_MOVE, {"id": i["id"], "s": s["id"]})
                    except LinearError:
                        pass
                self.state[dv] = {"issue": i["identifier"], "status": "failed" if gave_up else "retrying", "tries": tries,
                                  "started": time.time(), "retry_at": time.time() + min(900, 60 * 2 ** tries), "launcher": self.a.launcher}
                self.save()
                fails += 1
                if fails >= 2:  # two failures in one tick looks systemic (Orca closed, no network): stop and wait
                    log("  two launch failures in one tick; waiting for the next tick")
                    break
                continue
            self.state[dv] = dict({"issue": i["identifier"], "status": "running", "started": time.time()}, **info)
            self.save()
            active += 1
            today += 1
        self.save()

    def status(self):
        self.load()
        counts = {}
        for i in self.issues.values():
            counts[i["state"]["name"]] = counts.get(i["state"]["name"], 0) + 1
        print("Linear:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        for dv, r in sorted(self.state.items()):
            age = int((time.time() - r["started"]) / 60)
            print(f"  {dv} {r['issue']:8} {r['status']:8} {age:4} min  {r.get('launcher','')}  {r.get('worktree','')}")
        if not self.state:
            print("  nothing started by the dispatcher yet")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status", "forget"])
    ap.add_argument("ids", nargs="*", help="for forget: DV ids")
    ap.add_argument("--team", default="DEL")
    ap.add_argument("--repo-path", default="~/DelphisVision")
    ap.add_argument("--launcher", choices=["orca", "headless", "print"], default="orca")
    ap.add_argument("--orca-repo", default="", help="value for `orca worktree create --repo` (default: found automatically as id:<repoId>)")
    ap.add_argument("--orca-worktree-args", default="", help="extra flags for `orca worktree create`, for example '--setup run'")
    ap.add_argument("--claude-args", default="", help="extra arguments for claude, for example a model or permission mode")
    ap.add_argument("--worktree-root", default="~/dispatch-worktrees", help="headless launcher only")
    ap.add_argument("--base", default="origin/main", help="headless launcher only")
    ap.add_argument("--max-active", type=int, default=4)
    ap.add_argument("--max-per-day", type=int, default=60)
    ap.add_argument("--max-tries", type=int, default=4, help="launch attempts per issue (with growing waits) before it is marked failed")
    ap.add_argument("--max-hours", type=float, default=3.0, help="free the slot of a run with no merged PR after this long")
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--exclude", default="DV-010,DV-026,DV-080,DV-081,DV-082,DV-092",
                    help="owner-only issues the dispatcher must never start (they need the production box, real keys or a person). "
                         "Issues labeled human and CHECKPOINT or owner sign-off tasks are skipped too.")
    ap.add_argument("--require-todo", action="store_true", help="only start issues you moved to Todo (default: Backlog or Todo)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.cmd == "forget":
        f = HOME / "state.json"
        st = json.loads(f.read_text()) if f.exists() else {}
        for d in a.ids:
            print(("forgot " if st.pop(d, None) else "not found: ") + d)
        f.write_text(json.dumps(st, indent=1))
        return
    d = Dispatcher(a)
    if a.cmd == "status":
        d.status()
        return
    log(f"dispatcher start: team {a.team}, launcher {a.launcher}, max {a.max_active} active{' (DRY RUN)' if a.dry_run else ''}")
    while True:
        try:
            d.tick()
        except (LinearError, RuntimeError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as e:
            log(f"tick failed: {e}")
        if a.once:
            break
        time.sleep(a.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopped")
