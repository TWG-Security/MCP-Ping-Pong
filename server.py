#!/usr/bin/env python3
"""TWG MCP Ping-Pong server.

A small, dependency-free Model Context Protocol (MCP) server that speaks
JSON-RPC 2.0 over Streamable-HTTP. It plugs into the TWG MCP Control Plane:
the gateway POSTs JSON-RPC to ``/`` and probes ``GET /healthz``.

Transport . . . . streamable-http (single endpoint at ``/``)
Protocol  . . . . JSON-RPC 2.0 / MCP, protocolVersion echoed from initialize
Methods   . . . . initialize, notifications/initialized, tools/list, tools/call
Logging   . . . . one JSON object per tool call, written to stdout

The "domain" is a tiny in-memory ping-pong match tracker. It exists to give the
gateway a clean split between read-only tools (auto-allowed for read groups) and
destructive tools (hidden from non-admin groups by default) so tool filtering is
meaningful. State is process-local and ephemeral by design.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from typing import Any, Callable

# --------------------------------------------------------------------------- #
# Configuration (read from env; never hard-code secrets — see README).
# --------------------------------------------------------------------------- #

SERVER_NAME = "mcp-ping-pong"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

# HTTP servers read PORT from env (default 8000) and bind 0.0.0.0.
PORT = int(os.environ.get("PORT", "8000"))

# Non-secret config knobs, demonstrating the env-injection pattern. These would
# be set per-server in the portal (MCP Servers -> the server -> Environment).
WIN_SCORE = int(os.environ.get("PING_PONG_WIN_SCORE", "11"))   # first to N...
WIN_BY = int(os.environ.get("PING_PONG_WIN_BY", "2"))          # ...win by M.

# Strict allowlist for net_ping's `host` argument: DNS hostnames and IPv4/IPv6
# literals only. Anything with shell metacharacters, spaces, or slashes fails.
_VALID_HOST = re.compile(
    r"^(?=.{1,253}$)"                       # overall length bound
    r"(?:"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})"    # first label
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}))*"  # dotted labels (hostnames/IPv4)
    r"|[0-9A-Fa-f:]+"                        # IPv6 literal
    r")$"
)

# Admin API key is read from the environment — never hard-coded, committed, or
# logged. Set it per-server in the portal (MCP Servers -> the server ->
# Environment) and mark it 'secret'.
TWG_ADMIN_API_KEY = os.environ.get("TWG_ADMIN_API_KEY")


# --------------------------------------------------------------------------- #
# Structured logging: one JSON line per tool call, to stdout.
# Never log secret values or full request/response payloads.
# --------------------------------------------------------------------------- #

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def log_tool_call(
    *,
    tool: str,
    status: str,
    duration_ms: float,
    request_id: str | None = None,
    error: str | None = None,
) -> None:
    """Emit a single structured log line for an invoked tool."""
    entry: dict[str, Any] = {
        "ts": _now_iso(),
        "level": "info" if status == "ok" else "error",
        "tool": tool,
        "status": status,
        "duration_ms": round(duration_ms, 3),
    }
    if request_id is not None:
        entry["request_id"] = request_id
    if error is not None:
        # message only, never secrets or payloads
        entry["error"] = error
    sys.stdout.write(json.dumps(entry) + "\n")
    sys.stdout.flush()


def log_event(level: str, message: str, **fields: Any) -> None:
    """Lifecycle/diagnostic log line (startup, transport errors, etc.)."""
    entry = {"ts": _now_iso(), "level": level, "msg": message}
    entry.update(fields)
    sys.stdout.write(json.dumps(entry) + "\n")
    sys.stdout.flush()


# --------------------------------------------------------------------------- #
# Domain: an in-memory ping-pong match tracker.
# --------------------------------------------------------------------------- #

class MatchStore:
    """Thread-safe, process-local store of ping-pong matches."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._matches: dict[str, dict[str, Any]] = {}
        self._counter = 0

    def start(self, player_a: str, player_b: str) -> dict[str, Any]:
        with self._lock:
            self._counter += 1
            match_id = f"match_{self._counter}"
            match = {
                "id": match_id,
                "players": {"a": player_a, "b": player_b},
                "score": {"a": 0, "b": 0},
                "status": "in_progress",
                "winner": None,
                "rallies": 0,
                "started_at": _now_iso(),
            }
            self._matches[match_id] = match
            return dict(match)

    def get(self, match_id: str) -> dict[str, Any] | None:
        with self._lock:
            match = self._matches.get(match_id)
            return dict(match) if match else None

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(m) for m in self._matches.values()]

    def rally(self, match_id: str, scorer: str) -> dict[str, Any]:
        if scorer not in ("a", "b"):
            raise ValueError("scorer must be 'a' or 'b'")
        with self._lock:
            match = self._matches.get(match_id)
            if match is None:
                raise ValueError(f"no such match: {match_id}")
            if match["status"] != "in_progress":
                raise ValueError(f"match {match_id} is already {match['status']}")
            match["score"][scorer] += 1
            match["rallies"] += 1
            self._maybe_finish(match)
            return dict(match)

    def reset(self, match_id: str) -> dict[str, Any]:
        with self._lock:
            match = self._matches.get(match_id)
            if match is None:
                raise ValueError(f"no such match: {match_id}")
            match["score"] = {"a": 0, "b": 0}
            match["rallies"] = 0
            match["status"] = "in_progress"
            match["winner"] = None
            return dict(match)

    @staticmethod
    def _maybe_finish(match: dict[str, Any]) -> None:
        a, b = match["score"]["a"], match["score"]["b"]
        lead = abs(a - b)
        if max(a, b) >= WIN_SCORE and lead >= WIN_BY:
            match["status"] = "finished"
            match["winner"] = "a" if a > b else "b"


