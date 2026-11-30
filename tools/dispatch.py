#!/usr/bin/env python3
"""Dispatcher and orchestrator for the Delphi's Vision software factory. Standard library only (Python 3.8+).

Every tick it:
  1. reads the Linear team (issues, states, "blocks" relations),
  2. syncs from GitHub: a merged PR whose title contains DV-0XX marks that issue Done, an open one marks it In Review,
  3. frees slots for finished, failed or timed-out runs,
  4. reacts to a fixed list of triggers by starting "emergent" agents (see below),
  5. starts task agents on every issue that is ready, up to --max-active at once.

Ready means: not Done, no `human` label, not a CHECKPOINT or owner sign-off task, not in --exclude, every blocker Done,
never started before. Task agents get their own worktree and run as a visible Orca terminal (--launcher orca) or a
headless `claude -p` (--launcher headless). They merge their own PRs (owner override in the prompt).

Emergent agents are started ONLY by this script, ONLY for these triggers (agents cannot spawn agents), each with its own
Linear issue labeled `emergent` for audit and its own caps:
  fix     main is red (`--health-cmd` fails on a new origin/main): task launches pause until main is green again
  rev     a task's PR merged: a reviewer checks the diff against AGENTS.md, the contracts and the Done-when line
  resume  a task agent died or went stale with no merged PR: a new agent continues in the same worktree
  res     an open GitHub issue labeled `needs-owner`: a resolver makes the smallest contract-change PR and merges it
  plan    an open GitHub issue labeled `too-big`: a planner writes a split plan; this script applies it to Linear
This script itself never merges, deploys, or touches the production server, and never reads or prints secrets.

Setup (WSL):
    key in ~/.dispatch/env as LINEAR_API_KEY=... (chmod 600), or exported in the environment
    python3 tools/dispatch.py status
    python3 tools/dispatch.py run --once --dry-run
    python3 tools/dispatch.py run                    # loops until Ctrl+C

Mailbox and live page: python3 tools/dispatch.py dashboard  (http://127.0.0.1:8787); agents use tools/agentmail.py.
State lives in ~/.dispatch/ (state.json, meta.json, prompts/, done/, plans/, health/, runs/, dispatch.log). Safe to
restart: nothing is started twice. To retry: python3 tools/dispatch.py forget DV-013   (or EMG-rev-DV-013)
"""
import argparse, datetime as dt, json, os, pathlib, re, shlex, subprocess, sys, time, urllib.error, urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import agentmail  # the agent mailbox (tools/agentmail.py); the dispatcher also writes its events there

URL = os.environ.get("LINEAR_API_URL", "https://api.linear.app/graphql")
DV = re.compile(r"\bDV-\d{3}\b")
NOT_TASK_PR = re.compile(r"^\s*(REVIEW-FIX|FIX|CONTRACT|PLAN|HELP)\b", re.I)
HOME = pathlib.Path(os.environ.get("DISPATCH_HOME", str(pathlib.Path.home() / ".dispatch")))
SKIP_TITLE = re.compile(r"CHECKPOINT|owner sign-?off|owner review", re.I)

RULES = """Rules that stay in force:
- Never read, print, log or commit secrets. Do not contact the production server.
- Other agents run in parallel on this machine: do not run `make up` and do not publish host ports. If you need
  Postgres, use a uniquely named compose project with no published ports.
- If a tool or permission prompt blocks you, stop and report the block instead of working around it."""

MERGE_RULE = """When `make lint` and `make test` pass, run `git pull --rebase origin main`, resolve any conflicts, re-run lint and
tests, then `gh pr merge --squash --delete-branch` your own PR. If main moved in the meantime, rebase and retry."""

PROMPT = """You are an autonomous build agent for Delphi's Vision. Your task is {dv} ({ident}): {title}

Follow AGENTS.md and TASKS.md in this repository. Do this task only.

Owner override, taking priority over any "never merge" rule: {merge}
Also waived by the owner: the AGENTS.md rule about not starting Epics 6 to 9 before DV-052, and the screenshot and
400-line PR rules. Only the dependencies listed on {dv} in TASKS.md gate you.
Put {dv} at the start of the PR title and in the commit message.

{rules}
- If a contract contradicts reality, do not edit it yourself. Run `gh label create needs-owner 2>/dev/null; gh issue create
  --label needs-owner --title "{dv}: <short problem>" --body "<what you found, expected, and the smallest fix>"`, then stop.
  A resolver agent will fix it and a new agent will continue your work.
- If the task is too big to finish in one session, run `gh label create too-big 2>/dev/null; gh issue create --label too-big
  --title "{dv}: too big" --body "<how you would split it>"`, then stop.
When your PR is merged, print "{dv} merged" and stop.

Linear issue description:
{desc}
"""

RESUME_PROMPT = """You are continuing {dv} ({ident}): {title}. A previous agent in this worktree {why}.
First look at the situation: `git status`, `git log --oneline -5`, any open PR for this branch (`gh pr list --head $(git branch --show-current)`),
and whether another agent session is still actively changing files here (if files change while you look, stop). Then finish the
task. Follow AGENTS.md and TASKS.md.

Owner override: {merge}
Put {dv} at the start of the PR title and in the commit message. {rules}
Linear issue description:
{desc}
"""

