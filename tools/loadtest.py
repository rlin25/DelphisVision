#!/usr/bin/env python3
"""Load test for the visitor path (DV-026, SPIKE.md S9). Standard library only, Python 3.12.

Each simulated visitor, all starting together:

1. ``POST /v1/session``: time until the sandbox is ready (the response arrives only then).
2. ``GET /v1/events``: opens the SSE stream with the session cookie; time to its first frame.
3. ``POST /v1/messages`` ``--messages`` times, one every ``--interval`` seconds (with jitter), and
   for each one the time until the next event arrives on that visitor's stream.
   A 404 or 405 means the route does not exist yet: the step is reported as skipped, not failed.
4. Keeps the stream open for ``--hold`` seconds, then disconnects.

With ``--docker`` it samples ``docker stats --no-stream`` every ``--sample-seconds`` for RAM and CPU
(``--docker-host ssh://user@box`` reads a remote daemon). ``--pid`` samples a local process's RSS
instead, for runs without containers. The result is a Markdown report on stdout or ``--out``.

Address limit: the API allows ``sessions.new_sessions_per_ip_per_hour`` (5) new sessions per
address. Through Caddy every visitor from one machine shares an address, so a 5-visitor run
works once per hour from there. ``--forwarded-for`` gives each visitor its own
``X-Forwarded-For`` address; the API trusts it only from a private-network peer, i.e. when the
script talks to the API directly.

    python3 tools/loadtest.py --base-url https://example.org/delphisvision/api --visitors 5 \\
        --docker --docker-host ssh://deploy@box --out loadtest-report.md
"""

from __future__ import annotations

import argparse
import http.client
import json
import random
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

DEFAULT_TEXTS = (
    "Actually, let's push the launch to March",
    "We decided to drop the beta waitlist and open signups to everyone",
    "Can we move the pricing review to after the launch?",
    "Let's keep the old onboarding flow for enterprise accounts",
    "The mobile app ships in Q2 instead of Q1",
)
MISSING_ROUTE = (404, 405)
_SIZE = re.compile(r"^\s*([\d.]+)\s*([KMGT]?i?B)\s*$", re.IGNORECASE)
_UNITS = {
    "b": 1,
    "kb": 1e3,
    "mb": 1e6,
    "gb": 1e9,
    "tb": 1e12,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}


# ---------------------------------------------------------------------------- measurements


@dataclass
class Metric:
    """Latencies in seconds of the calls that succeeded, plus every outcome by label."""

    name: str
    samples: list[float] = field(default_factory=list)
    outcomes: dict[str, int] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, outcome: str, seconds: float | None = None) -> None:
        with self.lock:
            self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1
            if seconds is not None:
                self.samples.append(seconds)


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least ``pct`` percent at or below it."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * pct // 100))  # ceil without floats drifting
    return ordered[int(rank) - 1]


def parse_size(text: str) -> float | None:
    """Bytes in a Docker size such as ``512.3MiB`` or ``1.2GB``."""
    match = _SIZE.match(text)
    if not match:
        return None
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


@dataclass
class MemorySample:
    at: float
    by_name: dict[str, float]  # bytes per container or process
    cpu: dict[str, float] = field(default_factory=dict)  # percent per container


def parse_docker_stats(output: str, at: float) -> MemorySample:
    """One ``docker stats --no-stream --format '{{json .}}'`` call, one JSON object per line."""
    sample = MemorySample(at=at, by_name={})
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        name = row.get("Name") or row.get("Container") or "?"
        used = parse_size(str(row.get("MemUsage", "")).split("/")[0])
        if used is not None:
            sample.by_name[name] = used
        cpu = str(row.get("CPUPerc", "")).rstrip("%")
        try:
            sample.cpu[name] = float(cpu)
        except ValueError:
            pass
    return sample


def read_rss(pid: int) -> float | None:
    """Resident memory of one local process (not its children), from /proc."""
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return float(line.split()[1]) * 1024
    except OSError:
        return None
    return None