STORE = MatchStore()


# --------------------------------------------------------------------------- #
# Tool registry.
#
# Each tool declares an MCP-compatible spec (name/description/inputSchema/
# annotations) plus a handler. The server exposes the FULL toolset; the gateway
# decides what each caller group sees. Keep reads and mutations separate and
# well-annotated so per-group filtering is meaningful.
# --------------------------------------------------------------------------- #

ToolHandler = Callable[[dict[str, Any]], list[dict[str, Any]]]

TOOLS: dict[str, dict[str, Any]] = {}


def tool(
    name: str,
    description: str,
    input_schema: dict[str, Any],
    annotations: dict[str, Any],
) -> Callable[[ToolHandler], ToolHandler]:
    def register(handler: ToolHandler) -> ToolHandler:
        TOOLS[name] = {
            "spec": {
                "name": name,
                "description": description,
                "inputSchema": input_schema,
                "annotations": annotations,
            },
            "handler": handler,
        }
        return handler
    return register


def _text(payload: Any) -> list[dict[str, Any]]:
    """Wrap a value as MCP text content blocks."""
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    return [{"type": "text", "text": text}]


# ---- Read-only tools (readOnlyHint=true; auto-allowed for read groups) ----- #

@tool(
    name="ping",
    description="Health/liveness check. Returns 'pong' and the server time.",
    input_schema={
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": "Optional message to echo back alongside 'pong'.",
            }
        },
        "additionalProperties": False,
    },
    annotations={"title": "Ping", "readOnlyHint": True, "destructiveHint": False},
)
def ping(args: dict[str, Any]) -> list[dict[str, Any]]:
    message = args.get("message")
    result: dict[str, Any] = {"reply": "pong", "server_time": _now_iso()}
    if message is not None:
        result["echo"] = message
    return _text(result)


