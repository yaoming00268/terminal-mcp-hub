---
name: terminal-mcp-hub
description: Local-first host terminal, script, external MCP/Skill proxy, and Google Drive-Hop image staging Skill for Gemini Desktop, Gemini CLI, and Antigravity. Works directly inside any connected project folder without connecting an extra .terminal_hub folder.
---

# Terminal MCP Hub

Use this skill whenever the built-in OS sandbox lacks network/host access (e.g. `%LOCALAPPDATA%`, `.cargo`, `.dotnet`, git credentials, host processes), when you need reliable Windows PowerShell / script / Administrator (UAC) execution, when calling external MCP servers (`sandbox-mcp`, `gemini-web-mcp`, etc.), or when staging local screenshots for Google Drive-Hop multimodal vision.

## Zero-Extra-Folder Offline File Queue (Recommended for Gemini Desktop)

You do **NOT** need the user to connect a separate `.terminal_hub` folder!

- **Primary queue path**: `<current_connected_folder>\.terminal_hub` inside whatever folder is already connected to the current chat.
  - Terminal MCP Hub auto-discovers every connected folder in Gemini Desktop (`connected_folders.json`), automatically writes `.terminal_hub\.gitignore` (`*`) so Git stays clean, and automatically infers `cwd = <current_connected_folder>` when `cwd` is omitted.
- **Fallback queue path**: `%LOCALAPPDATA%\TerminalMcpHub\queue` (only if it is connected and no project folder is connected).

### Request / Response Steps

1. Write a unique UTF-8 JSON file to `<queue_dir>\requests\<unique_id>.json` via `write_to_file`:
   ```json
   {
     "id": "req-001",
     "tool": "run_command",
     "arguments": {
       "command": "git status",
       "timeout_seconds": 120
     }
   }
   ```
   - For multi-line PowerShell without quoting headaches, pass `"script": "..."` instead of `"command"`.
   - For direct argv execution, pass `"args": ["cargo", "build", "--release"]`.
   - For base64 payloads, pass `"encoding": "base64"`.
   - For MSVC/Cargo toolchains or persistent state across calls, pass `"env_profile": "msvc_x64"` and/or `"session_id": "build"`.
   - Omit `"cwd"` to run in the current connected folder automatically, or pass any host directory path (unrestricted in `turbo` mode).
2. In the next tool call, read `<queue_dir>\responses\<unique_id>.json` (`ok`, `result` / `error`) **directly** via `client:view_file`.
   - **Do NOT run cloud/sandbox `sleep` commands** to wait for fast responses — local requests usually finish in ~100–350ms, and running remote `sleep` unnecessarily triggers Gemini's "remote computer with network access" confirmation popup. If the response file is not ready yet, simply inspect `<queue_dir>\status\<unique_id>.json` or retry `client:view_file`.
3. Always use a new unique `id` per request. Processed requests move automatically to `archive/`.

## Tools (15 Tools — Full Parity Across GUI, File Queue, HTTP MCP, and Stdio MCP)

- `run_command(command?, script?, args?, encoding?, env_profile?, session_id?, cwd?, timeout_seconds?, run_as_admin?)`
  - Set `run_as_admin: true` only when Administrator privileges are genuinely required (triggers Windows UAC; denied in headless CLI).
- `cancel_request(target_id?, reset_session?, reset_external_mcp?)` — Abort a running command tree immediately or reset a persistent session.
- `stage_image_for_drive_hop(source_path?, source_paths?, dest_dir?, output_name?, contact_sheet?, max_width?, columns?, cleanup_previous?)`
  - Copies/downscales any host image (e.g. from `%TEMP%` or `sandbox-mcp`) — or stitches multiple images into one labeled contact sheet PNG — directly onto disk inside `<current_connected_folder>\.terminal_hub\vision\` so `client:upload_to_drive` can upload it for multimodal vision.
- `cleanup_staged_images(dest_dir?, older_than_minutes?)` — Remove temporary staged images under `.terminal_hub\vision\`.
- `list_directory(path?, max_entries?)`
- `read_file(path, start_line?, end_line?)`
- `write_file(path, content, append?)`
- `get_environment()`
- `get_policy_status()`
- `request_permission_change(target_mode, reason)` — Ask the user to switch between `review`, `auto`, and `turbo`.
- `list_external_mcps()` / `list_external_mcp_tools(server)` / `call_external_mcp_tool(server, tool, arguments)`
- `list_external_skills()` / `read_external_skill(name)`

## Silent Headless CLI & Standalone Stdio MCP (Folder-Independent)

`cli.py` works from **any** working directory without depending on repo CWD or any hardcoded workspace folder:

```bash
python cli.py stdio --mode turbo                    # Direct stdio MCP server (stdlib only)
python cli.py watch --quiet                         # Offline file queue watcher (auto-discovers Gemini Desktop folders)
python cli.py exec "git status"                     # Run host command directly without any queue folder
python cli.py stage-image shot1.png shot2.png       # Stage/stitch images for Drive-Hop vision
python cli.py install-mcp --target antigravity      # Register terminal-mcp-hub in MCP config
python cli.py doctor                                # Verify environment, Gemini folders, Pillow, tools
python cli.py status                                # Redacted config summary
```
