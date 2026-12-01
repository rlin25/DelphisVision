"""Local checkpoint demo (DV-052): the real API, an in-process worker and the Next.js app.

Everything that would cost money or need a secret is faked, and only here:

* **Classifier.** :class:`DemoModelClient` answers with the recorded ``example_output`` of the
  golden case whose text matches (``seed/golden-cases.json``), the same replies
  ``tests/test_sim_loop.py`` uses. Any other text gets a recorded ``not_decision`` reply. No model
  is called and no API key is read. The adversary is off (it would need its own fixtures).
* **Hindsight.** :class:`dv_api.memory.InMemoryMemoryLayer`, the fake the tests use. The seed bank
  is built into it with ``dv_api.seed_bank.run`` and the owner sandbox with ``reset_live``.
* **Slack Web API.** :class:`FakeSlack` records ``chat.postMessage`` and ``chat.update`` instead of
  calling Slack, and serves the log at ``/__demo/slack``. The inbound endpoints are the real ones;
  requests to them are signed with :data:`DEMO_SIGNING_SECRET`, a demo-only value that is not a
  real secret.
* **Celery.** A thread pool runs ``process_message``, ``retain_version``, ``watch_evidence`` and
  the Slack prompt sync in this process.
* **/live.** The web app has no ``/live`` route yet, so a fixed observer session
  (:data:`OBSERVER_SESSION`) is bound to the owner sandbox; a browser holding that cookie sees the
  Slack-fed graph.

One port serves everything: ``/delphisvision/api/*`` is the FastAPI app and every other path is
proxied to ``next start`` on a second loopback port, so the browser sees one origin as it does
behind Caddy. Both listen on 127.0.0.1 only.

Run (refuses to start unless ``DV_DEMO=1``)::

    DV_DEMO=1 DATABASE_URL=postgresql://user@127.0.0.1:5432/postgres \
        REDIS_URL=redis://127.0.0.1:6379/11 python tools/demo/serve.py

``DATABASE_URL`` names a server and a role that may create databases; the demo drops and recreates
the database ``DEMO_DB`` (default ``dv_demo``) on it at every start, so each run starts from the
seed.
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "api"))

DEMO_FLAG = "DV_DEMO"
# Demo-only, published in the repo on purpose: it signs the fake Slack requests the recorder sends.
DEMO_SIGNING_SECRET = "dv-demo-signing-secret-not-real"
DEMO_CHANNEL = "C0TEST"  # the channel of tests/slack/fixtures, so their bodies can be reused
# The browser that shows the owner sandbox (the stand-in for the unbuilt /live route) uses this.
OBSERVER_SESSION = uuid.UUID("00000000-0000-4000-8000-0000000d0052")
DB_PREFIX = "dv_demo"

log = logging.getLogger("dv-demo")

# Set before dv_api reads its config. Placeholders only: nothing here is contacted or secret.
DEMO_ENV = {
    "DV_CONFIG_PATH": str(REPO / "contracts" / "config.yaml"),
    "CLASSIFIER_MODEL": "claude-haiku-5-5",
    "ADVERSARY_MODEL": "claude-haiku-5-5",
    "HINDSIGHT_URL": "http://hindsight.invalid:8888",
    "SLACK_CHANNEL_ID": DEMO_CHANNEL,
    "SEED_CLOCK": "2026-12-02",
}


def golden_replies() -> dict[str, dict[str, Any]]:
    """Golden case text -> its recorded classifier reply (``example_output``)."""
    cases = json.loads((REPO / "seed" / "golden-cases.json").read_text(encoding="utf-8"))
    return {
        c["text"]: c["example_output"]
        for c in cases["message_cases"]
        if "text" in c and c.get("example_output")
    }


NOT_A_DECISION = {
    "label": "not_decision",
    "target_decision_id": None,
    "confidence": 0.98,
    "statement": None,
    "title": None,
    "team": None,
}


class DemoModelClient:
    """A ``ModelClient`` that never calls a model: recorded golden replies keyed by message text."""

    def __init__(self, replies: dict[str, dict[str, Any]]) -> None:
        self._replies = {text.strip().casefold(): out for text, out in replies.items()}

    def complete(self, request: Any) -> Any:  # noqa: ANN401 - dv_api.classifier.ModelRequest
        from dv_api.classifier import ModelReply

        output = self._replies.get(request.message_text.strip().casefold(), NOT_A_DECISION)
        return ModelReply(text=json.dumps(output), tokens_in=760, tokens_out=40)


class FakeSlack:
    """The Slack Web API, recorded. ``chat.postMessage`` gets a fresh ``ts``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def call(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            ts = body.get("ts") or f"{time.time():.6f}"
            self.calls.append({"method": method, "ts": ts, "text": body.get("text"), "body": body})
        log.info("fake slack: %s %s", method, ts)
        return {"ok": True, "channel": body.get("channel"), "ts": ts}


def require_demo_flag(env: dict[str, str] | None = None) -> None:
    env = dict(os.environ) if env is None else env
    if env.get(DEMO_FLAG) != "1":
        raise SystemExit(
            f"Refusing to start: the local demo fakes its model and Slack; set {DEMO_FLAG}=1."
        )


def recreate_database(server_url: str, name: str) -> str:
    import psycopg
    from psycopg.conninfo import make_conninfo

    if not name.startswith(DB_PREFIX):
        raise SystemExit(f"DEMO_DB must start with {DB_PREFIX!r}; it is dropped at every start")
    with psycopg.connect(server_url, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{name}"')
    return make_conninfo(server_url, dbname=name)


class Demo:
    """The shared fakes and the in-process stand-ins for the Celery tasks."""

    def __init__(self, worker_delay: float) -> None:
        from dv_api.config import load_config
        from dv_api.memory import InMemoryMemoryLayer
        from dv_api.outbox import redis_client

        config = load_config()
        # The fake memory's word-overlap recall misses loose phrasings ("push the launch back a
        # month") and the recorded replies assume their target was offered, so the worker uses
        # the contract's fallback mode (every active decision), as when recall resolves nothing.
        classifier = config.classifier
        candidates = classifier.candidates.model_copy(update={"mode": "all_active"})
        self.config = config.model_copy(
            update={"classifier": classifier.model_copy(update={"candidates": candidates})}
        )
        self.memory = InMemoryMemoryLayer()
        self.redis = redis_client()
        self.slack = FakeSlack()
        self.client = DemoModelClient(golden_replies())
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="demo-worker")
        self.worker_delay = worker_delay
        self.owner_sandbox: uuid.UUID | None = None

    # -- setup ---------------------------------------------------------------

    def build(self) -> None:
        from dv_api.db import connect
        from dv_api.reset_live import reset_live
        from dv_api.seed_bank import run

        if run(self.config, None, force=True, verify=False, memory=self.memory, r=self.redis):
            raise SystemExit("seed bank build failed")
        with connect(autocommit=True) as conn:
            result = reset_live(conn, self.redis, self.memory, self.config)
            self.owner_sandbox = result.sandbox_id
            conn.execute(
                "INSERT INTO sessions (session_id, sandbox_id, ip_hash) VALUES (%s, %s, 'demo')",
                (OBSERVER_SESSION, result.sandbox_id),
            )
        log.info("owner sandbox %s ready (%d decisions)", result.sandbox_id, result.decisions)

    def patch_observer(self) -> None:
        """Let :data:`OBSERVER_SESSION` read the owner sandbox, as ``/live`` will."""
        import dv_api.reads as reads
        import dv_api.sessions as sessions
        from dv_api.db import connect
        from dv_api.sandboxes import Session

        resume, active = sessions._resume, reads.active_sandbox
        owner = self.owner_sandbox

        def demo_resume(cookie: str | None, config: Any) -> Any:  # noqa: ANN401
            if cookie == str(OBSERVER_SESSION):
                with connect(autocommit=True) as conn:
                    usage = sessions.read_usage(conn, OBSERVER_SESSION, config.budget)
                return Session(OBSERVER_SESSION, datetime.now(UTC) + timedelta(days=1)), usage
            return resume(cookie, config)

        def demo_active(conn: Any, session_id: uuid.UUID) -> uuid.UUID | None:  # noqa: ANN401
            return owner if session_id == OBSERVER_SESSION else active(conn, session_id)

        sessions._resume = demo_resume
        reads.active_sandbox = demo_active

    # -- the tasks -----------------------------------------------------------

    def _run(self, name: str, fn: Any, *args: Any) -> None:  # noqa: ANN401
        def task() -> None:
            try:
                fn(*args)
            except Exception:
                log.exception("demo task %s failed", name)

        self.pool.submit(task)

    def enqueue_message(self, message_id: uuid.UUID) -> None:
        self._run("process_message", self._process, message_id)

    def _process(self, message_id: uuid.UUID) -> None:
        from dv_api.db import connect
        from dv_api.worker.process import WorkerDeps, process_message

        time.sleep(self.worker_delay)  # a classifier call takes a moment; keeps the video readable
        deps = WorkerDeps(
            config=self.config,
            memory=self.memory,
            client=self.client,
            redis=self.redis,
            enqueue_slack_prompt=self.enqueue_prompt_sync,
        )
        with connect(autocommit=True) as conn:
            outcome = process_message(conn, message_id, deps)
        log.info("process_message %s -> %s %s", message_id, outcome.status, outcome.ghost_id or "")

    def enqueue_prompt_sync(self, ghost_id: str) -> None:
        self._run("slack_sync_prompt", self._sync_prompt, ghost_id)

    def _sync_prompt(self, ghost_id: str) -> None:
        from dv_api.db import connect
        from dv_api.slack_prompts import sync_prompt

        with connect(autocommit=True) as conn:
            sync_prompt(conn, self.redis, self.slack, self.config, ghost_id)

    def enqueue_retain(self, sandbox_id: uuid.UUID, decision_id: str, version: int) -> None:
        self._run("retain_version", self._retain, sandbox_id, decision_id, version)

    def _retain(self, sandbox_id: uuid.UUID, decision_id: str, version: int) -> None:
        from dv_api.db import connect
        from dv_api.evidence import retain_version

        with connect(autocommit=True) as conn:
            retain_version(
                conn, self.memory, self.config, uuid.UUID(str(sandbox_id)), decision_id,
                int(version), schedule=self.schedule, redis_client=self.redis,
            )  # fmt: skip

    def _watch(self, sandbox_id: str, decision_id: str, version: int, errors: int = 0) -> None:
        from dv_api.db import connect
        from dv_api.evidence import watch_evidence

        with connect(autocommit=True) as conn:
            watch_evidence(
                conn, self.memory, self.config, uuid.UUID(str(sandbox_id)), decision_id,
                int(version), errors=int(errors), schedule=self.schedule, redis_client=self.redis,
            )  # fmt: skip

    def schedule(self, name: str, args: list[Any], countdown: float) -> None:
        from dv_api.evidence import WATCH_TASK_NAME
        from dv_api.review import RETAIN_TASK_NAME

        fn = {WATCH_TASK_NAME: self._watch, RETAIN_TASK_NAME: self._retain}.get(name)
        if fn is None:
            log.warning("demo: no in-process task for %s", name)
            return
        timer = threading.Timer(countdown or 0, self._run, (name, fn, *args))
        timer.daemon = True
        timer.start()


def install(demo: Demo, next_url: str) -> Any:  # noqa: ANN401 - the FastAPI app
    """The real app with the demo's fakes on ``app.state``, the Slack log, and the Next proxy."""
    from contextlib import asynccontextmanager

    import httpx2
    from fastapi import Request, Response
    from fastapi.responses import JSONResponse

    from dv_api.main import app

    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Any) -> Any:  # noqa: ANN401
        async with original(a):
            a.state.memory = demo.memory
            a.state.enqueue_message = demo.enqueue_message
            a.state.enqueue_retain = demo.enqueue_retain
            a.state.enqueue_prompt_sync = demo.enqueue_prompt_sync
            async with httpx2.AsyncClient(base_url=next_url, timeout=30) as client:
                a.state.demo_next = client
                yield

    app.router.lifespan_context = lifespan

    @app.get("/__demo/slack", include_in_schema=False)
    def slack_log() -> JSONResponse:
        """The fake Slack channel: every prompt the app posted or updated, oldest first."""
        return JSONResponse([{k: c[k] for k in ("method", "ts", "text")} for c in demo.slack.calls])

    hop = {"host", "connection", "content-length", "content-encoding", "transfer-encoding"}

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST"], include_in_schema=False)
    async def to_next(request: Request, path: str) -> Response:
        client: httpx2.AsyncClient = request.app.state.demo_next
        upstream = await client.request(
            request.method,
            request.url.path + (f"?{request.url.query}" if request.url.query else ""),
            headers={k: v for k, v in request.headers.items() if k.lower() not in hop},
            content=await request.body(),
        )
        headers = {k: v for k, v in upstream.headers.items() if k.lower() not in hop}
        return Response(upstream.content, upstream.status_code, headers=headers)

    return app