class MemorySampler(threading.Thread):
    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__(daemon=True)
        self.args = args
        self.samples: list[MemorySample] = []
        self.errors: list[str] = []
        self.stop = threading.Event()

    def sample_once(self) -> None:
        at = time.monotonic()
        if self.args.docker:
            command = ["docker"]
            if self.args.docker_host:
                command += ["-H", self.args.docker_host]
            command += ["stats", "--no-stream", "--format", "{{json .}}"]
            try:
                done = subprocess.run(command, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired) as exc:
                self.errors.append(f"docker stats: {exc}")
                return
            if done.returncode != 0:
                self.errors.append(f"docker stats exited {done.returncode}: {done.stderr.strip()}")
                return
            self.samples.append(parse_docker_stats(done.stdout, at))
        else:
            by_name = {}
            for pid in self.args.pid:
                rss = read_rss(pid)
                if rss is not None:
                    by_name[f"pid {pid}"] = rss
            self.samples.append(MemorySample(at=at, by_name=by_name))

    def run(self) -> None:
        while True:
            self.sample_once()
            if self.stop.wait(self.args.sample_seconds):
                break


# ---------------------------------------------------------------------------- HTTP


class Target:
    def __init__(self, base_url: str, timeout: float) -> None:
        parts = urlsplit(base_url.rstrip("/"))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise SystemExit(f"--base-url must be an http(s) URL, got {base_url!r}")
        self.https = parts.scheme == "https"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.https else 80)
        self.prefix = parts.path + "/v1"
        self.timeout = timeout

    def connection(self, timeout: float | None = None) -> http.client.HTTPConnection:
        wait = self.timeout if timeout is None else timeout
        if self.https:
            context = ssl.create_default_context()
            return http.client.HTTPSConnection(self.host, self.port, timeout=wait, context=context)
        return http.client.HTTPConnection(self.host, self.port, timeout=wait)

    def request(
        self, method: str, path: str, headers: dict[str, str], body: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes, float]:
        """One request on a fresh connection: status, headers, body and seconds taken."""
        data = None
        sent = dict(headers)
        if body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        conn = self.connection()
        started = time.monotonic()
        try:
            conn.request(method, self.prefix + path, body=data, headers=sent)
            response = conn.getresponse()
            payload = response.read()
            elapsed = time.monotonic() - started
            cookies = response.msg.get_all("Set-Cookie") or []
            found = {k.lower(): v for k, v in response.getheaders()}
            found["set-cookie"] = "\n".join(cookies)
            return response.status, found, payload, elapsed
        finally:
            conn.close()


def cookie_from(set_cookie: str, name: str) -> str | None:
    for line in set_cookie.splitlines():
        pair = line.split(";", 1)[0].strip()
        if pair.startswith(name + "="):
            return pair[len(name) + 1 :]
    return None


