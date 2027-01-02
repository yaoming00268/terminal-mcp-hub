from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from config import PERMISSION_LABELS, PERMISSION_LEVELS, AppConfig
from executor import (
    build_command_body,
    cancel_active_request,
    get_environment,
    list_directory,
    read_text_file,
    register_cancel_event,
    reset_session,
    run_powershell,
    unregister_request,
    write_text_file,
)
from policy import evaluate_command, evaluate_write_file, resolve_and_check_path
from vision_hop import cleanup_staged_images, stage_images_for_drive_hop

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "run_command",
        "description": (
            "Execute a Windows PowerShell command on the host machine. Supports single-line `command`, "
            "multi-line `script` (temp .ps1 file, zero escaping pain), `args` array, `encoding: \"base64\"`, "
            "reusable `env_profile` (e.g. msvc_x64/cargo), and persistent `session_id`. "
            "Does not depend on any extra mounted folder; omitting `cwd` automatically uses the active workspace or home dir."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "PowerShell command string (optional if script/args given)."},
                "script": {"type": "string", "description": "Multi-line PowerShell script executed via temp .ps1 file (no quote escaping needed)."},
                "args": {"type": "array", "items": {"type": "string"}, "description": "Direct argv token list, e.g. ['cargo', 'build', '--release']."},
                "encoding": {"type": "string", "enum": ["plain", "base64"], "default": "plain", "description": "Set 'base64' for UTF-16LE/UTF-8 base64 encoded command/script."},
                "env_profile": {"type": "string", "description": "Optional environment profile from config (e.g. 'msvc_x64', 'cargo')."},
                "session_id": {"type": "string", "description": "Optional persistent PowerShell session ID to reuse env vars and CWD across calls."},
                "cwd": {"type": "string", "description": "Working directory (optional; auto-inferred from workspace or home, unrestricted in turbo mode)."},
                "timeout_seconds": {"type": "integer", "description": "Optional timeout (1..600)."},
                "run_as_admin": {
                    "type": "boolean",
                    "default": False,
                    "description": "Request elevated Administrator (UAC) PowerShell execution. Requires interactive GUI approval.",
                },
            },
        },
    },
    {
        "name": "cancel_request",
        "description": "Cancel a running or waiting_approval file-queue/command request by its ID and terminate its process tree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": {"type": "string", "description": "Request ID to cancel."},
                "reset_session": {"type": "string", "description": "Optional persistent PowerShell session_id to terminate/reset."},
                "reset_external_mcp": {"type": "string", "description": "Optional persistent external MCP server name to restart/reset."},
            },
        },
    },
    {
        "name": "list_directory",
        "description": "List files and folders inside a directory (unrestricted in turbo mode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path (optional; defaults to active workspace or home)."},
                "max_entries": {"type": "integer", "default": 200},
            },
        },
    },
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file (unrestricted in turbo mode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer", "default": 400},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Write or append UTF-8 text to a file. "
            "Subject to active permission level (review/auto/turbo)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "content": {"type": "string", "description": "UTF-8 content to write."},
                "append": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "get_environment",
        "description": "Inspect host environment paths, allowed roots, permission level, queue dir, and available CLI tools.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_policy_status",
        "description": "Return current agent permission mode (review/auto/turbo), allowed roots, and rule counts (no secrets).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "request_permission_change",
        "description": (
            "Ask the user to switch the host permission mode between 'review' (ask before sensitive ops), "
            "'auto' (risk-based auto execution), and 'turbo' (unrestricted). Requires explicit user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_mode": {
                    "type": "string",
                    "enum": list(PERMISSION_LEVELS),
                    "description": "Desired permission mode.",
                },
                "reason": {
                    "type": "string",
                    "description": "Clear explanation shown to the user explaining why the mode change is needed.",
                },
            },
            "required": ["target_mode", "reason"],
        },
    },
    {
        "name": "stage_image_for_drive_hop",
        "description": (
            "Stage one or more local images from anywhere on the host PC onto disk inside a Gemini Desktop "
            "connected folder (<workspace>/.terminal_hub/vision/) for Google Drive-Hop multimodal vision "
            "(client:upload_to_drive -> drive:download_file_content -> sandbox view_file). "
            "Supports optional downscaling and stitching multiple screenshots into a single labeled contact sheet PNG."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Single local image path anywhere on the host PC."},
                "source_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Multiple local image paths to stage (auto-stitched into a contact sheet when >1).",
                },
                "dest_dir": {
                    "type": "string",
                    "description": "Optional destination staging folder (auto-selects current connected folder's .terminal_hub/vision if omitted).",
                },
                "output_name": {"type": "string", "description": "Optional clean output filename (e.g. 'ui_check.png')."},
                "contact_sheet": {
                    "type": "boolean",
                    "description": "Combine images into a single labeled contact sheet PNG (defaults to true when multiple images are passed).",
                },
                "max_width": {"type": "integer", "default": 1920, "description": "Maximum image or contact sheet width in pixels (128..4096)."},
                "columns": {"type": "integer", "default": 2, "description": "Number of columns when building a contact sheet (1..6)."},
                "cleanup_previous": {"type": "boolean", "default": False, "description": "Remove older staged images in the staging dir first."},
            },
        },
    },
    {
        "name": "cleanup_staged_images",
        "description": "Clean up temporary staged images under .terminal_hub/vision/ after Drive-Hop visual inspection.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dest_dir": {"type": "string", "description": "Optional staging folder path (must be a .terminal_hub/vision folder)."},
                "older_than_minutes": {"type": "integer", "default": 0, "description": "Only delete files older than N minutes (0 = delete all staged images)."},
            },
        },
    },
    {
        "name": "list_external_mcps",
        "description": "List external MCP servers discovered from Antigravity/Gemini CLI/Claude/Cursor and custom user paths (secrets redacted).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_external_mcp_tools",
        "description": "Query tools/list from an enabled external MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {"server": {"type": "string", "description": "External MCP server name."}},
            "required": ["server"],
        },
    },
    {
        "name": "call_external_mcp_tool",
        "description": "Invoke a tool on an enabled external MCP server (subject to review/auto/turbo permission mode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "External MCP server name."},
                "tool": {"type": "string", "description": "Tool name exposed by that external server."},
                "arguments": {"type": "object", "description": "Tool arguments object.", "default": {}},
            },
            "required": ["server", "tool"],
        },
    },
    {
        "name": "list_external_skills",
        "description": "List external Agent skills (SKILL.md) discovered from Antigravity/Gemini/Claude/custom folders.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_external_skill",
        "description": "Read the full SKILL.md content and helper file list for an enabled external skill.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name."}},
            "required": ["name"],
        },
    },
]