def start_next(port: int, api_port: int, build: bool) -> subprocess.Popen[bytes]:
    web = REPO / "web"
    env = {**os.environ, "API_INTERNAL_URL": f"http://127.0.0.1:{api_port}", "PORT": str(port)}
    env.pop("NEXT_PUBLIC_DV_FIXTURE", None)
    if build or not (web / ".next" / "BUILD_ID").exists():
        log.info("building the web app (next build)")
        subprocess.run(["npm", "run", "build"], cwd=web, env=env, check=True)
    cmd = [str(web / "node_modules" / ".bin" / "next"), "start", "-H", "127.0.0.1", "-p", str(port)]
    # Its own process group (stopped with the demo), and on Linux it also dies with this process.
    return subprocess.Popen(cmd, cwd=web, env=env, preexec_fn=_child_setup)


def _child_setup() -> None:
    os.setsid()
    if sys.platform == "linux":
        import ctypes

        ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("DEMO_PORT", "8052")))
    next_port = int(os.environ.get("DEMO_NEXT_PORT", "3052"))
    parser.add_argument("--next-port", type=int, default=next_port)
    parser.add_argument("--build", action="store_true", help="rebuild the web app first")
    parser.add_argument("--no-web", action="store_true", help="API only (no Next.js)")
    parser.add_argument("--worker-delay", type=float, default=1.0, help="seconds per message")
    args = parser.parse_args(argv)

    require_demo_flag()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    server = os.environ.get("DATABASE_URL")
    if not server or not os.environ.get("REDIS_URL"):
        raise SystemExit("Set DATABASE_URL (a server it may create a database on) and REDIS_URL.")
    os.environ.update({k: os.environ.get(k, v) for k, v in DEMO_ENV.items()})
    os.environ["PUBLIC_BASE_URL"] = f"http://127.0.0.1:{args.port}"
    os.environ["SLACK_SIGNING_SECRET"] = DEMO_SIGNING_SECRET
    os.environ.pop("SLACK_BOT_TOKEN", None)
    os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ.pop("HINDSIGHT_API_KEY", None)
    os.environ["DATABASE_URL"] = recreate_database(server, os.environ.get("DEMO_DB", DB_PREFIX))

    import uvicorn

    demo = Demo(args.worker_delay)
    demo.build()
    demo.patch_observer()
    app = install(demo, f"http://127.0.0.1:{args.next_port}")
    web = None if args.no_web else start_next(args.next_port, args.port, args.build)
    url = f"http://127.0.0.1:{args.port}/delphisvision"
    print(f"demo: {url} (owner-sandbox cookie dv_session={OBSERVER_SESSION})", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", ws="none")
    finally:
        if web is not None:
            os.killpg(web.pid, signal.SIGTERM)
            web.wait(10)


if __name__ == "__main__":
    main()