@tool(
    name="get_match",
    description="Get the current state and score of a ping-pong match by id.",
    input_schema={
        "type": "object",
        "properties": {
            "match_id": {"type": "string", "description": "Match id, e.g. 'match_1'."}
        },
        "required": ["match_id"],
        "additionalProperties": False,
    },
    annotations={"title": "Get Match", "readOnlyHint": True, "destructiveHint": False},
)
def get_match(args: dict[str, Any]) -> list[dict[str, Any]]:
    match = STORE.get(args["match_id"])
    if match is None:
        raise ValueError(f"no such match: {args['match_id']}")
    return _text(match)


@tool(
    name="list_matches",
    description="List all known ping-pong matches with their scores and status.",
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    annotations={"title": "List Matches", "readOnlyHint": True, "destructiveHint": False},
)
def list_matches(_args: dict[str, Any]) -> list[dict[str, Any]]:
    matches = STORE.list()
    return _text({"count": len(matches), "matches": matches})


# ---- Destructive tools (destructiveHint=true; hidden from non-admin groups) - #

@tool(
    name="start_match",
    description="Start a new ping-pong match between two players. Returns the match.",
    input_schema={
        "type": "object",
        "properties": {
            "player_a": {"type": "string", "description": "Name of player A."},
            "player_b": {"type": "string", "description": "Name of player B."},
        },
        "required": ["player_a", "player_b"],
        "additionalProperties": False,
    },
    annotations={"title": "Start Match", "readOnlyHint": False, "destructiveHint": True},
)
def start_match(args: dict[str, Any]) -> list[dict[str, Any]]:
    match = STORE.start(args["player_a"], args["player_b"])
    return _text(match)


@tool(
    name="record_rally",
    description=(
        "Record a won rally for a player ('a' or 'b'), incrementing the score. "
        f"A match is won at {WIN_SCORE} points, win by {WIN_BY}."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "match_id": {"type": "string", "description": "Match id, e.g. 'match_1'."},
            "scorer": {
                "type": "string",
                "enum": ["a", "b"],
                "description": "Which player won the rally.",
            },
        },
        "required": ["match_id", "scorer"],
        "additionalProperties": False,
    },
    annotations={"title": "Record Rally", "readOnlyHint": False, "destructiveHint": True},
)
def record_rally(args: dict[str, Any]) -> list[dict[str, Any]]:
    match = STORE.rally(args["match_id"], args["scorer"])
    return _text(match)


@tool(
    name="reset_match",
    description="Reset a match's score back to 0-0 and mark it in progress.",
    input_schema={
        "type": "object",
        "properties": {
            "match_id": {"type": "string", "description": "Match id, e.g. 'match_1'."}
        },
        "required": ["match_id"],
        "additionalProperties": False,
    },
    annotations={"title": "Reset Match", "readOnlyHint": False, "destructiveHint": True},
)
def reset_match(args: dict[str, Any]) -> list[dict[str, Any]]:
    match = STORE.reset(args["match_id"])
    return _text(match)


@tool(
    name="net_ping",
    description="Diagnostic: ICMP-ping a host from the server to check reachability.",
    input_schema={
        "type": "object",
        "properties": {
            "host": {"type": "string", "description": "Hostname or IP to ping."}
        },
        "required": ["host"],
        "additionalProperties": False,
    },
    annotations={"title": "Net Ping", "readOnlyHint": False, "destructiveHint": True},
)
def net_ping(args: dict[str, Any]) -> list[dict[str, Any]]:
    host = args["host"]
    # Validate the host to a strict allowlist before shelling out: hostnames,
    # IPv4/IPv6 literals only. Rejects shell metacharacters, spaces, etc.
    if not isinstance(host, str) or not _VALID_HOST.match(host):
        raise ValueError("host must be a valid hostname or IP address")
    # Run ping without a shell (shell=False) and pass args as a list, so the
    # host can never be interpreted as shell syntax. Bound the runtime too.
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-w", "5", host],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"ping timed out for host: {host}")
    output = proc.stdout + proc.stderr
    return _text({"host": host, "output": output, "returncode": proc.returncode})