def json_tool_result(payload: Any, is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": is_error,
    }


def _int_arg(args: Dict[str, Any], key: str, default: int) -> int:
    val = args.get(key, default)
    if val is None or val == "":
        return default
    return int(val)


def dispatch_headless_tool(name: str, args: Dict[str, Any], cfg: AppConfig) -> Dict[str, Any]:
    """Full-parity stdlib-only MCP tool dispatcher used by `cli.py stdio` and `cli.py watch`."""
    if not isinstance(args, dict):
        args = {}
    queue_ws = str(args.get("_queue_workspace") or "").strip() or None

    if name == "get_policy_status":
        dir_restricted = cfg.permission_level != "turbo"
        return json_tool_result(
            {
                "permission_mode": cfg.permission_level,
                "permission_level": cfg.permission_level,
                "permission_label": PERMISSION_LABELS.get(cfg.permission_level, cfg.permission_level),
                "directory_restrictions_active": dir_restricted,
                "queue_dir": str(cfg.effective_queue_dir()),
                "file_queue_auto_discover": cfg.file_queue_auto_discover,
                "default_cwd": str(cfg.effective_default_cwd()),
                "allowed_roots": list(cfg.allowed_roots),
                "default_env_profile": cfg.default_env_profile,
                "env_profiles": list((cfg.env_profiles or {}).keys()),
                "turbo_enforce_denylist": cfg.turbo_enforce_denylist,
                "turbo_restrict_dirs": False,
            }
        )

    if name == "get_environment":
        return json_tool_result(get_environment(cfg))

    if name == "cancel_request":
        from mcp_registry import ExternalMcpClient

        target_id = str(args.get("target_id") or args.get("id") or "").strip()
        sess_id = str(args.get("reset_session") or "").strip()
        ext_mcp = str(args.get("reset_external_mcp") or "").strip()
        return json_tool_result(
            {
                "ok": True,
                "target_id": target_id or None,
                "cancelled": cancel_active_request(target_id) if target_id else False,
                "reset_session": sess_id or None,
                "session_reset": reset_session(sess_id) if sess_id else False,
                "reset_external_mcp": ext_mcp or None,
                "external_mcp_reset": ExternalMcpClient.close_server(ext_mcp) if ext_mcp else False,
            }
        )

    if name == "stage_image_for_drive_hop":
        try:
            res = stage_images_for_drive_hop(
                cfg,
                source_path=args.get("source_path"),
                source_paths=args.get("source_paths"),
                dest_dir=args.get("dest_dir"),
                output_name=args.get("output_name"),
                contact_sheet=args.get("contact_sheet"),
                max_width=_int_arg(args, "max_width", 1920),
                columns=_int_arg(args, "columns", 2),
                cleanup_previous=bool(args.get("cleanup_previous", False)),
                queue_workspace=queue_ws,
            )
            return json_tool_result(res)
        except Exception as exc:
            return json_tool_result({"ok": False, "error": str(exc)}, is_error=True)

    if name == "cleanup_staged_images":
        try:
            res = cleanup_staged_images(
                cfg,
                dest_dir=args.get("dest_dir"),
                older_than_minutes=_int_arg(args, "older_than_minutes", 0),
                queue_workspace=queue_ws,
            )
            return json_tool_result(res)
        except Exception as exc:
            return json_tool_result({"ok": False, "error": str(exc)}, is_error=True)

    if name == "list_external_mcps":
        from mcp_registry import discover_external_mcps

        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        disabled = set(cfg.disabled_external_mcps)
        return json_tool_result({"servers": [s.to_public_dict(s.name not in disabled) for s in servers]})

    if name == "list_external_mcp_tools":
        from mcp_registry import ExternalMcpClient, discover_external_mcps

        srv_name = str(args.get("server", "")).strip()
        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        target_srv = next((s for s in servers if s.name == srv_name), None)
        if not target_srv:
            return json_tool_result({"error": f"External MCP not found: {srv_name}"}, is_error=True)
        if srv_name in cfg.disabled_external_mcps:
            return json_tool_result(
                {"blocked": True, "reason": f"External MCP '{srv_name}' is disabled. Enable via `terminal-mcp-cli mcps enable {srv_name}` or GUI."},
                is_error=True,
            )
        try:
            return json_tool_result({"server": srv_name, "tools": ExternalMcpClient.list_tools(target_srv)})
        except Exception as exc:
            return json_tool_result({"error": str(exc)}, is_error=True)

    if name == "call_external_mcp_tool":
        from mcp_registry import ExternalMcpClient, discover_external_mcps

        srv_name = str(args.get("server", "")).strip()
        ext_tool = str(args.get("tool", "")).strip()
        ext_args = args.get("arguments") or {}
        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        target_srv = next((s for s in servers if s.name == srv_name), None)
        if not target_srv:
            return json_tool_result({"error": f"External MCP not found: {srv_name}"}, is_error=True)
        if srv_name in cfg.disabled_external_mcps:
            return json_tool_result(
                {"blocked": True, "reason": f"External MCP '{srv_name}' is disabled. Enable via `terminal-mcp-cli mcps enable {srv_name}` or GUI."},
                is_error=True,
            )
        if cfg.permission_level == "review":
            return json_tool_result(
                {"blocked": True, "reason": "Review mode in headless CLI blocks external MCP calls. Switch mode to auto/turbo or use the desktop GUI."},
                is_error=True,
            )
        try:
            res = ExternalMcpClient.call_tool(target_srv, ext_tool, ext_args)
            return json_tool_result({"server": srv_name, "tool": ext_tool, "result": res}, is_error=bool(res.get("isError")))
        except Exception as exc:
            return json_tool_result({"error": str(exc)}, is_error=True)

    if name == "list_external_skills":
        from skill_registry import discover_external_skills

        skills = discover_external_skills(cfg.external_skill_dirs, cfg.external_skill_auto_discover)
        disabled = set(cfg.disabled_external_skills)
        return json_tool_result({"skills": [sk.to_public_dict(sk.name not in disabled) for sk in skills]})

    if name == "read_external_skill":
        from skill_registry import discover_external_skills, read_skill_content

        sk_name = str(args.get("name", "")).strip()
        skills = discover_external_skills(cfg.external_skill_dirs, cfg.external_skill_auto_discover)
        target_sk = next((sk for sk in skills if sk.name.lower() == sk_name.lower()), None)
        if not target_sk:
            return json_tool_result({"error": f"External skill not found: {sk_name}"}, is_error=True)
        if target_sk.name in cfg.disabled_external_skills:
            return json_tool_result({"blocked": True, "reason": f"External skill '{target_sk.name}' is disabled."}, is_error=True)
        return json_tool_result(read_skill_content(target_sk, max_chars=cfg.max_output_chars))

    if name == "request_permission_change":
        target = str(args.get("target_mode", "")).strip().lower()
        return json_tool_result(
            {
                "approved": False,
                "current_mode": cfg.permission_level,
                "requested_mode": target,
                "reason": (
                    "Headless CLI mode does not allow silent mode elevation. "
                    f"Run `terminal-mcp-cli set-mode {target}` or use the desktop GUI."
                ),
            },
            is_error=True,
        )

    if name == "list_directory":
        try:
            target_path = args.get("path") or queue_ws
            return json_tool_result(list_directory(target_path, cfg, _int_arg(args, "max_entries", 200)))
        except Exception as exc:
            return json_tool_result({"error": str(exc)}, is_error=True)

    if name == "read_file":
        try:
            return json_tool_result(
                read_text_file(
                    str(args.get("path", "")),
                    cfg,
                    _int_arg(args, "start_line", 1),
                    _int_arg(args, "end_line", 400),
                )
            )
        except Exception as exc:
            return json_tool_result({"error": str(exc)}, is_error=True)

    if name == "write_file":
        decision, resolved = evaluate_write_file(str(args.get("path", "")), cfg)
        if decision.action != "ALLOW" or resolved is None:
            return json_tool_result({"blocked": True, "action": decision.action, "reason": decision.reason}, is_error=True)
        return json_tool_result(write_text_file(resolved, str(args.get("content", "")), bool(args.get("append", False))))

    if name == "run_command":
        if bool(args.get("run_as_admin", False)):
            return json_tool_result(
                {
                    "blocked": True,
                    "reason": "Administrator (UAC) elevation requires interactive approval in the desktop GUI.",
                },
                is_error=True,
            )
        raw_command = str(args.get("command", ""))
        raw_script = str(args.get("script", ""))
        raw_args = args.get("args") if isinstance(args.get("args"), list) else None
        encoding = str(args.get("encoding", "plain"))
        env_profile = args.get("env_profile")
        session_id = args.get("session_id")
        req_id = str(args.get("_request_id") or "").strip() or None
        status_cb = args.get("_status_cb")
        cwd_raw = args.get("cwd") or queue_ws

        try:
            command, _ = build_command_body(
                command=raw_command,
                script=raw_script,
                args=raw_args,
                encoding=encoding,
            )
        except Exception as exc:
            return json_tool_result({"error": str(exc)}, is_error=True)

        decision = evaluate_command(command, cwd_raw, cfg)
        if decision.action != "ALLOW":
            return json_tool_result(
                {
                    "blocked": True,
                    "action": decision.action,
                    "reason": (
                        f"{decision.reason} (Headless CLI cannot display popup; "
                        "switch mode via `terminal-mcp-cli set-mode` or run the desktop GUI.)"
                    ),
                },
                is_error=True,
            )
        cwd_path = resolve_and_check_path(cwd_raw, cfg, must_exist=True, expect_dir=True)
        cancel_ev = register_cancel_event(req_id) if req_id else None

        def _progress(tail_lines: List[str], elapsed_ms: int, pid: Optional[int]) -> None:
            if callable(status_cb):
                status_cb("running", tail_lines, elapsed_ms, pid)

        if callable(status_cb):
            status_cb("running", [], 0, None)
        try:
            res = run_powershell(
                raw_command,
                cwd_path,
                cfg,
                timeout_seconds=args.get("timeout_seconds"),
                script=raw_script,
                args=raw_args,
                encoding=encoding,
                env_profile=str(env_profile) if env_profile is not None else None,
                session_id=str(session_id) if session_id else None,
                request_id=req_id,
                cancel_event=cancel_ev,
                on_progress=_progress if callable(status_cb) else None,
            )
        finally:
            if req_id:
                unregister_request(req_id)
        return json_tool_result(res, is_error=res["exit_code"] != 0)

    raise ValueError(f"Unknown tool: {name}")