MAIL_RULE = """
Mailbox (other agents and the owner can message you; you can message them). Your id is {me}.
- At the start, and again before you stop, run: python3 {tool} inbox
- To hand something to another task, ask a question, or flag a problem: python3 {tool} send --to <DV-id or owner> --type <handoff|question|escalation|info> --subject "..." --body "..."
  `python3 {tool} list --limit 30` shows recent traffic, including which tasks the dispatcher has started, so you can see who is active.
  Use type escalation or question with --to owner when a person must decide; it is copied to the Linear issue. Keep messages short and factual. Never put secrets in a message.{spawn}
"""

SPAWN_RULE = """
- If a self-contained piece of side work would unblock you (a research question, a test harness, a refactor that does not touch your files), ask the dispatcher for a helper:
  python3 {tool} send --to dispatcher --type spawn-request --subject "<short title>" --body "<exactly what to do, which files to read, how you will know it is done>"
  The dispatcher decides (caps apply, at most {n} helpers per agent, helpers cannot ask for more) and replies in your inbox. The helper messages you when it finishes. Do not wait idle: carry on with your own work and check your inbox."""

HELP_PROMPT = """You are a helper agent for Delphi's Vision, started at the request of {req}, who is working on {dv}.
REQUEST TITLE: {title}
REQUEST:
{body}
Do exactly this and nothing more; do not touch the files {req} is likely editing unless the request says so. Follow AGENTS.md and the contracts.
If you change code, open a PR titled "HELP {dv}: <what>" and {merge_lc}
When done (or if you cannot do it), send {req} a short mail with the result: python3 {tool} send --to {req} --type handoff --subject "helper result" --body "<what you did, where it is, what is left>". {rules}
"""

DONE_LINE = "\nWhen you are completely finished, run: mkdir -p {d} && touch {marker}\nand then stop.\n"

EMERGENT = {
    "fix": """You are a fixer agent for Delphi's Vision. origin/main (commit {sha}) fails `{cmd}`; new task launches are paused until it passes.
Reproduce it in this worktree, find the cause (usually the most recent merges: `git log --oneline -8`), and fix it on a branch with a
PR titled "FIX: main red at {short}". {merge}
{rules}
Log of the failed check: {log}
""",
    "rev": """You are a reviewer agent for Delphi's Vision. Task {dv} was merged by its author with no human review (PR(s) {prs}).
Read the diff (`gh pr diff <number>`), TASKS.md row for {dv} (its Done-when line), AGENTS.md, DECISIONS.md and the files in contracts/.
Check: does it meet the Done-when line, does it follow the contracts and the fixed decisions, are tests meaningful, any secret or
hard-coded value, any module reaching into another's internals, anything that will block the tasks that depend on it.
If you find real problems, fix them on a branch with a PR titled "REVIEW-FIX {dv}: <what>" and {merge_lc}
Do not nitpick style. If the work is sound, change nothing. {rules}
""",
    "res": """You are a resolver agent for Delphi's Vision. An agent stopped because of this GitHub issue (needs-owner #{n}):
TITLE: {title}
BODY:
{body}
Decide the smallest correct change. If a file in contracts/ or the schema must change, make that change on its own branch with a PR titled
"CONTRACT: <what>" labeled contract-change, update the drift tests so they pass, and {merge_lc}
Then comment on issue #{n} with exactly what changed and why (the owner will audit this later) and close it. If it is not a contract
problem, answer on the issue with the fix instead. {rules}
""",
    "plan": """You are a planner agent for Delphi's Vision. An agent found {dv} too big (GitHub issue too-big #{n}):
TITLE: {title}
BODY:
{body}
Read TASKS.md for {dv}, AGENTS.md and the contracts it touches. Split it into 2 to 6 sub-tasks, each doable by one agent in one session,
each with a clear done-when. Write ONLY this JSON to {plan} (nothing else in the file):
{{"parent": "{dv}", "subtasks": [{{"key": "a", "title": "...", "description": "what to build, which files to read, done-when", "deps": [], "labels": []}}]}}
"deps" lists sibling keys (like "a") or existing task ids (like "DV-012"); leave it empty for tasks that can start right away. Do not
write code. Close issue #{n} with a comment saying the plan was written. {rules}
""",
}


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


Q_TEAM = "query($k:String!){ teams(filter:{key:{eq:$k}}){ nodes{ id key states{ nodes{ id name type } } labels{ nodes{ id name } } } } }"
Q_ISSUES = ("query($k:String!,$after:String){ issues(first:100, after:$after, filter:{team:{key:{eq:$k}}}){ pageInfo{ hasNextPage endCursor } "
            "nodes{ id identifier title description priority state{ id name type } labels{ nodes{ name } } "
            "inverseRelations{ nodes{ type issue{ id identifier } } } } } }")
M_MOVE = "mutation($id:String!,$s:String!){ issueUpdate(id:$id, input:{stateId:$s}){ success } }"
M_CREATE = "mutation($i:IssueCreateInput!){ issueCreate(input:$i){ success issue{ id identifier } } }"
M_REL = "mutation($i:IssueRelationCreateInput!){ issueRelationCreate(input:$i){ success } }"
M_COMMENT = "mutation($i:CommentCreateInput!){ commentCreate(input:$i){ success } }"
M_LABEL = "mutation($i:IssueLabelCreateInput!){ issueLabelCreate(input:$i){ success issueLabel{ id } } }"


def dv_of(text):
    m = DV.search(text or "")
    return m.group(0) if m else None


def safe(text):
    """Titles of audit issues must not look like task ids (DV-013), or the dispatcher would confuse them with the task."""
    return DV.sub(lambda m: "task " + m.group(0)[3:], text or "")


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


