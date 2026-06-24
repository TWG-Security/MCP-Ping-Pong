# mcp-ping-pong

A small, dependency-free **MCP (Model Context Protocol) server** for the TWG MCP
Control Plane. It tracks toy ping-pong matches and exists primarily as a
**reference / test server**: it demonstrates every part of the TWG contract
(required MCP methods, tool annotations, `/healthz`, structured stdout logging)
with zero third-party dependencies, so it builds and runs anywhere.

## At a glance

| Aspect | Value |
| --- | --- |
| Protocol | JSON-RPC 2.0 / MCP |
| Transport | Streamable-HTTP (single endpoint at `/`) |
| Protocol version | `2024-11-05` (echoed back from `initialize`) |
| Methods | `initialize`, `notifications/initialized`, `tools/list`, `tools/call` |
| Port | `PORT` env, default `8000`, bound `0.0.0.0` |
| Health | `GET /healthz` → `200 {"status":"ok"}` |
| Session | issues `Mcp-Session-Id` on `initialize`; echoes it if the client sends one |
| Dependencies | none (Python 3.12 stdlib) |

> Why HTTP and not stdio? The TWG logging contract requires structured logs on
> **stdout**. A stdio MCP server uses stdout for the JSON-RPC channel, so logs
> there would corrupt the protocol. Serving over HTTP keeps the protocol on the
> socket and stdout free for logs, and lets us own `GET /healthz` directly.

## Tools

The server exposes its **full** toolset; the gateway filters per group. Reads and
mutations are kept as separate, well-annotated tools so that filtering is
meaningful (read verbs are auto-allowed for read-only groups; destructive tools
are hidden from non-admin groups by default).

| Tool | Annotation | Description |
| --- | --- | --- |
| `ping` | readOnly | Liveness check — returns `pong` + server time. |
| `get_match` | readOnly | Get a match's score and status by id. |
| `list_matches` | readOnly | List all known matches. |
| `start_match` | **destructive** | Start a new match between two players. |
| `record_rally` | **destructive** | Award a won rally to player `a` or `b`. |
| `reset_match` | **destructive** | Reset a match's score to 0-0. |

`tools/call` returns MCP content blocks: `{ "content": [{ "type": "text", "text": "..." }] }`.
Domain errors come back as content with `isError: true`; protocol errors use
JSON-RPC error objects.

## Environment variables

All read from env at runtime — nothing is baked into the image.

| Var | Secret? | Default | Purpose |
| --- | --- | --- | --- |
| `PORT` | no | `8000` | HTTP listen port. |
| `PING_PONG_WIN_SCORE` | no | `11` | Points needed to win a match. |
| `PING_PONG_WIN_BY` | no | `2` | Required winning margin. |

This server needs **no secrets**. When a server does (e.g. `GITHUB_TOKEN`,
`OPENAI_API_KEY`), declare them in the portal (MCP Servers → the server →
Environment), mark sensitive ones `secret`, and read them from env — never
hard-code, commit, or log secret values.

## Run locally

```bash
python3 server.py            # listens on :8000

# health
curl -s http://127.0.0.1:8000/healthz

# initialize
curl -s -X POST http://127.0.0.1:8000/ -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{}}}'

# list tools
curl -s -X POST http://127.0.0.1:8000/ -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

# play a rally
curl -s -X POST http://127.0.0.1:8000/ -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"start_match","arguments":{"player_a":"Alice","player_b":"Bob"}}}'
```

## Build & run with Docker

```bash
docker build -t mcp-ping-pong .
docker run --rm -p 8000:8000 mcp-ping-pong
```

The image already serves Streamable-HTTP on `PORT`, so the control plane uses it
directly (no stdio bridging needed).

## Register on the control plane

MCP Servers → **Add** → **image**, and give the built image reference. The
control plane probes `GET /healthz`, then MCP-handshakes the server to discover
tools. (Images may need to be cosign-signed depending on tenant policy.)

## Logging

One JSON object per line on stdout, per tool call:

```json
{"ts":"2026-06-24T00:00:00.000Z","level":"info","tool":"list_matches","status":"ok","duration_ms":0.06,"request_id":"4"}
```

Fields: `ts` (ISO-8601), `level`, `tool`, `status` (`ok`|`error`), `duration_ms`,
plus optional `request_id` and `error` (message only). No secrets or full
payloads are ever logged. The control plane aggregates these into per-tool
analytics under Status & Logs.

## Notes

- Match state is **in-memory and ephemeral** — fine for a test server; it resets
  when the process restarts.
- Runs as a non-root user in the container.
