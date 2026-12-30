---
name: terminal-mcp-hub
description: Local-first terminal execution Skill and desktop GUI/CLI hub for Gemini Desktop (via Local File Queue), Gemini CLI, Antigravity, and other MCP clients. Supports Agent-style permission modes (review/auto/turbo), interactive permission-change requests, and UAC-gated Administrator terminal execution.
---

# Terminal MCP Hub

Use this skill whenever the built-in sandbox cannot access host paths (e.g. `%LOCALAPPDATA%`, `.dotnet`, `.cargo`, git credentials) or when you need controlled host terminal execution, permission-mode switching, or an Administrator PowerShell command.

## Primary Path: Offline Local File Queue (Recommended, Zero Network)

Locate the queue directory at `<workspace>/.terminal_hub` (or the directory configured in Terminal MCP Hub GUI).

1. Write a unique JSON request file to `<queue_dir>/requests/<unique_id>.json`:
   ```json
   {
     "id": "req-001",
     "tool": "run_command",
     "arguments": {
       "command": "<PowerShell command>",
       "cwd": "<workspace>",
       "timeout_seconds": 120,
       "run_as_admin": false
     }
   }
   ```
2. Wait briefly and read `<queue_dir>/responses/<unique_id>.json` (`ok`, `result` / `error`).
3. Always use a unique `id` per request. Processed requests move automatically to `archive/`.

## Tools

- `run_command(command, cwd?, timeout_seconds?, run_as_admin?)`
  - Set `run_as_admin: true` only when Administrator privileges are genuinely required. It **always** prompts the user in the GUI and triggers Windows UAC.
- `list_directory(path?, max_entries?)`
- `read_file(path, start_line?, end_line?)`
- `write_file(path, content, append?)`
- `get_environment()`
- `get_policy_status()`
- `request_permission_change(target_mode, reason)` — Ask the user to switch between `review`, `auto`, and `turbo`. Never assume approval; inspect `approved` in the response.
- `list_external_mcps()` — List discovered external MCP servers from Antigravity/Gemini CLI/Claude/Cursor/custom paths (`env` secrets redacted).
- `list_external_mcp_tools(server)` — Query `tools/list` on an enabled external MCP server.
- `call_external_mcp_tool(server, tool, arguments)` — Call a tool on an enabled external MCP server (governed by permission mode & GUI approval).
- `list_external_skills()` — List discovered `SKILL.md` skills from `~/.gemini/config/skills/`, `~/.gemini/skills/`, `~/.claude/skills/`, `~/.agents/skills/`, and custom folders.
- `read_external_skill(name)` — Read the full `SKILL.md` content and helper file list.

## Permission Modes

- `review` — Read-only safe commands run immediately; mutating/chained/unknown commands prompt the user.
- `auto` — Risk-based automatic execution; sensitive commands prompt the user.
- `turbo` — Unrestricted execution (catastrophic guardrails remain optionally toggleable).

## Silent Headless CLI

```bash
python cli.py stdio --mode review --cwd /path/to/workspace
python cli.py watch --queue-dir /path/to/workspace/.terminal_hub --quiet
python cli.py bridge
python cli.py status
python cli.py set-mode auto
python cli.py policy-test "git push origin main"
```