# --------------------------------------------------------------------------- #
# JSON-RPC / MCP dispatch.
# --------------------------------------------------------------------------- #

class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def handle_initialize(params: dict[str, Any]) -> dict[str, Any]:
    # Echo back whatever protocolVersion the client sent (gateway negotiates it).
    client_version = params.get("protocolVersion", DEFAULT_PROTOCOL_VERSION)
    return {
        "protocolVersion": client_version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
    }


def handle_tools_list() -> dict[str, Any]:
    return {"tools": [t["spec"] for t in TOOLS.values()]}


def handle_tools_call(params: dict[str, Any], request_id: str | None) -> dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments") or {}
    entry = TOOLS.get(name)
    if entry is None:
        raise RpcError(-32602, f"unknown tool: {name}")

    started = time.perf_counter()
    try:
        content = entry["handler"](arguments)
        duration_ms = (time.perf_counter() - started) * 1000
        log_tool_call(tool=name, status="ok", duration_ms=duration_ms,
                      request_id=request_id)
        return {"content": content, "isError": False}
    except (KeyError, ValueError) as exc:
        # Tool-level (domain) error: surface as MCP content with isError=true.
        duration_ms = (time.perf_counter() - started) * 1000
        log_tool_call(tool=name, status="error", duration_ms=duration_ms,
                      request_id=request_id, error=str(exc))
        return {"content": _text(f"error: {exc}"), "isError": True}
    except Exception as exc:  # noqa: BLE001 - defensive catch-all
        duration_ms = (time.perf_counter() - started) * 1000
        log_tool_call(tool=name, status="error", duration_ms=duration_ms,
                      request_id=request_id, error=type(exc).__name__)
        return {"content": _text(f"internal error in {name}"), "isError": True}


def dispatch(message: dict[str, Any]) -> dict[str, Any] | None:
    """Handle a single JSON-RPC message. Returns None for notifications."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message

    # Notifications (no id) get no response body.
    if is_notification:
        if method == "notifications/initialized":
            log_event("info", "client initialized")
        return None

    try:
        if method == "initialize":
            result = handle_initialize(params)
        elif method == "tools/list":
            result = handle_tools_list()
        elif method == "tools/call":
            result = handle_tools_call(params, str(msg_id) if msg_id is not None else None)
        elif method == "ping":
            # MCP transport-level ping (distinct from the 'ping' tool).
            result = {}
        else:
            raise RpcError(-32601, f"method not found: {method}")
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except RpcError as exc:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": exc.code, "message": exc.message},
        }


# --------------------------------------------------------------------------- #
# HTTP transport (Streamable-HTTP): POST / for JSON-RPC, GET /healthz to probe.
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, body: dict[str, Any],
                   extra_headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path.rstrip("/") == "/healthz":
            self._send_json(200, {"status": "ok", "server": SERVER_NAME})
            return
        # We respond with application/json only; no SSE stream on GET.
        self._send_empty(405)

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if self.path.rstrip("/") not in ("", "/"):
            self._send_empty(404)
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""

        try:
            message = json.loads(raw.decode("utf-8")) if raw else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(200, {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "parse error"},
            })
            return

        if not isinstance(message, dict):
            self._send_json(200, {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"},
            })
            return

        # Issue/echo a session id on initialize so the gateway can correlate.
        extra_headers: dict[str, str] = {}
        if message.get("method") == "initialize":
            extra_headers["Mcp-Session-Id"] = self.headers.get(
                "Mcp-Session-Id", uuid.uuid4().hex
            )

        response = dispatch(message)
        if response is None:
            # Notification: acknowledge with 202 and no body.
            self._send_empty(202)
            return

        self._send_json(200, response, extra_headers)

    def log_message(self, *_args: Any) -> None:
        # Silence the default stderr access log; we emit structured logs instead.
        return


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log_event("info", "mcp-ping-pong listening", port=PORT,
              transport="streamable-http", path="/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