class EventStream(threading.Thread):
    """Reads one SSE stream and hands every ``data`` frame over with its arrival time."""

    def __init__(self, target: Target, headers: dict[str, str], read_timeout: float) -> None:
        super().__init__(daemon=True)
        self.target = target
        self.headers = {**headers, "Accept": "text/event-stream"}
        self.read_timeout = read_timeout
        self.opened = threading.Event()  # set on the first frame or on failure
        self.status: int | None = None
        self.first_frame_seconds: float | None = None
        self.error: str | None = None
        self.events: list[tuple[float, dict[str, Any]]] = []
        self.arrived = threading.Condition()
        self.closing = False
        self._conn: http.client.HTTPConnection | None = None

    def run(self) -> None:
        started = time.monotonic()
        try:
            self._conn = self.target.connection(timeout=self.read_timeout)
            self._conn.request("GET", self.target.prefix + "/events", headers=self.headers)
            response = self._conn.getresponse()
            self.status = response.status
            if response.status != 200:
                self.error = f"HTTP {response.status}"
                return
            data: list[str] = []
            while True:
                raw = response.fp.readline()
                if not raw:
                    if not self.closing:
                        self.error = "stream closed by the server"
                    return
                line = raw.decode("utf-8").rstrip("\r\n")
                if self.first_frame_seconds is None:
                    self.first_frame_seconds = time.monotonic() - started
                    self.opened.set()
                if line.startswith("data:"):
                    data.append(line[5:].lstrip(" "))
                elif line == "" and data:
                    self._deliver("\n".join(data))
                    data = []
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if not self.closing:
                self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.opened.set()
            with self.arrived:
                self.arrived.notify_all()

    def _deliver(self, text: str) -> None:
        try:
            envelope = json.loads(text)
        except ValueError:
            envelope = {"type": "<not json>"}
        with self.arrived:
            self.events.append((time.monotonic(), envelope))
            self.arrived.notify_all()

    def wait_for_event(self, after: float, timeout: float) -> tuple[float, dict[str, Any]] | None:
        """The first event that arrived at or after monotonic time ``after``."""
        deadline = time.monotonic() + timeout
        with self.arrived:
            while True:
                for at, envelope in self.events:
                    if at >= after:
                        return at, envelope
                left = deadline - time.monotonic()
                if left <= 0 or not self.is_alive():
                    return None
                self.arrived.wait(left)

    def close(self) -> None:
        self.closing = True
        conn = self._conn
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()


# ---------------------------------------------------------------------------- visitors


@dataclass
class Results:
    session: Metric = field(default_factory=lambda: Metric("session ready (POST /session)"))
    stream: Metric = field(default_factory=lambda: Metric("stream open (GET /events, 1st frame)"))
    message: Metric = field(default_factory=lambda: Metric("message accepted (POST /messages)"))
    event: Metric = field(default_factory=lambda: Metric("event latency (POST to next event)"))
    errors: list[str] = field(default_factory=list)
    event_types: dict[str, int] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def error(self, visitor: int, text: str) -> None:
        with self.lock:
            self.errors.append(f"visitor {visitor}: {text}")

    def saw(self, event_type: str) -> None:
        with self.lock:
            self.event_types[event_type] = self.event_types.get(event_type, 0) + 1

    def metrics(self) -> list[Metric]:
        return [self.session, self.stream, self.message, self.event]


def visitor(
    index: int, args: argparse.Namespace, target: Target, start: threading.Barrier, out: Results
) -> None:
    headers: dict[str, str] = {}
    if args.forwarded_for:
        headers["X-Forwarded-For"] = f"10.254.{index // 250}.{index % 250 + 1}"
    rng = random.Random(args.seed * 1000 + index)
    try:
        start.wait(timeout=60)
    except threading.BrokenBarrierError:
        pass

    try:
        status, got, body, took = target.request("POST", "/session", headers)
    except (OSError, http.client.HTTPException) as exc:
        out.session.record("error")
        out.error(index, f"POST /session: {type(exc).__name__}: {exc}")
        return
    if status != 200:
        out.session.record(f"HTTP {status}")
        out.error(index, f"POST /session: HTTP {status} {body[:200].decode(errors='replace')}")
        return
    out.session.record("ok", took)
    cookie = cookie_from(got.get("set-cookie", ""), args.cookie_name)
    if cookie is None:
        out.error(index, f"POST /session: no {args.cookie_name} cookie in the response")
        return
    headers["Cookie"] = f"{args.cookie_name}={cookie}"
    try:
        prompts = [str(p) for p in json.loads(body).get("suggested_prompts", [])]
    except (ValueError, AttributeError):
        prompts = []
    texts = prompts or list(DEFAULT_TEXTS)

    stream = EventStream(target, headers, read_timeout=args.read_timeout)
    stream.start()
    stream.opened.wait(args.timeout)
    if stream.first_frame_seconds is None:
        out.stream.record(f"HTTP {stream.status}" if stream.status else "error")
        out.error(index, f"GET /events: {stream.error or 'no frame within the timeout'}")
        stream.close()
        return
    out.stream.record("ok", stream.first_frame_seconds)

    try:
        for n in range(args.messages):
            pause = args.interval * rng.uniform(1 - args.jitter, 1 + args.jitter)
            time.sleep(pause if n or args.think_first else rng.uniform(0, args.jitter * 2))
            message = {
                "source": "sim",
                "author_id": f"loadtest-{index}",
                "text": rng.choice(texts)[:500],
                "transaction_id": str(uuid.uuid4()),
                "origin": "external",
            }
            sent_at = time.monotonic()
            try:
                status, _, body, took = target.request("POST", "/messages", headers, message)
            except (OSError, http.client.HTTPException) as exc:
                out.message.record("error")
                out.error(index, f"POST /messages: {type(exc).__name__}: {exc}")
                continue
            if status in MISSING_ROUTE:
                # The route is not built yet (DV-022): skip the rest of this visitor's messages.
                out.message.record(f"skipped (HTTP {status})")
                out.event.record("skipped")
                break
            if status not in (200, 202):
                out.message.record(f"HTTP {status}")
                detail = body[:200].decode(errors="replace")
                out.error(index, f"POST /messages: HTTP {status} {detail}")
                continue
            out.message.record("ok", took)
            seen = stream.wait_for_event(sent_at, args.event_timeout)
            if seen is None:
                out.event.record("timeout" if stream.is_alive() else "stream lost")
                out.error(index, f"no event within {args.event_timeout:g} s of message {n + 1}")
                continue
            arrived, envelope = seen
            out.event.record("ok", arrived - sent_at)
            out.saw(str(envelope.get("type", "?")))
        time.sleep(args.hold)
        if not stream.is_alive() and stream.error:
            out.error(index, f"GET /events: {stream.error}")
    finally:
        stream.close()


