<div align="center">

# Terminal MCP Hub

**Controlled local terminal MCP server with Desktop GUI, Silent Headless CLI, Agent Skill, OAuth 2.1, and Offline Local File Queue.**

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

</div>

---

## Features

- **Agent-style Permission Modes**
  - **`review` (Request Review)** — Runs safe read-only commands inside allowed directories; prompts for approval before writes, chaining, or unknown commands.
  - **`auto` (Auto)** — Automatically runs safe/trusted dev & build commands while flagging sensitive operations (deletes, installs, `git push`, network calls) for review.
  - **`turbo` (Turbo)** — Unrestricted command execution (optional catastrophic guardrail toggle).
- **Interactive Permission-Change Requests** — AI clients can call `request_permission_change(target_mode, reason)`. In GUI mode, an always-on-top confirmation dialog lets the user approve or deny switching modes.
- **Desktop GUI (PySide6)** — Manage permission mode, workspace folders, rule lists, policy simulator, audit logs, tunnels, and approval popups in one dark-mode window.
- **Silent Headless CLI (`cli.py`)** — No GUI / no PySide6 required. `stdio` and `watch` run on Python stdlib alone.
- **Offline Local File Queue** — Zero tunnels, zero public network. Drop JSON requests into `<workspace>/.terminal_hub/requests/` and read atomic responses from `responses/` — strictly governed by the exact same GUI permissions, approvals, and `audit.log`.
- **Streamable HTTP + OAuth 2.1 + PKCE** — Built-in RFC 9728 / RFC 8414 discovery, dynamic client registration (`/oauth/register`), 6-digit pairing PIN browser authorization, and static Bearer Token / `X-API-Key` support.
- **Multi-backend HTTPS Tunnel** — Built-in support for `localhost.run` (SSH), `Pinggy` (SSH), `Cloudflare Quick Tunnel`, and `Cloudflare Named Tunnel (Token)`.
- **Ready-to-use Agent Skill** — Includes [`skills/terminal-mcp-hub/SKILL.md`](skills/terminal-mcp-hub/SKILL.md).

## Quick Start

### 1. Desktop GUI

```bash
pip install -r requirements-gui.txt
python main.py
```

On Windows, you can also double-click `启动 Terminal MCP Hub.bat`.

### 2. Silent Headless CLI (no GUI)

```bash
# Direct zero-dependency stdio MCP server
python cli.py stdio --mode auto --cwd /path/to/workspace

# Forward local CLI/IDE stdio to a running GUI instance (shares approvals & audit log)
python cli.py bridge

# Headless Local File Queue watcher only (zero Qt, zero HTTP)
python cli.py watch --queue-dir /path/to/workspace/.terminal_hub --quiet

# Headless Streamable HTTP + OAuth 2.1 + File Queue
pip install -r requirements.txt
python cli.py serve --port 8765 --with-queue --quiet

# Utility commands
python cli.py status
python cli.py set-mode review
python cli.py policy-test "git push origin main"
```

### 3. Install as an Agent Skill

Copy `skills/terminal-mcp-hub/` into your agent's skills directory (for example `~/.gemini/config/skills/` or `~/.claude/skills/`).

## MCP Tools

| Tool | Description |
| --- | --- |
| `run_command` | Execute a PowerShell/shell command under `review` / `auto` / `turbo` policy |
| `list_directory` | List files inside an allowed directory |
| `read_file` | Read UTF-8 text files inside an allowed directory |
| `write_file` | Write or append UTF-8 text inside an allowed directory |
| `get_environment` | Inspect host paths, permission mode, and available CLI tools |
| `get_policy_status` | Return active mode and allowed directories (no secrets) |
| `request_permission_change` | Ask the user to switch between `review`, `auto`, and `turbo` |

## Security Notes

- `config.json`, `*.log`, `certs/`, and `.terminal_hub/` are gitignored by default.
- Never expose `localhost_no_auth` mode through a public tunnel.
- In headless CLI mode, silent permission-mode elevation via `request_permission_change` is always denied.
- Every tool call, decision, exit code, and duration is logged to `audit.log`.

## License

[MIT](LICENSE)
