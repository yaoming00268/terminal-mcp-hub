---
name: terminal-mcp-hub
description: Controlled local terminal MCP Hub combining a PySide6 desktop GUI, a silent headless CLI (no GUI), Agent-style permission modes (review / auto / turbo) with interactive permission-change prompts, Streamable HTTP + OAuth 2.1, stdio bridge, and an offline Local File Queue for connected-folder desktop AI apps.
---

# Terminal MCP Hub

Use this skill when interacting with a user's machine through **Terminal MCP Hub** (GUI desktop app, headless CLI, Streamable HTTP MCP, stdio bridge, or Local File Queue).

## Permission Modes

Terminal MCP Hub uses three Agent-style permission modes:

- **`review` (Request Review)** — Safe read-only commands inside allowed directories execute immediately; mutating, chained, file-writing, or unknown commands ask the user for approval.
- **`auto` (Auto)** — Risk-based execution: safe read-only and trusted dev/build commands run automatically; sensitive commands (e.g. deletes, installs, git push, network fetches) ask for approval.
- **`turbo` (Turbo)** — Unrestricted execution (catastrophic command guardrails remain optionally enabled in settings).

## Tools Exposed

- `run_command(command, cwd?, timeout_seconds?)`
- `list_directory(path?, max_entries?)`
- `read_file(path, start_line?, end_line?)`
- `write_file(path, content, append?)`
- `get_environment()`
- `get_policy_status()`
- `request_permission_change(target_mode, reason)` — Ask the user (via an interactive GUI popup) to switch between `review`, `auto`, and `turbo`. Never assume approval; wait for the returned `approved` field. In headless CLI mode, silent elevation is denied and the user must run `terminal-mcp-cli set-mode <mode>`.

## Offline Local File Queue (Zero Network / Zero Tunnel)

When connected to a desktop AI app that mounts a workspace folder (e.g. `<workspace>/.terminal_hub`):

1. Write a unique JSON file to `<queue_dir>/requests/<unique_id>.json`:
   ```json
   {
     "id": "req-001",
     "tool": "run_command",
     "arguments": {
       "command": "git status",
       "cwd": "<workspace>"
     }
   }
   ```
2. Wait for and read `<queue_dir>/responses/<unique_id>.json`.
3. To request a permission mode switch from the user's desktop GUI:
   ```json
   {
     "id": "req-perm-001",
     "tool": "request_permission_change",
     "arguments": {
       "target_mode": "auto",
       "reason": "Need to run build and test commands without pausing on every step."
     }
   }
   ```
4. Always use a unique `id` for every request. Processed requests are archived automatically under `archive/`.

## Silent Headless CLI Commands

```bash
python cli.py stdio --mode review --cwd /path/to/workspace   # Zero-Qt stdio MCP server
python cli.py bridge                                         # Forward stdio to running GUI/HTTP server
python cli.py watch --queue-dir /path/to/queue --quiet       # Headless file queue watcher
python cli.py serve --port 8765 --with-queue --quiet         # Headless HTTP + OAuth 2.1 + queue
python cli.py status                                         # Redacted status summary
python cli.py set-mode auto                                  # Persist permission mode
python cli.py policy-test "git push origin main"             # Simulate policy decision
```
