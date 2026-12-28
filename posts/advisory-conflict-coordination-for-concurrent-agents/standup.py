#!/usr/bin/env python3
"""Minimal zero-dependency advisory conflict coordination daemon + CLI for coding agents.

In-memory reference subset (no disk persistence/journaling or agent hooks) of
the architecture described in:
  https://clog.mgomez.ch/posts/advisory-conflict-coordination-for-concurrent-agents/

Usage:
  # Run the local blackboard daemon on loopback
  python3 standup.py serve --host 127.0.0.1 --port 3333

  # Claim fine-grained resources (exit 0 = granted, exit 2 = conflict with senior agent)
  python3 standup.py claim --task "Refactor parser" --repos /path/to/repo --ports 25570 --ttl 300
  python3 standup.py query --repos /path/to/repo
  python3 standup.py heartbeat --ttl 300
  python3 standup.py status
  python3 standup.py release --status completed
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import http.server
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3333
DEFAULT_TTL = 300


def normalize_resource(namespace: str, raw: str) -> str:
    value = raw.strip()
    if namespace in ("repo", "file"):
        return f"{namespace}:{os.path.realpath(os.path.expanduser(value))}"
    if namespace == "port":
        if "-" in value:
            lo_s, hi_s = value.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            if lo > hi or lo < 1 or hi > 65535:
                raise ValueError(f"invalid port range: {value!r}")
            return f"port:{lo}-{hi}"
        port = int(value)
        if port < 1 or port > 65535:
            raise ValueError(f"invalid port: {value!r}")
        return f"port:{port}"
    if namespace == "gpu":
        norm = value.lower().replace(" ", "-")
        if norm in ("", "default"):
            norm = "gpu0"
        return f"gpu:{norm}"
    return f"{namespace}:{value}"


def _parse_port_range(spec: str) -> tuple[int, int]:
    if "-" in spec:
        a, b = spec.split("-", 1)
        return int(a), int(b)
    p = int(spec)
    return p, p


def _paths_overlap(path_a: str, path_b: str) -> bool:
    pa = Path(path_a)
    pb = Path(path_b)
    return pa == pb or pa in pb.parents or pb in pa.parents


def resources_collide(res_a: str, res_b: str) -> bool:
    """Return True if two normalized typed resource keys overlap."""
    ns_a, val_a = res_a.split(":", 1)
    ns_b, val_b = res_b.split(":", 1)

    if ns_a in ("repo", "file") and ns_b in ("repo", "file"):
        return _paths_overlap(val_a, val_b)
    if ns_a != ns_b:
        return False
    if ns_a == "port":
        a0, a1 = _parse_port_range(val_a)
        b0, b1 = _parse_port_range(val_b)
        return not (a1 < b0 or b1 < a0)
    if ns_a == "gpu":
        return val_a == "all" or val_b == "all" or val_a == val_b
    return val_a == val_b


@dataclass
class Lease:
    agent_id: str
    task: str
    resources: list[str]
    created_at: float
    expires_at: float
    seq: int

    def to_dict(self, now: float) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "task": self.task,
            "resources": list(self.resources),
            "created_at": round(self.created_at, 3),
            "expires_at": round(self.expires_at, 3),
            "remaining_ttl": max(0, round(self.expires_at - now)),
            "seq": self.seq,
        }


class LeaseStore:
    """Thread-safe in-memory blackboard with FIFO seniority and TTL expiry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leases: dict[str, Lease] = {}
        self._history: list[dict[str, Any]] = []
        self._seq = 0

    def _prune(self, now: float) -> None:
        expired = [aid for aid, lease in self._leases.items() if lease.expires_at <= now]
        for aid in expired:
            lease = self._leases.pop(aid)
            self._history.append(
                {
                    "agent_id": lease.agent_id,
                    "task": lease.task,
                    "status": "expired",
                    "ended_at": round(now, 3),
                }
            )
        if len(self._history) > 100:
            self._history = self._history[-100:]

    def _find_conflicts(self, agent_id: str, requested: list[str], now: float) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        active = sorted(self._leases.values(), key=lambda l: l.seq)
        for lease in active:
            if lease.agent_id == agent_id:
                continue
            overlapping = [
                (req, held)
                for req in requested
                for held in lease.resources
                if resources_collide(req, held)
            ]
            if overlapping:
                conflicts.append(
                    {
                        "senior_agent_id": lease.agent_id,
                        "task": lease.task,
                        "remaining_ttl": max(0, round(lease.expires_at - now)),
                        "overlaps": [
                            {"requested": r, "held": h} for r, h in overlapping
                        ],
                    }
                )
        return conflicts

    def checkin(
        self,
        *,
        agent_id: str,
        task: str,
        resources: list[str],
        ttl: int = DEFAULT_TTL,
        ignore_conflicts: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune(now)
            conflicts = self._find_conflicts(agent_id, resources, now)
            if conflicts and not ignore_conflicts:
                return 409, {"status": "conflict", "conflicts": conflicts}

            existing = self._leases.get(agent_id)
            if existing is not None:
                merged = list(dict.fromkeys([*existing.resources, *resources]))
                existing.task = task or existing.task
                existing.resources = merged
                existing.expires_at = now + ttl
                lease = existing
            else:
                self._seq += 1
                lease = Lease(
                    agent_id=agent_id,
                    task=task,
                    resources=list(dict.fromkeys(resources)),
                    created_at=now,
                    expires_at=now + ttl,
                    seq=self._seq,
                )
                self._leases[agent_id] = lease

            return 200, {
                "status": "granted",
                "override": bool(conflicts and ignore_conflicts),
                "lease": lease.to_dict(now),
            }

    def query(self, *, agent_id: str, resources: list[str]) -> tuple[int, dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune(now)
            conflicts = self._find_conflicts(agent_id, resources, now)
            return 200, {"available": not conflicts, "conflicts": conflicts}

    def heartbeat(self, *, agent_id: str, ttl: int = DEFAULT_TTL) -> tuple[int, dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune(now)
            lease = self._leases.get(agent_id)
            if lease is None:
                return 404, {"status": "not_found", "agent_id": agent_id}
            lease.expires_at = now + ttl
            return 200, {"status": "renewed", "lease": lease.to_dict(now)}

    def release(self, *, agent_id: str, status: str = "completed") -> tuple[int, dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune(now)
            lease = self._leases.pop(agent_id, None)
            if lease is None:
                return 200, {"status": "already_released", "agent_id": agent_id}
            self._history.append(
                {
                    "agent_id": lease.agent_id,
                    "task": lease.task,
                    "status": status,
                    "ended_at": round(now, 3),
                }
            )
            return 200, {"status": "released", "agent_id": agent_id, "final_status": status}

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune(now)
            active = sorted(self._leases.values(), key=lambda l: l.seq)
            return {
                "active": [l.to_dict(now) for l in active],
                "recent_history": list(self._history[-20:]),
            }


def make_server(host: str, port: int, store: LeaseStore | None = None) -> http.server.ThreadingHTTPServer:
    lease_store = store or LeaseStore()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/standup":
                self._send_json(200, lease_store.snapshot())
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                data = self._read_json()
                if self.path == "/api/checkin":
                    code, resp = lease_store.checkin(
                        agent_id=str(data["agent_id"]),
                        task=str(data.get("task", "")),
                        resources=list(data.get("resources", [])),
                        ttl=int(data.get("ttl", DEFAULT_TTL)),
                        ignore_conflicts=bool(data.get("ignore_conflicts", False)),
                    )
                elif self.path == "/api/query":
                    code, resp = lease_store.query(
                        agent_id=str(data.get("agent_id", "")),
                        resources=list(data.get("resources", [])),
                    )
                elif self.path == "/api/heartbeat":
                    code, resp = lease_store.heartbeat(
                        agent_id=str(data["agent_id"]),
                        ttl=int(data.get("ttl", DEFAULT_TTL)),
                    )
                elif self.path == "/api/release":
                    code, resp = lease_store.release(
                        agent_id=str(data["agent_id"]),
                        status=str(data.get("status", "completed")),
                    )
                else:
                    code, resp = 404, {"error": "not found"}
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                code, resp = 400, {"error": str(exc)}
            self._send_json(code, resp)

    return http.server.ThreadingHTTPServer((host, port), Handler)


def _detect_agent_id(explicit: str | None) -> str:
    if explicit:
        return explicit
    for env_var in ("AGENT_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID"):
        val = os.environ.get(env_var)
        if val:
            return val
    return f"shell-{os.getppid()}"


def _collect_resources(args: argparse.Namespace) -> list[str]:
    resources: list[str] = []
    mapping = [
        ("repo", getattr(args, "repos", None)),
        ("file", getattr(args, "files", None)),
        ("service", getattr(args, "services", None)),
        ("container", getattr(args, "containers", None)),
        ("port", getattr(args, "ports", None)),
        ("env", getattr(args, "envs", None)),
    ]
    for ns, raw in mapping:
        if raw:
            for item in raw.split(","):
                if item.strip():
                    resources.append(normalize_resource(ns, item))
    gpu_val = getattr(args, "gpu", None)
    if gpu_val is not None:
        for item in (gpu_val or "gpu0").split(","):
            resources.append(normalize_resource("gpu", item))
    return resources


def _http_call(url: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _add_resource_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repos", help="Comma-separated Git repository paths")
    parser.add_argument("--files", help="Comma-separated file paths")
    parser.add_argument("--services", help="Comma-separated systemd unit names")
    parser.add_argument("--containers", help="Comma-separated container names")
    parser.add_argument("--ports", help="Comma-separated ports or start-end ranges")
    parser.add_argument("--envs", help="Comma-separated logical test environment IDs")
    parser.add_argument("--gpu", nargs="?", const="gpu0", default=None, help="GPU alias or 'all'")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="standup.py", description="Advisory multi-agent lease blackboard.")
    parser.add_argument("--url", default=os.environ.get("STANDUP_URL", f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"))
    parser.add_argument("--agent-id", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the HTTP blackboard daemon.")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)

    p_claim = sub.add_parser("claim", help="Acquire or extend a lease (exit 2 on conflict).")
    p_claim.add_argument("--task", required=True)
    p_claim.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    p_claim.add_argument("--ignore-conflicts", action="store_true")
    _add_resource_flags(p_claim)

    p_query = sub.add_parser("query", help="Dry-run conflict check.")
    _add_resource_flags(p_query)

    p_hb = sub.add_parser("heartbeat", help="Renew an active lease.")
    p_hb.add_argument("--ttl", type=int, default=DEFAULT_TTL)

    p_rel = sub.add_parser("release", help="Release all leases held by this agent.")
    p_rel.add_argument("--status", default="completed")

    sub.add_parser("status", help="Show active leases and recent history.")

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        srv = make_server(args.host, args.port)
        print(f"standup listening on http://{args.host}:{args.port}", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    base = args.url.rstrip("/")
    agent_id = _detect_agent_id(args.agent_id)

    if args.cmd == "claim":
        code, resp = _http_call(
            f"{base}/api/checkin",
            {
                "agent_id": agent_id,
                "task": args.task,
                "resources": _collect_resources(args),
                "ttl": args.ttl,
                "ignore_conflicts": args.ignore_conflicts,
            },
        )
        print(json.dumps(resp, indent=2))
        return 2 if code == 409 else (0 if code == 200 else 1)

    if args.cmd == "query":
        code, resp = _http_call(
            f"{base}/api/query",
            {"agent_id": agent_id, "resources": _collect_resources(args)},
        )
        print(json.dumps(resp, indent=2))
        return 0 if (code == 200 and resp.get("available")) else 2

    if args.cmd == "heartbeat":
        code, resp = _http_call(f"{base}/api/heartbeat", {"agent_id": agent_id, "ttl": args.ttl})
        print(json.dumps(resp, indent=2))
        return 0 if code == 200 else 1

    if args.cmd == "release":
        code, resp = _http_call(f"{base}/api/release", {"agent_id": agent_id, "status": args.status})
        print(json.dumps(resp, indent=2))
        return 0 if code == 200 else 1

    if args.cmd == "status":
        code, resp = _http_call(f"{base}/api/standup")
        print(json.dumps(resp, indent=2))
        return 0 if code == 200 else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