def agent_id(key):
    """Mail identity: a resumed agent keeps the task id (DV-013-resume1 -> DV-013) so mail still reaches it."""
    return re.sub(r"-resume\d+$", "", key)


def is_emg(key):
    return key.startswith("EMG-")


class Dispatcher:
    def __init__(self, a):
        self.a = a
        self.key = load_key()
        self.repo = pathlib.Path(a.repo_path).expanduser()
        self.state_file, self.meta_file = HOME / "state.json", HOME / "meta.json"
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        self.meta = json.loads(self.meta_file.read_text()) if self.meta_file.exists() else {}
        for k, v in (("health", {}), ("reviewed", []), ("resolved", {}), ("planned", {}), ("emergent_seq", 0)):
            self.meta.setdefault(k, v)
        self.team = None
        self.exclude = {x.strip().upper() for x in a.exclude.split(",") if x.strip()}

    # ---- plumbing
    def save(self):
        if self.a.dry_run:
            return
        HOME.mkdir(parents=True, exist_ok=True)
        for f, data in ((self.state_file, self.state), (self.meta_file, self.meta)):
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(f)

    def run(self, cmd, cwd=None, check=True, timeout=180):
        r = subprocess.run(cmd, cwd=cwd or self.repo, capture_output=True, text=True, timeout=timeout)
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
        names = {"started": ["in progress"], "review": ["in review", "in progress"], "done": ["done"], "backlog": ["backlog", "todo"],
                 "canceled": ["canceled", "cancelled"]}[kind]
        types = {"started": "started", "review": "started", "done": "completed", "backlog": "backlog", "canceled": "canceled"}[kind]
        for n in names:
            for s in self.states:
                if s["name"].lower() == n:
                    return s
        return next((s for s in self.states if s["type"] == types), None)

    def move(self, issue, kind):
        s = self.state_id(kind)
        if not s or issue["state"]["id"] == s["id"]:
            return
        log(f"  {issue['identifier']} {dv_of(issue['title']) or safe(issue['title'])[:30]}: {issue['state']['name']} -> {s['name']}")
        if not self.a.dry_run:
            gql(self.key, M_MOVE, {"id": issue["id"], "s": s["id"]})
        issue["state"] = s

    def label_id(self, name):
        for l in self.team.get("labels", {}).get("nodes", []):
            if l["name"].lower() == name.lower():
                return l["id"]
        res = gql(self.key, M_LABEL, {"i": {"name": name, "teamId": self.team["id"]}})
        lid = res["issueLabelCreate"]["issueLabel"]["id"]
        self.team.setdefault("labels", {}).setdefault("nodes", []).append({"id": lid, "name": name})
        return lid

    def audit_open(self, title, desc):
        """One Linear issue per emergent agent, labeled `emergent`, so every automatic action is visible. Best effort."""
        if self.a.no_audit or self.a.dry_run:
            return None
        try:
            inp = {"teamId": self.team["id"], "title": f"[emergent] {safe(title)}", "description": safe(desc), "labelIds": [self.label_id("emergent")]}
            s = self.state_id("started")
            if s:
                inp["stateId"] = s["id"]
            return gql(self.key, M_CREATE, {"i": inp})["issueCreate"]["issue"]["id"]
        except Exception as e:
            log(f"  (audit issue not created: {e})")
            return None

    def audit_close(self, rec):
        if rec.get("audit") and not self.a.dry_run:
            s = self.state_id("done")
            try:
                if s:
                    gql(self.key, M_MOVE, {"id": rec["audit"], "s": s["id"]})
            except LinearError as e:
                log(f"  (audit issue not closed: {e})")

    # ---- mailbox
    def mail(self, to, subject, body="", typ="event"):
        """Record a dispatcher event in the mailbox (best effort, never blocks the loop)."""
        if self.a.no_mail or self.a.dry_run:
            return
        try:
            agentmail.append("dispatcher", to, typ, subject, body)
        except (OSError, ValueError) as e:
            log(f"  (mailbox write failed: {e})")

    def mail_tick(self, by_dv):
        """Copy owner-directed questions and escalations to the sender's Linear issue, once each."""
        if self.a.no_mail:
            return
        cur = self.meta.setdefault("mail_cursor", "")
        for m in agentmail.read_all(cur)[:20]:
            self.meta["mail_cursor"] = m["id"]
            if m["to"] == "dispatcher" and m["type"] == "spawn-request":
                self.spawn_request(m)
                continue
            if m["to"] != "owner" or m["type"] not in ("question", "escalation") or m["from"] in ("owner", "dispatcher"):
                continue
            i = by_dv.get(dv_of(m["from"]) or "")
            log(f"  MAIL {m['type']} from {m['from']}: {m['subject'][:70]}" + ("" if i else " (no Linear issue to copy it to)"))
            if i and not self.a.dry_run:
                try:
                    gql(self.key, M_COMMENT, {"i": {"issueId": i["id"], "body": safe(f"Agent mail ({m['type']}) from {m['from']}: {m['subject']}\n\n{m['body']}")}})
                except LinearError as e:
                    log(f"  (comment not posted: {e})")
        self.save()

    def spawn_request(self, m):
        frm = m["from"]

        def reply(subject, body=""):
            self.mail(frm, subject, body, typ="info")
        if self.a.no_spawn_requests or self.a.no_emergent:
            return reply("spawn request declined", "helpers are switched off")
        if frm not in self.state or is_emg(frm) or not dv_of(frm):
            return log(f"  MAIL spawn-request from {frm} ignored (only running task agents may ask for helpers)")
        n = 1 + sum(1 for k in self.state if k.startswith(f"EMG-help-{frm}-"))
        if n > self.a.max_helpers:
            return reply("spawn request declined", f"you already used your {self.a.max_helpers} helpers")
        ident, title = f"help-{frm}-{n}", f"helper {n} for {frm}: {m['subject'][:60]}"
        text = HELP_PROMPT.format(req=frm, dv=frm, title=m["subject"], body=m["body"] or "(no details)", merge_lc=" ".join(MERGE_RULE.split()),
                                       tool=pathlib.Path(agentmail.__file__).resolve(), rules=RULES)
        log(f"  MAIL spawn-request from {frm}: {m['subject'][:60]}")
        if self.a.dry_run:
            return
        if self.spawn_emergent("help", ident, title, text, extra={"dv": frm, "requester": frm}):
            reply(f"helper started: EMG-{ident}", "it will message you when it finishes; keep working meanwhile")
        else:
            reply("spawn request declined", "at capacity or backing off after a failed start; send it again in a few minutes")

    # ---- GitHub
    def prs(self):
        r = self.run(["gh", "pr", "list", "--state", "all", "--limit", "300", "--json", "number,title,state,url"], check=False)
        if r.returncode != 0:
            log(f"  gh pr list failed, skipping GitHub sync: {(r.stderr or '').strip()[:160]}")
            return None, {}
        kinds, merged = {}, {}
        for p in json.loads(r.stdout or "[]"):
            if NOT_TASK_PR.match(p["title"]):
                continue
            d = dv_of(p["title"])
            if d:
                kinds.setdefault(d, set()).add(p["state"].upper())
                if p["state"].upper() == "MERGED":
                    merged.setdefault(d, []).append(p["number"])
        return kinds, merged

    def gh_issues(self, label):
        r = self.run(["gh", "issue", "list", "--label", label, "--state", "open", "--limit", "50", "--json", "number,title,body"], check=False)
        if r.returncode != 0:
            return []
        try:
            return json.loads(r.stdout or "[]")
        except ValueError:
            return []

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

    def retry_ok(self, rec):
        return rec is None or (rec["status"] == "retrying" and time.time() >= rec.get("retry_at", 0))

    def eligible(self, issue):
        d = dv_of(issue["title"])
        if not d or self.is_done(issue) or not self.retry_ok(self.state.get(d)):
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
    def write_prompt(self, key, text):
        d = HOME / "prompts"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{key}.md"
        if not self.a.no_mail:
            tool = pathlib.Path(agentmail.__file__).resolve()
            sp = "" if is_emg(key) else SPAWN_RULE.format(tool=tool, n=self.a.max_helpers)
            text += MAIL_RULE.format(me=agent_id(key), tool=tool, spawn=sp)
        f.write_text(text)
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

    def spawn(self, name, prompt_text, key, existing=None):
        """Start one claude agent with this prompt, in a new worktree `name` or in the existing worktree path/selector."""
        pf = self.write_prompt(key, prompt_text)
        extra = self.a.claude_args.strip()
        instr = f"Follow the instructions in {pf}"
        if self.a.launcher == "print":
            log(f"  [print] would launch {key} with {pf}")
            return {"launcher": "print"}
        if self.a.launcher == "orca":
            if existing:
                sel, shown = (f"path:{existing}" if existing.startswith("/") else f"id:{existing}"), existing
            else:
                cmd0 = ["orca", "worktree", "create", "--repo", self.orca_repo(), "--name", name, "--json"] + self.a.orca_worktree_args.split()
                r = self.run(cmd0)
                info = json.loads(r.stdout or "{}")
                if info.get("ok") is False:
                    raise RuntimeError(f"orca worktree create refused: {r.stdout[:300]}")
                # the top-level "id" of Orca's JSON is the request id, so only look for worktree-specific keys
                path, wid = find_key(info.get("result", info), ("path", "worktreePath")), find_key(info.get("result", info), ("worktreeId",))
                if not (path or wid):
                    raise RuntimeError(f"could not read a worktree path or id from: {r.stdout[:300]}")
                sel, shown = (f"path:{path}" if path else f"id:{wid}"), (path or wid)
            cmd = f'DISPATCH_AGENT={shlex.quote(agent_id(key))} DISPATCH_HOME={shlex.quote(str(HOME))} claude {extra} "{instr}"'.replace("  ", " ")
            self.run(["orca", "terminal", "create", "--worktree", sel, "--command", cmd, "--json"])
            return {"launcher": "orca", "worktree": shown}
        # headless
        if existing:
            path = pathlib.Path(existing)
        else:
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
        out = open(runs / f"{key}.log", "ab")
        argv = ["claude", "-p", instr] + (extra.split() if extra else [])
        env = dict(os.environ, DISPATCH_AGENT=agent_id(key), DISPATCH_HOME=str(HOME))
        p = subprocess.Popen(argv, cwd=path, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env=env)
        return {"launcher": "headless", "worktree": str(path), "pid": p.pid, "log": str(runs / f"{key}.log")}

    def launch_task(self, dv, issue):
        text = PROMPT.format(dv=dv, ident=issue["identifier"], title=issue["title"], desc=issue.get("description") or "(none)",
                             merge=" ".join(MERGE_RULE.split()), rules=RULES)
        return self.spawn(dv.lower(), text, dv)

    def alive(self, rec):
        if rec.get("launcher") != "headless" or not rec.get("pid"):
            return True  # cannot tell, rely on timeouts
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
        try:
            done, _ = os.waitpid(rec["pid"], os.WNOHANG)
            return done == 0
        except ChildProcessError:
            return True

    # ---- emergent agents
    def emergent_counts(self):
        today = time.strftime("%Y-%m-%d")
        act = sum(1 for k, r in self.state.items() if is_emg(k) and r["status"] == "running")
        day = sum(1 for k, r in self.state.items() if is_emg(k) and time.strftime("%Y-%m-%d", time.localtime(r["started"])) == today)
        return act, day

    def spawn_emergent(self, kind, ident, title, prompt, existing=None, extra=None):
        """Returns True if started (or would be, in a dry run), False if skipped or failed. Never raises."""
        key = f"EMG-{ident}"
        if not self.retry_ok(self.state.get(key)):
            return False
        act, day = self.emergent_counts()
        if act >= self.a.max_emergent or day >= self.a.max_emergent_per_day:
            return False
        log(f"  EMERGENT {kind}: {title}")
        if self.a.dry_run:
            return True
        marker = HOME / "done" / key
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        text = prompt + DONE_LINE.format(d=marker.parent, marker=marker)
        audit = self.audit_open(title, f"Started automatically by the dispatcher.\nTrigger: {kind}\nPrompt: {HOME / 'prompts' / (key + '.md')}")
        try:
            info = self.spawn(ident, text, key, existing=existing)
        except Exception as e:
            tries = self.state.get(key, {}).get("tries", 0) + 1
            gave_up = tries >= self.a.max_tries
            log(f"  FAILED to start {key} (attempt {tries}/{self.a.max_tries}): {e}")
            self.state[key] = {"kind": kind, "status": "failed" if gave_up else "retrying", "tries": tries, "started": time.time(),
                               "retry_at": time.time() + min(900, 60 * 2 ** tries), "audit": audit}
            self.audit_close(self.state[key])
            self.save()
            return False
        self.state[key] = dict({"kind": kind, "status": "running", "started": time.time(), "audit": audit, "title": title, "marker": str(marker)},
                               **(extra or {}), **info)
        self.save()
        self.mail(key, f"started: {title}", f"trigger {kind}; prompt {HOME / 'prompts' / (key + '.md')}")
        return True

    def health_tick(self):
        if self.a.no_health:
            return
        h = self.meta["health"]
        hd = HOME / "health"
        fetched = self.run(["git", "fetch", "-q", "origin", "main"], check=False)
        s = self.run(["git", "rev-parse", "origin/main"], check=False)
        if fetched.returncode != 0 or s.returncode != 0:
            return  # not a git checkout with an origin: nothing to check
        sha = s.stdout.strip()
        if h.get("status") == "running":
            rcf = hd / f"{h['sha'][:12]}.rc"
            if rcf.exists():
                ok = rcf.read_text().strip() == "0"
                h["status"] = "green" if ok else "red"
                log(f"  main health at {h['sha'][:7]}: {'GREEN' if ok else 'RED'} (log {hd / (h['sha'][:12] + '.log')})")
                h["paused"] = not ok
                self.mail("@all", f"main is {'green' if ok else 'RED'} at {h['sha'][:7]}", "" if ok else "task launches are paused until a fixer lands a fix")
                if ok:
                    h["fixers"] = 0
                else:
                    self.on_red(h)
            elif time.time() - h["started"] > self.a.health_timeout:
                log(f"  ALERT main health check at {h['sha'][:7]} timed out after {self.a.health_timeout}s; treating as unknown (not pausing)")
                h["status"] = "unknown"
                h["paused"] = False
            self.save()
            if h["status"] == "running":
                return
        elif h.get("status") == "red" and h.get("sha") == sha:
            self.on_red(h)  # keep trying to get a fixer started if the cap or an earlier failure stopped one
        if sha != h.get("sha") and not self.a.dry_run:
            wt = pathlib.Path(self.a.worktree_root).expanduser() / "_health"
            wt.parent.mkdir(parents=True, exist_ok=True)
            hd.mkdir(parents=True, exist_ok=True)
            if not wt.exists():
                self.run(["git", "worktree", "add", "-q", "--detach", str(wt), sha], check=False)
            else:
                self.run(["git", "checkout", "-q", "--detach", sha], cwd=wt, check=False)
            rcf, logf = hd / f"{sha[:12]}.rc", hd / f"{sha[:12]}.log"
            rcf.unlink(missing_ok=True)
            script = f"({self.a.health_cmd}) > {shlex.quote(str(logf))} 2>&1; echo $? > {shlex.quote(str(rcf) + '.tmp')} && mv {shlex.quote(str(rcf) + '.tmp')} {shlex.quote(str(rcf))}"
            subprocess.Popen(["bash", "-c", script], cwd=wt, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            h.update(sha=sha, status="running", started=time.time(), fixer_for=None)
            log(f"  main moved to {sha[:7]}: health check started (`{self.a.health_cmd}`)")
            self.save()

    def on_red(self, h):
        sha = h["sha"]
        if h.get("fixer_for") == sha:
            return
        if h.get("fixers", 0) >= 2:
            log(f"  ALERT main is red at {sha[:7]} after {h['fixers']} fixer attempts; task launches stay paused. Look at {HOME / 'health'}.")
            return
        text = EMERGENT["fix"].format(sha=sha, short=sha[:7], cmd=self.a.health_cmd, merge=" ".join(MERGE_RULE.split()), rules=RULES,
                                      log=HOME / "health" / f"{sha[:12]}.log")
        if self.spawn_emergent("fix", f"fix-{sha[:7]}", f"fix red main at {sha[:7]}", text):
            h["fixer_for"] = sha
            h["fixers"] = h.get("fixers", 0) + 1

    def paused(self):
        return bool(self.meta["health"].get("paused"))

    def review_tick(self, merged):
        if self.a.no_review:
            return
        for dv, nums in sorted(merged.items()):
            if dv in self.meta["reviewed"] or dv not in self.state or is_emg(dv):
                continue  # only tasks this dispatcher started are reviewed (earlier, owner-reviewed work is not)
            text = EMERGENT["rev"].format(dv=dv, prs=", ".join(f"#{n}" for n in sorted(nums)), merge_lc=" ".join(MERGE_RULE.split()), rules=RULES)
            if not self.spawn_emergent("rev", f"rev-{dv}", f"review of {dv}", text, extra={"dv": dv}):
                break
            if not self.a.dry_run:
                self.meta["reviewed"].append(dv)
                self.save()

    def resume_task(self, dv, why):
        rec = self.state.get(dv)
        issue = next((i for i in self.issues.values() if dv_of(i["title"]) == dv), None)
        if not rec or not issue or not rec.get("worktree") or self.is_done(issue):
            return False
        log(f"  RESUME {dv}: {why}")
        if self.a.dry_run:
            return True
        text = RESUME_PROMPT.format(dv=dv, ident=issue["identifier"], title=issue["title"], why=why, merge=" ".join(MERGE_RULE.split()), rules=RULES,
                                    desc=issue.get("description") or "(none)")
        try:
            info = self.spawn(f"{dv.lower()}-resume", text, f"{dv}-resume{rec.get('resumed', 0) + 1}", existing=rec["worktree"])
        except Exception as e:
            log(f"  FAILED to resume {dv}: {e}")
            return False
        rec.update(status="running", started=time.time(), resumed=rec.get("resumed", 0) + 1, **info)
        self.save()
        self.mail(dv, f"resumed by a new agent: {why}")
        return True

    def resume_tick(self, active):
        if self.a.no_resume:
            return active
        for dv, rec in sorted(self.state.items()):
            if is_emg(dv) or active >= self.a.max_active:
                continue
            if rec["status"] in ("failed", "stale") and rec.get("worktree") and rec.get("resumed", 0) < self.a.max_resumes:
                why = "exited without a merged PR" if rec["status"] == "failed" else "stopped making progress"
                if self.resume_task(dv, why):
                    active += 1
        return active

    def owner_issue_tick(self):
        if self.a.no_resolve:
            return
        for iss in self.gh_issues("needs-owner"):
            n = str(iss["number"])
            if n in self.meta["resolved"]:
                continue
            dv = dv_of(iss["title"])
            text = EMERGENT["res"].format(n=n, title=iss["title"], body=iss.get("body") or "", merge_lc=" ".join(MERGE_RULE.split()), rules=RULES)
            if self.spawn_emergent("res", f"res-{n}", f"resolve needs-owner issue {n}", text, extra={"dv": dv, "issue_number": n}):
                if not self.a.dry_run:
                    self.meta["resolved"][n] = {"dv": dv}
                    self.save()

    def plan_tick(self):
        if self.a.no_plan:
            return
        for iss in self.gh_issues("too-big"):
            n = str(iss["number"])
            dv = dv_of(iss["title"])
            if n in self.meta["planned"] or not dv:
                continue
            plan = HOME / "plans" / f"{n}.json"
            plan.parent.mkdir(parents=True, exist_ok=True)
            text = EMERGENT["plan"].format(n=n, dv=dv, title=iss["title"], body=iss.get("body") or "", plan=plan, rules=RULES)
            if self.spawn_emergent("plan", f"plan-{n}", f"split {dv} (too-big issue {n})", text, extra={"dv": dv, "issue_number": n, "plan": str(plan)}):
                if not self.a.dry_run:
                    self.meta["planned"][n] = {"dv": dv}
                    self.save()

    def apply_plan(self, rec):
        """The planner only writes JSON; the dispatcher (which holds the Linear key) applies it."""
        path = pathlib.Path(rec["plan"])
        try:
            plan = json.loads(path.read_text())
            subs = plan["subtasks"]
            parent_dv = plan["parent"]
            assert 1 <= len(subs) <= 8 and all(s.get("key") and s.get("title") for s in subs), "need 1 to 8 subtasks with key and title"
            assert len({s["key"] for s in subs}) == len(subs), "duplicate keys"
        except Exception as e:
            log(f"  ALERT plan for {rec.get('dv')} unusable ({e}); the parent stays as it is. Plan file: {path}")
            return
        by_dv = {dv_of(i["title"]): i for i in self.issues.values() if dv_of(i["title"])}
        parent = by_dv.get(parent_dv)
        if not parent:
            log(f"  ALERT plan parent {parent_dv} not found in Linear")
            return
        nums = [int(d[3:]) for d in by_dv]
        nxt = max([200] + [n + 1 for n in nums if n >= 200])
        keymap, created = {}, []
        parent_blockers = [r["issue"]["id"] for r in parent["inverseRelations"]["nodes"] if r["type"] == "blocks"]
        dependents = [i["id"] for i in self.issues.values() if any(r["type"] == "blocks" and r["issue"]["id"] == parent["id"] for r in i["inverseRelations"]["nodes"])]
        lid = self.label_id("emergent")
        parent_labels = [self.label_id(l["name"]) for l in parent["labels"]["nodes"] if l["name"].lower() != "human"]
        for s in subs:
            dv = f"DV-{nxt}"
            nxt += 1
            inp = {"teamId": self.team["id"], "title": f"{dv} {s['title']}", "description": f"{s.get('description', '')}\n\nSplit from {parent_dv} by the planner agent.",
                   "labelIds": list(dict.fromkeys([lid] + parent_labels))}
            b = self.state_id("backlog")
            if b:
                inp["stateId"] = b["id"]
            keymap[s["key"]] = gql(self.key, M_CREATE, {"i": {k: v for k, v in inp.items()}})["issueCreate"]["issue"]["id"]
            created.append((s, dv))
            log(f"  PLAN created {dv} {s['title'][:60]}")
        has_dependents = set()
        for s, _ in created:
            deps = s.get("deps") or []
            for d in deps:
                src = keymap.get(d) or (by_dv.get(d) or {}).get("id")
                if src:
                    gql(self.key, M_REL, {"i": {"issueId": src, "relatedIssueId": keymap[s["key"]], "type": "blocks"}})
                    if d in keymap:
                        has_dependents.add(d)
            if not deps:
                for b in parent_blockers:
                    gql(self.key, M_REL, {"i": {"issueId": b, "relatedIssueId": keymap[s["key"]], "type": "blocks"}})
        for s, _ in created:
            if s["key"] not in has_dependents:  # leaf subtasks block whatever the parent used to block
                for dep in dependents:
                    gql(self.key, M_REL, {"i": {"issueId": keymap[s["key"]], "relatedIssueId": dep, "type": "blocks"}})
        self.move(parent, "canceled")
        if parent_dv in self.state:
            self.state[parent_dv]["status"] = "superseded"
        self.save()

    def finish_emergent(self, key, rec):
        rec["status"] = "done"
        log(f"  {key} finished")
        self.mail(key, "finished", rec.get("title", ""))
        if rec.get("kind") == "help" and rec.get("requester"):
            self.mail(rec["requester"], f"helper {key} finished", rec.get("title", ""), typ="info")
        self.audit_close(rec)
        if rec["kind"] == "res" and rec.get("dv") and rec["dv"] in self.state:
            self.resume_task(rec["dv"], f"was blocked by needs-owner issue {rec.get('issue_number')} which a resolver has now handled; re-read AGENTS.md and the contracts, then continue")
        elif rec["kind"] == "plan":
            self.apply_plan(rec)

    # ---- one tick
    def tick(self):
        self.load()
        by_dv = {dv_of(i["title"]): i for i in self.issues.values() if dv_of(i["title"])}
        prs, merged = self.prs()
        now = time.time()
        self.mail_tick(by_dv)
        if prs is not None:
            for dv, kinds in prs.items():
                i = by_dv.get(dv)
                if not i or self.is_done(i):
                    continue
                if "MERGED" in kinds:
                    self.move(i, "done")
                elif "OPEN" in kinds and (i["state"]["type"] != "started" or i["state"]["name"].lower() == "in progress"):
                    self.move(i, "review")
        # slots
        for key, rec in list(self.state.items()):
            if rec["status"] != "running":
                continue
            if is_emg(key):
                if rec.get("marker") and pathlib.Path(rec["marker"]).exists():
                    self.finish_emergent(key, rec)
                elif not self.alive(rec):
                    rec["status"] = "failed"
                    self.mail(key, "failed: process ended without finishing", str(rec.get("log", "")))
                    self.audit_close(rec)
                    log(f"  WARNING {key}: process ended without finishing; see {rec.get('log')}. Run `forget {key}` to retry.")
                elif now - rec["started"] > self.a.emergent_max_minutes * 60:
                    rec["status"] = "stale"
                    log(f"  WARNING {key}: no finish marker after {self.a.emergent_max_minutes} min; slot freed. Check the audit issue.")
                continue
            i = by_dv.get(key)
            if i and self.is_done(i):
                rec["status"] = "done"
                log(f"  {key} finished (merged)")
                self.mail(key, "merged; task done")
            elif not self.alive(rec):
                rec["status"] = "failed"
                log(f"  WARNING {key}: agent process ended without a merged PR; see {rec.get('log')}.")
                self.mail(key, "failed: process ended without a merged PR", str(rec.get("log", "")))
            elif now - rec["started"] > self.a.max_hours * 3600:
                rec["status"] = "stale"
                log(f"  WARNING {key}: running for over {self.a.max_hours}h with no merged PR; slot freed. Check it in Orca.")
                self.mail(key, f"stale: over {self.a.max_hours}h without a merged PR")
        for key, rec in self.state.items():  # close the Linear audit issue of every emergent agent that is no longer running
            if is_emg(key) and rec.get("audit") and not rec.get("audit_closed") and rec["status"] in ("stale", "failed", "done"):
                self.audit_close(rec)
                rec["audit_closed"] = not self.a.dry_run
        active = sum(1 for k, r in self.state.items() if not is_emg(k) and r["status"] == "running")
        # emergent agents
        if not self.a.no_emergent:
            self.health_tick()
            self.review_tick(merged)
            self.owner_issue_tick()
            self.plan_tick()
            active = self.resume_tick(active)
        today = sum(1 for k, r in self.state.items() if not is_emg(k) and time.strftime("%Y-%m-%d", time.localtime(r["started"])) == time.strftime("%Y-%m-%d"))
        ready = sorted((i for i in self.issues.values() if self.eligible(i)),
                       key=lambda i: (i["priority"] or 9, int(dv_of(i["title"])[3:])))
        eact, _ = self.emergent_counts()
        log(f"tick: {active} running, {eact} emergent, {len(ready)} ready, {sum(1 for i in self.issues.values() if self.is_done(i))}/{len(self.issues)} done"
            + (" -- PAUSED: main is red" if self.paused() else ""))
        fails = 0
        for i in ([] if self.paused() else ready):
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
                info = self.launch_task(dv, i)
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
            self.mail(dv, f"started: {i['title'][len(dv):].strip()[:80]}", f"{i['identifier']} worktree {info.get('worktree', '')}")
            active += 1
            today += 1
        self.save()

    def status(self):
        self.load()
        counts = {}
        for i in self.issues.values():
            counts[i["state"]["name"]] = counts.get(i["state"]["name"], 0) + 1
        print("Linear:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        h = self.meta["health"]
        if h:
            print(f"main health: {h.get('status')} at {str(h.get('sha'))[:7]}" + ("  (task launches paused)" if self.paused() else ""))
        for key, r in sorted(self.state.items()):
            age = int((time.time() - r["started"]) / 60)
            print(f"  {key:22} {r.get('issue', r.get('kind', '')):8} {r['status']:10} {age:4} min  {r.get('launcher', '')}  {r.get('worktree', '')}")
        if not self.state:
            print("  nothing started by the dispatcher yet")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status", "forget", "dashboard"])
    ap.add_argument("ids", nargs="*", help="for forget: ids such as DV-013 or EMG-rev-DV-013")
    ap.add_argument("--team", default="DEL")
    ap.add_argument("--repo-path", default="~/DelphisVision")
    ap.add_argument("--launcher", choices=["orca", "headless", "print"], default="orca")
    ap.add_argument("--orca-repo", default="", help="value for `orca worktree create --repo` (default: found automatically as id:<repoId>)")
    ap.add_argument("--orca-worktree-args", default="", help="extra flags for `orca worktree create`, for example '--setup run'")
    ap.add_argument("--claude-args", default="", help="extra arguments for claude, for example a model or permission mode")
    ap.add_argument("--worktree-root", default="~/dispatch-worktrees", help="headless launcher and the health-check worktree")
    ap.add_argument("--base", default="origin/main", help="headless launcher only")
    ap.add_argument("--max-active", type=int, default=4)
    ap.add_argument("--max-per-day", type=int, default=60)
    ap.add_argument("--max-tries", type=int, default=4, help="launch attempts per issue (with growing waits) before it is marked failed")
    ap.add_argument("--max-hours", type=float, default=3.0, help="free the slot of a task with no merged PR after this long")
    ap.add_argument("--max-resumes", type=int, default=1, help="how many times a failed or stale task is resumed by a new agent")
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--exclude", default="DV-010,DV-026,DV-080,DV-081,DV-082,DV-092",
                    help="owner-only issues the dispatcher must never start (they need the production box, real keys or a person). "
                         "Issues labeled human and CHECKPOINT or owner sign-off tasks are skipped too.")
    ap.add_argument("--require-todo", action="store_true", help="only start issues you moved to Todo (default: Backlog or Todo)")
    g = ap.add_argument_group("emergent agents")
    g.add_argument("--max-emergent", type=int, default=5, help="emergent agents running at once")
    g.add_argument("--max-emergent-per-day", type=int, default=80)
    g.add_argument("--emergent-max-minutes", type=float, default=60, help="free an emergent agent's slot after this long without its finish marker")
    g.add_argument("--health-cmd", default="make lint test", help="run in a clean checkout of every new origin/main; failure pauses launches and starts a fixer")
    g.add_argument("--health-timeout", type=int, default=1800)
    for n in ("emergent", "health", "review", "resume", "resolve", "plan", "audit"):
        g.add_argument(f"--no-{n}", action="store_true", help=f"turn off {'all emergent agents' if n == 'emergent' else n}")
    ap.add_argument("--no-mail", action="store_true", help="no mailbox section in prompts, no dispatcher events, no Linear copies")
    ap.add_argument("--max-helpers", type=int, default=2, help="helpers one task agent may request (helpers cannot request more)")
    ap.add_argument("--no-spawn-requests", action="store_true", help="decline all spawn-request mail")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.cmd == "dashboard":
        agentmail.serve(8787)
        return
    if a.cmd == "forget":
        st = json.loads((HOME / "state.json").read_text()) if (HOME / "state.json").exists() else {}
        meta = json.loads((HOME / "meta.json").read_text()) if (HOME / "meta.json").exists() else {}
        for d in a.ids:
            gone = st.pop(d, None)
            if d.startswith("EMG-rev-") and d[8:] in meta.get("reviewed", []):
                meta["reviewed"].remove(d[8:])
            print(("forgot " if gone else "not found: ") + d)
        (HOME / "state.json").write_text(json.dumps(st, indent=1))
        (HOME / "meta.json").write_text(json.dumps(meta, indent=1))
        return
    d = Dispatcher(a)
    if a.cmd == "status":
        d.status()
        return
    log(f"dispatcher start: team {a.team}, launcher {a.launcher}, max {a.max_active} active{' (DRY RUN)' if a.dry_run else ''}"
        + ("" if a.no_emergent else f", emergent agents on (max {a.max_emergent})"))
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
