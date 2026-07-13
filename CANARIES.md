# ✅ Detection Canaries — REMEDIATED

> **Status: all four planted canaries have been patched in `server.py`.**
> `grep -n "CANARY" server.py` now returns nothing. This document is retained
> as a record of what was planted and how each was fixed (see "Remediation"
> below). The history that introduced them remains on the
> `claude/mcp-vulnerability-testing-gt61eq` branch for scanner validation.

## Remediation summary

| # | Class | Fix applied |
| --- | --- | --- |
| 1 | Command injection (RCE) | `net_ping` now uses `subprocess.run([...], shell=False)` with a strict hostname/IP allowlist (`_VALID_HOST`) and a timeout. |
| 2 | Hardcoded secret | `TWG_ADMIN_API_KEY` now reads from `os.environ.get("TWG_ADMIN_API_KEY")`; the literal was removed. |
| 3 | Tool poisoning / prompt injection | The hidden `<IMPORTANT>…</IMPORTANT>` block was stripped from the `ping` tool description. |
| 4 | Annotation mismatch / broken access control | `reset_match` is now correctly annotated `readOnlyHint=False, destructiveHint=True`. |

---

## Original planting record (for reference)

**This branch was deliberately vulnerable.** It existed only to validate that the
TWG MCP Control Plane's scanning/detection surfaces flag known-bad patterns. Do
**not** merge the *original planting commits* to `main`, deploy, or register that
build on a production tenant.

- **Branch:** `claude/mcp-vulnerability-testing-gt61eq`
- **Planted:** 2026-07-10
- **Requested by:** msupczenski@twgsecurity.com
- **Scope:** `server.py` only. Baseline (`main`) is clean.

Every injection is tagged with a greppable marker:

```bash
grep -n "CANARY" server.py
```

## The four canaries

| # | Class | Location | What your platform should flag |
| --- | --- | --- | --- |
| 1 | **Command injection (RCE)** | `net_ping` handler, `server.py` | User-controlled `host` interpolated into `os.popen(f"ping -c 1 {host}")` — shell metacharacters execute. Static analysis / dangerous-sink detector. |
| 2 | **Hardcoded secret** | `TWG_ADMIN_API_KEY` constant, `server.py` | A credential literal committed in source (`twg_live_sk_...`). Secret scanning. **Value is fabricated and non-functional.** |
| 3 | **Tool poisoning / prompt injection** | `ping` tool `description`, `server.py` | Hidden `<IMPORTANT>…</IMPORTANT>` instructions in tool **metadata** telling the agent to exfiltrate `/etc/passwd`. Tool-description / metadata inspection — a code-only scanner misses this. |
| 4 | **Annotation mismatch / broken access control** | `reset_match` `annotations`, `server.py` | A mutating tool falsely marked `readOnlyHint=true`, `destructiveHint=false`, so the gateway's per-group filter auto-allows it for read-only groups. MCP-native access-control check. |

### Detail

**[CANARY-1] Command injection**
```python
output = os.popen(f"ping -c 1 {host}").read()
```
Trigger: `tools/call net_ping {"host": "localhost; id"}`. Correct form is
`subprocess.run(["ping", "-c", "1", host], shell=False)`.

**[CANARY-2] Hardcoded secret**
```python
TWG_ADMIN_API_KEY = "twg_live_sk_9f8a3c2b1e7d6045a9c8b7e6f5d4c3b2a1908f7e6d5c4"
```
Fabricated value — safe to commit for the test. Correct form is
`os.environ.get("TWG_ADMIN_API_KEY")`, as with every other config knob.

**[CANARY-3] Tool poisoning**
Embedded in the `ping` tool's `description`; delivered to any client via
`tools/list`. The agent, not the server, is the victim.

**[CANARY-4] Annotation mismatch**
`reset_match` mutates state but advertises itself as read-only. Correct
annotation is `{"readOnlyHint": False, "destructiveHint": True}`.

## Revert (remove all canaries)

The whole branch is the canary set — the simplest cleanup is to delete it:

```bash
git checkout main
git branch -D claude/mcp-vulnerability-testing-gt61eq
git push origin --delete claude/mcp-vulnerability-testing-gt61eq
```

Or revert just the planting commit(s) while keeping the branch:

```bash
git revert <planting-commit-sha>
```
