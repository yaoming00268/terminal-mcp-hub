<div align="center">

# Terminal MCP Hub

**Local-first controlled terminal Hub for AI agents: Desktop GUI + Silent Headless CLI + Offline Local File Queue + Agent Skill.**

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

</div>

---

## Why Local-First?

Cloud MCP connectors require public HTTPS tunnels that are frequently rate-limited or flaky. **Terminal MCP Hub** focuses on **reliable local execution**:

- **Offline Local File Queue** — Drop JSON requests into `<workspace>/.terminal_hub/requests/` and read atomic responses from `responses/` (zero network, zero tunnel, ~300ms latency). Works directly with desktop AI apps that mount a local folder (such as Gemini Desktop).
- **Silent Headless CLI (`cli.py`)** — No GUI / no PySide6 required. `stdio` and `watch` run on Python stdlib alone.
- **Agent-style Permission Modes**
  - **`review` (Request Review)** — Safe read-only commands run immediately; writes, chaining, or unknown commands ask for approval.
  - **`auto` (Auto)** — Risk-based execution: trusted dev/build commands run automatically; sensitive actions ask for approval.
  - **`turbo` (Turbo)** — Unrestricted execution (optional catastrophic command guardrail toggle).
- **Interactive Permission-Change Requests** — Call `request_permission_change(target_mode, reason)` to ask the user (via an always-on-top GUI popup) to switch modes. Silent elevation is blocked in headless CLI mode.
- **UAC-gated Administrator Terminal** — `run_command` supports `run_as_admin: true` on Windows, **always** requiring explicit GUI approval before triggering UAC.
- **Ready-to-use Agent Skill** — Includes [`skills/terminal-mcp-hub/SKILL.md`](skills/terminal-mcp-hub/SKILL.md).

## Quick Start

### 1. Desktop GUI

```bash
pip install -r requirements-gui.txt
python main.py
```

On Windows, double-click `启动 Terminal MCP Hub.bat`.

### 2. Silent Headless CLI (no GUI)

```bash
python cli.py stdio --mode auto --cwd /path/to/workspace          # Direct stdio MCP (stdlib only)
python cli.py watch --queue-dir /path/to/workspace/.terminal_hub  # Offline file queue watcher
python cli.py bridge                                              # Bridge stdio to running GUI
python cli.py status                                              # Redacted status summary
python cli.py set-mode review                                     # Persist permission mode
python cli.py policy-test "git push origin main"                  # Test policy decision
```

### 3. Install as an Agent Skill

Copy `skills/terminal-mcp-hub/` into your agent's skills directory, or paste its instructions into Gemini Desktop's custom **Skill** creator.

#### Optional Skills

- [`skills/drive-hop-image-viewer/SKILL.md`](skills/drive-hop-image-viewer/SKILL.md) — **Optional** skill for Gemini Desktop users who want automated multimodal visual inspection of local screenshots/images (PNG/JPG/WebP/contact sheets) via a temporary Google Drive hop when direct local image reads return raw binary text. Only install it if you authorize Google Drive as a temporary transfer hop.

## MCP Tools

| Tool | Description |
| --- | --- |
| `run_command` | Execute PowerShell/shell command (`review` / `auto` / `turbo`; optional `run_as_admin: true`) |
| `list_directory` | List files inside an allowed directory |
| `read_file` | Read UTF-8 text files inside an allowed directory |
| `write_file` | Write or append UTF-8 text inside an allowed directory |
| `get_environment` | Inspect host paths, mode, and available CLI tools |
| `get_policy_status` | Return active permission mode and allowed roots (no secrets) |
| `request_permission_change` | Request switching between `review`, `auto`, and `turbo` |
| `list_external_mcps` | List discovered external MCP servers (`env` secrets redacted) |
| `list_external_mcp_tools` | Query `tools/list` on an enabled external MCP server |
| `call_external_mcp_tool` | Invoke a tool on an enabled external MCP server |
| `list_external_skills` | List discovered external Agent skills (`SKILL.md`) |
| `read_external_skill` | Read full `SKILL.md` content and helper file list |

## External MCP & Skill Hub (v2.1)

- **MCP Auto-Discovery**: Automatically detects installed MCP servers from Antigravity (`~/.gemini/config/mcp_config.json`), Gemini CLI (`~/.gemini/settings.json`), Claude Desktop, Cursor, and custom JSON files/folders. Secrets in `env` are always redacted.
- **MCP Proxy Tools & Safety**: Exposes `list_external_mcps`, `list_external_mcp_tools(server)`, and `call_external_mcp_tool(server, tool, arguments)`. Execution is opt-in per server and governed by `review` / `auto` / `turbo` modes with GUI approval popups.
- **Skill Auto-Discovery**: Scans `SKILL.md` files from `~/.gemini/config/skills/`, `~/.gemini/skills/`, `~/.claude/skills/`, `~/.agents/skills/`, and custom folders.
- **Skill Tools**: Exposes `list_external_skills` and `read_external_skill(name)`.

```bash
# Manage external MCP servers
python cli.py mcps list|enable|disable|tools|call

# Browse and read external skills
python cli.py skills list|read
```

<details>
<summary>Optional: Remote Streamable HTTP + OAuth 2.1 Mode</summary>

`python cli.py serve --port 8765 --with-queue` also exposes a spec-compliant Streamable HTTP (`/mcp`) endpoint with OAuth 2.1 + PKCE and optional HTTPS tunnel launchers (`localhost.run`, `Pinggy`, `Cloudflare Named Tunnel`). Local File Queue / stdio is recommended for daily reliability.

</details>

## Security Notes

- `config.json`, `*.log`, `certs/`, and `.terminal_hub/` are gitignored by default.
- `run_as_admin: true` always requires explicit user approval in the GUI and triggers Windows UAC; denied in headless CLI.
- Silent mode elevation is always denied in headless CLI mode.

## License

[MIT](LICENSE)