# ---------------------------------------------------------------------------- report


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 1000:.0f} ms"


def _mib(value: float) -> str:
    return f"{value / 1024**2:,.0f} MiB"


def render_report(
    args: argparse.Namespace,
    out: Results,
    sampler: MemorySampler | None,
    started_at: datetime,
    wall_seconds: float,
) -> str:
    lines = [
        f"# Load test report: {args.label}",
        "",
        f"- Target: `{args.base_url}`",
        f"- Started: {started_at.isoformat(timespec='seconds')} (UTC),"
        f" wall time {wall_seconds:.1f} s",
        f"- Visitors: {args.visitors} at once; {args.messages} message(s) each, every"
        f" {args.interval:g} s (jitter {args.jitter:.0%}); stream held {args.hold:g} s after",
        f"- Address per visitor via X-Forwarded-For: {'yes' if args.forwarded_for else 'no'}",
        "",
        "## Latency",
        "",
        "| Step | OK | p50 | p95 | max | Outcomes |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for metric in out.metrics():
        samples = metric.samples
        outcomes = ", ".join(f"{k}: {v}" for k, v in sorted(metric.outcomes.items())) or "none"
        lines.append(
            f"| {metric.name} | {len(samples)} | {_ms(percentile(samples, 50))}"
            f" | {_ms(percentile(samples, 95))} | {_ms(max(samples) if samples else None)}"
            f" | {outcomes} |"
        )
    if out.event_types:
        seen = ", ".join(f"`{k}` x{v}" for k, v in sorted(out.event_types.items()))
        lines += ["", f"First event seen after each message: {seen}."]
    skipped = sum(v for k, v in out.message.outcomes.items() if k.startswith("skipped"))
    if skipped:
        lines += [
            "",
            "POST /messages answered 404/405 (route not deployed yet), so the message and event"
            " steps were skipped, not failed.",
        ]

    lines += ["", "## Memory", ""]
    if sampler is None:
        lines.append("Not sampled (pass `--docker` or `--pid`).")
    elif not sampler.samples:
        lines.append("No samples. " + "; ".join(sampler.errors[:3]))
    else:
        source = "`docker stats --no-stream`" if args.docker else "/proc VmRSS"
        totals = [sum(s.by_name.values()) for s in sampler.samples]
        lines += [
            f"{len(sampler.samples)} samples from {source}, every {args.sample_seconds:g} s.",
            "",
            "| Container / process | First | Peak | Peak CPU |",
            "| --- | ---: | ---: | ---: |",
        ]
        names = sorted({n for s in sampler.samples for n in s.by_name})
        for name in names:
            values = [s.by_name[name] for s in sampler.samples if name in s.by_name]
            cpus = [s.cpu[name] for s in sampler.samples if name in s.cpu]
            cpu = f"{max(cpus):.0f}%" if cpus else "n/a"
            lines.append(f"| {name} | {_mib(values[0])} | {_mib(max(values))} | {cpu} |")
        lines.append(f"| **total** | {_mib(totals[0])} | {_mib(max(totals))} | |")
        if sampler.errors:
            lines += ["", f"{len(sampler.errors)} sampling error(s): {sampler.errors[0]}"]

    total_errors = len(out.errors)
    lines += ["", "## Errors", ""]
    lines += [f"- {e}" for e in out.errors[:50]] if out.errors else ["None."]
    if total_errors > 50:
        lines.append(f"- ... and {total_errors - 50} more")
    lines += [
        "",
        "## Against SPIKE.md S9",
        "",
        "S9 passes with p95 recall under 1.5 s and no errors. Recall runs inside message handling,"
        " so the event latency above is an upper bound on it.",
        f"Errors in this run: {total_errors}.",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------- main


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--base-url", required=True, help="API root, e.g. http://host/delphisvision/api")
    p.add_argument("--visitors", type=int, default=5)
    p.add_argument("--messages", type=int, default=3, help="messages per visitor")
    p.add_argument("--interval", type=float, default=20.0, help="seconds between messages")
    p.add_argument("--jitter", type=float, default=0.25, help="fraction of --interval")
    p.add_argument("--think-first", action="store_true", help="wait a full interval before msg 1")
    p.add_argument("--hold", type=float, default=5.0, help="seconds to keep the stream open after")
    p.add_argument("--timeout", type=float, default=30.0, help="per-request timeout")
    p.add_argument("--event-timeout", type=float, default=30.0)
    p.add_argument("--read-timeout", type=float, default=60.0, help="SSE idle read timeout")
    p.add_argument("--cookie-name", default="dv_session")
    p.add_argument("--forwarded-for", action="store_true", help="one address per visitor")
    p.add_argument("--docker", action="store_true", help="sample docker stats for RAM")
    p.add_argument("--docker-host", help="docker -H value, e.g. ssh://user@host")
    p.add_argument("--pid", type=int, action="append", default=[], help="sample this RSS")
    p.add_argument("--sample-seconds", type=float, default=2.0)
    p.add_argument("--label", default="5 simultaneous visitors")
    p.add_argument("--seed", type=int, default=26, help="random seed for texts and jitter")
    p.add_argument("--out", help="write the Markdown report here instead of stdout")
    args = p.parse_args(argv)
    if args.visitors < 1 or args.messages < 0:
        p.error("--visitors must be at least 1 and --messages at least 0")
    return args


def run(args: argparse.Namespace) -> tuple[str, Results]:
    target = Target(args.base_url, args.timeout)
    out = Results()
    sampler = MemorySampler(args) if (args.docker or args.pid) else None
    if sampler is not None:
        sampler.start()
    started_at = datetime.now(UTC)
    began = time.monotonic()
    barrier = threading.Barrier(args.visitors)
    threads = [
        threading.Thread(target=visitor, args=(i, args, target, barrier, out), daemon=True)
        for i in range(args.visitors)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.monotonic() - began
    if sampler is not None:
        sampler.stop.set()
        sampler.join(timeout=35)
        sampler.sample_once()  # one after the load, to show what stays resident
    return render_report(args, out, sampler, started_at, wall), out


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report, out = run(args)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"report written to {args.out}", file=sys.stderr)
    else:
        print(report)
    return 1 if out.errors else 0


if __name__ == "__main__":
    sys.exit(main())
