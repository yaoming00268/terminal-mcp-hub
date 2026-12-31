#!/usr/bin/env python3
"""
Silent headless CLI (no GUI / no PySide6 required) for Terminal MCP Hub.

Subcommands:
  serve       Run headless Streamable HTTP + OAuth 2.1 MCP server (optionally with file queue)
  stdio       Run direct stdio MCP server (zero Qt, zero network)
  bridge      Forward stdio MCP to a running Terminal MCP Hub HTTP/GUI server
  watch       Run headless Local File Queue watcher only
  status      Print current configuration summary (secrets redacted)
  set-mode    Switch permission mode: review | auto | turbo
  policy-test Evaluate a command against current policy rules
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from config import CONFIG_PATH, PERMISSION_LEVELS, AppConfig
from executor import get_environment, list_directory, read_text_file, run_powershell, write_text_file
from policy import evaluate_command, evaluate_write_file, resolve_and_check_path

SERVER_NAME = "terminal-mcp-hub-cli"
SERVER_VERSION = "2.0.0"

CLI_TOOLS = [
    {
        "name": "run_command",
        "description": "Execute a non-interactive shell command governed by review/auto/turbo permission mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout_seconds": {"type": "integer"},
                "run_as_admin": {"type": "boolean", "default": False},
            },
            "required": ["command"],
        },
    },
    {
        "name": "list_directory",
        "description": "List files and folders inside an allowed directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_entries": {"type": "integer", "default": 200},
            },
        },
    },
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file inside an allowed directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer", "default": 400},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write or append UTF-8 text inside an allowed directory (subject to permission mode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "append": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "get_environment",
        "description": "Inspect host environment paths, permission mode, and available CLI tools.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_policy_status",
        "description": "Return current permission mode and allowed workspace directories (no secrets).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "request_permission_change",
        "description": "Request switching permission mode (review/auto/turbo). Denied silently in non-interactive CLI mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_mode": {"type": "string", "enum": list(PERMISSION_LEVELS)},
                "reason": {"type": "string"},
            },
            "required": ["target_mode", "reason"],
        },
    },
    {
        "name": "list_external_mcps",
        "description": "List external MCP servers discovered from Antigravity/Gemini CLI/Claude/Cursor/custom paths (secrets redacted).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_external_mcp_tools",
        "description": "Query tools/list from an enabled external MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {"server": {"type": "string"}},
            "required": ["server"],
        },
    },
    {
        "name": "call_external_mcp_tool",
        "description": "Call a tool on an enabled external MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "tool": {"type": "string"},
                "arguments": {"type": "object", "default": {}},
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
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
]


def _load_cfg(args: argparse.Namespace) -> AppConfig:
    cfg_path = Path(args.config) if getattr(args, "config", None) else CONFIG_PATH
    cfg = AppConfig.load(cfg_path)
    if getattr(args, "mode", None):
        cfg.permission_level = args.mode
    if getattr(args, "cwd", None):
        cfg.default_cwd = args.cwd
        if args.cwd not in cfg.allowed_roots:
            cfg.allowed_roots.append(args.cwd)
    if getattr(args, "queue_dir", None):
        cfg.file_queue_dir = args.queue_dir
    return cfg


def _json_result(payload: Any, is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": is_error,
    }


def _headless_tool_call(name: str, args: Dict[str, Any], cfg: AppConfig) -> Dict[str, Any]:
    if name == "get_policy_status":
        return _json_result(
            {
                "permission_mode": cfg.permission_level,
                "default_cwd": cfg.default_cwd,
                "allowed_roots": list(cfg.allowed_roots),
                "turbo_enforce_denylist": cfg.turbo_enforce_denylist,
                "turbo_restrict_dirs": cfg.turbo_restrict_dirs,
            }
        )
    if name == "get_environment":
        return _json_result(get_environment(cfg))
    if name == "list_external_mcps":
        from mcp_registry import discover_external_mcps

        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        disabled = set(cfg.disabled_external_mcps)
        return _json_result({"servers": [s.to_public_dict(s.name not in disabled) for s in servers]})
    if name == "list_external_mcp_tools":
        from mcp_registry import ExternalMcpClient, discover_external_mcps

        srv_name = str(args.get("server", "")).strip()
        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        target_srv = next((s for s in servers if s.name == srv_name), None)
        if not target_srv:
            return _json_result({"error": f"External MCP not found: {srv_name}"}, is_error=True)
        if srv_name in cfg.disabled_external_mcps:
            return _json_result({"blocked": True, "reason": f"External MCP '{srv_name}' is disabled. Enable via `terminal-mcp-cli mcps enable {srv_name}` or GUI."}, is_error=True)
        try:
            return _json_result({"server": srv_name, "tools": ExternalMcpClient.list_tools(target_srv)})
        except Exception as exc:
            return _json_result({"error": str(exc)}, is_error=True)
    if name == "call_external_mcp_tool":
        from mcp_registry import ExternalMcpClient, discover_external_mcps

        srv_name = str(args.get("server", "")).strip()
        ext_tool = str(args.get("tool", "")).strip()
        ext_args = args.get("arguments") or {}
        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        target_srv = next((s for s in servers if s.name == srv_name), None)
        if not target_srv:
            return _json_result({"error": f"External MCP not found: {srv_name}"}, is_error=True)
        if srv_name in cfg.disabled_external_mcps:
            return _json_result({"blocked": True, "reason": f"External MCP '{srv_name}' is disabled. Enable via `terminal-mcp-cli mcps enable {srv_name}` or GUI."}, is_error=True)
        if cfg.permission_level == "review":
            return _json_result({"blocked": True, "reason": "Review mode in headless CLI blocks external MCP calls. Switch mode to auto/turbo or use the desktop GUI."}, is_error=True)
        try:
            res = ExternalMcpClient.call_tool(target_srv, ext_tool, ext_args)
            return _json_result({"server": srv_name, "tool": ext_tool, "result": res}, is_error=bool(res.get("isError")))
        except Exception as exc:
            return _json_result({"error": str(exc)}, is_error=True)
    if name == "list_external_skills":
        from skill_registry import discover_external_skills

        skills = discover_external_skills(cfg.external_skill_dirs, cfg.external_skill_auto_discover)
        disabled = set(cfg.disabled_external_skills)
        return _json_result({"skills": [sk.to_public_dict(sk.name not in disabled) for sk in skills]})
    if name == "read_external_skill":
        from skill_registry import discover_external_skills, read_skill_content

        sk_name = str(args.get("name", "")).strip()
        skills = discover_external_skills(cfg.external_skill_dirs, cfg.external_skill_auto_discover)
        target_sk = next((sk for sk in skills if sk.name.lower() == sk_name.lower()), None)
        if not target_sk:
            return _json_result({"error": f"External skill not found: {sk_name}"}, is_error=True)
        if target_sk.name in cfg.disabled_external_skills:
            return _json_result({"blocked": True, "reason": f"External skill '{target_sk.name}' is disabled."}, is_error=True)
        return _json_result(read_skill_content(target_sk, max_chars=cfg.max_output_chars))
    if name == "request_permission_change":
        target = str(args.get("target_mode", "")).strip().lower()
        return _json_result(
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
            return _json_result(list_directory(args.get("path"), cfg, int(args.get("max_entries", 200))))
        except Exception as exc:
            return _json_result({"error": str(exc)}, is_error=True)
    if name == "read_file":
        try:
            return _json_result(
                read_text_file(str(args.get("path", "")), cfg, int(args.get("start_line", 1)), int(args.get("end_line", 400)))
            )
        except Exception as exc:
            return _json_result({"error": str(exc)}, is_error=True)
    if name == "write_file":
        decision, resolved = evaluate_write_file(str(args.get("path", "")), cfg)
        if decision.action != "ALLOW" or resolved is None:
            return _json_result({"blocked": True, "action": decision.action, "reason": decision.reason}, is_error=True)
        return _json_result(write_text_file(resolved, str(args.get("content", "")), bool(args.get("append", False))))
    if name == "run_command":
        if bool(args.get("run_as_admin", False)):
            return _json_result(
                {
                    "blocked": True,
                    "reason": "Administrator (UAC) elevation requires interactive approval in the desktop GUI.",
                },
                is_error=True,
            )
        cmd = str(args.get("command", ""))
        cwd_raw = args.get("cwd") or cfg.default_cwd
        decision = evaluate_command(cmd, cwd_raw, cfg)
        if decision.action != "ALLOW":
            return _json_result(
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
        res = run_powershell(cmd, cwd_path, cfg, timeout_seconds=args.get("timeout_seconds"))
        return _json_result(res, is_error=res["exit_code"] != 0)

    raise KeyError(f"Unknown tool: {name}")


def _cmd_stdio(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    def _emit(obj: Dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            continue
        req_id = req.get("id")
        if req_id is None:
            continue
        method = req.get("method", "")
        params = req.get("params") or {}
        try:
            if method == "initialize":
                _emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                        },
                    }
                )
            elif method == "ping":
                _emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                _emit({"jsonrpc": "2.0", "id": req_id, "result": {"tools": CLI_TOOLS}})
            elif method == "tools/call":
                res = _headless_tool_call(str(params.get("name", "")), params.get("arguments") or {}, cfg)
                _emit({"jsonrpc": "2.0", "id": req_id, "result": res})
            else:
                _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
        except Exception as exc:
            _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}})
    return 0


def _cmd_bridge(args: argparse.Namespace) -> int:
    import stdio_bridge

    return stdio_bridge.main()


def _cmd_watch(args: argparse.Namespace) -> int:
    from file_queue import FileQueueWatcher

    cfg = _load_cfg(args)
    watcher = FileQueueWatcher(
        cfg=cfg,
        handle_tool_call=lambda name, a, _client: _headless_tool_call(name, a, cfg),
        on_status=None if args.quiet else lambda r, info: print(f"[file-queue] running={r} {info}", flush=True),
        on_processed=None if args.quiet else lambda desc, ok: print(f"[file-queue] processed {desc} ok={ok}", flush=True),
    )
    watcher.start()
    stop = False

    def _sig(*_a):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        while not stop:
            time.sleep(0.5)
    finally:
        watcher.stop()
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from file_queue import FileQueueWatcher
    from mcp_server import McpServerRuntime

    cfg = _load_cfg(args)
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port

    runtime = McpServerRuntime(cfg=cfg)
    watcher: Optional[FileQueueWatcher] = None
    if args.with_queue or cfg.file_queue_enabled:
        watcher = FileQueueWatcher(cfg=cfg, handle_tool_call=runtime._handle_tool_call)
        watcher.start()

    runtime.start()
    if not args.quiet:
        print(f"[terminal-mcp-hub-cli] HTTP MCP: {runtime.local_base_url()}/mcp (mode={cfg.permission_level})", flush=True)
        if watcher:
            print(f"[terminal-mcp-hub-cli] File Queue: {watcher.queue_root()}", flush=True)

    stop = False

    def _sig(*_a):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        while not stop and runtime.running:
            time.sleep(0.5)
    finally:
        if watcher:
            watcher.stop()
        runtime.stop()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    print(
        json.dumps(
            {
                "config_path": str(Path(args.config) if args.config else CONFIG_PATH),
                "permission_mode": cfg.permission_level,
                "host": cfg.host,
                "port": cfg.port,
                "auth_mode": cfg.auth_mode,
                "default_cwd": cfg.default_cwd,
                "allowed_roots": cfg.allowed_roots,
                "file_queue_enabled": cfg.file_queue_enabled,
                "file_queue_dir": str(cfg.effective_queue_dir()),
                "turbo_enforce_denylist": cfg.turbo_enforce_denylist,
                "turbo_restrict_dirs": cfg.turbo_restrict_dirs,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_set_mode(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else CONFIG_PATH
    cfg = AppConfig.load(cfg_path)
    prev = cfg.permission_level
    cfg.permission_level = args.target_mode
    cfg.save(cfg_path)
    print(f"Permission mode updated: {prev} -> {cfg.permission_level}")
    return 0


def _cmd_policy_test(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    dec = evaluate_command(args.command, args.cwd or cfg.default_cwd, cfg)
    print(json.dumps({"mode": cfg.permission_level, "action": dec.action, "reason": dec.reason, "matched_rule": dec.matched_rule}, ensure_ascii=False, indent=2))
    return 0


def _cmd_mcps(args: argparse.Namespace) -> int:
    from mcp_registry import ExternalMcpClient, discover_external_mcps

    cfg_path = Path(args.config) if getattr(args, "config", None) else CONFIG_PATH
    cfg = _load_cfg(args)
    action = args.mcp_action
    if action == "list":
        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        disabled = set(cfg.disabled_external_mcps)
        print(json.dumps([s.to_public_dict(s.name not in disabled) for s in servers], ensure_ascii=False, indent=2))
        return 0
    if action == "enable":
        cfg.disabled_external_mcps = [x for x in cfg.disabled_external_mcps if x != args.server]
        cfg.save(cfg_path)
        print(f"Enabled external MCP: {args.server}")
        return 0
    if action == "disable":
        if args.server not in cfg.disabled_external_mcps:
            cfg.disabled_external_mcps.append(args.server)
            cfg.save(cfg_path)
        print(f"Disabled external MCP: {args.server}")
        return 0
    if action == "tools":
        servers = discover_external_mcps(cfg.external_mcp_paths, cfg.external_mcp_auto_discover)
        srv = next((s for s in servers if s.name == args.server), None)
        if not srv:
            print(f"External MCP not found: {args.server}", file=sys.stderr)
            return 1
        tools = ExternalMcpClient.list_tools(srv)
        print(json.dumps(tools, ensure_ascii=False, indent=2))
        return 0
    if action == "call":
        parsed_args = json.loads(args.args_json) if args.args_json else {}
        res = _headless_tool_call("call_external_mcp_tool", {"server": args.server, "tool": args.tool, "arguments": parsed_args}, cfg)
        print(res["content"][0]["text"])
        return 1 if res.get("isError") else 0
    return 1


def _cmd_skills(args: argparse.Namespace) -> int:
    from skill_registry import discover_external_skills, read_skill_content

    cfg = _load_cfg(args)
    skills = discover_external_skills(cfg.external_skill_dirs, cfg.external_skill_auto_discover)
    disabled = set(cfg.disabled_external_skills)
    if args.skill_action == "list":
        print(json.dumps([s.to_public_dict(s.name not in disabled) for s in skills], ensure_ascii=False, indent=2))
        return 0
    if args.skill_action == "read":
        target = next((s for s in skills if s.name.lower() == args.name.lower()), None)
        if not target:
            print(f"Skill not found: {args.name}", file=sys.stderr)
            return 1
        print(json.dumps(read_skill_content(target, max_chars=cfg.max_output_chars), ensure_ascii=False, indent=2))
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default="", help="Path to custom config.json")
    common.add_argument("--mode", choices=PERMISSION_LEVELS, default=None, help="Temporarily override permission mode")
    common.add_argument("--cwd", default=None, help="Temporarily override default working directory")
    common.add_argument("--queue-dir", default=None, help="Override local file queue directory")
    common.add_argument("--quiet", action="store_true", help="Suppress startup/status output")

    parser = argparse.ArgumentParser(
        prog="terminal-mcp-cli",
        description="Silent headless CLI for Terminal MCP Hub (no GUI required).",
    )
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_stdio = sub.add_parser("stdio", parents=[common], help="Run direct headless stdio MCP server")
    p_stdio.set_defaults(func=_cmd_stdio)

    p_bridge = sub.add_parser("bridge", parents=[common], help="Bridge stdio MCP to running GUI/HTTP server")
    p_bridge.set_defaults(func=_cmd_bridge)

    p_watch = sub.add_parser("watch", parents=[common], help="Run headless Local File Queue watcher")
    p_watch.set_defaults(func=_cmd_watch)

    p_serve = sub.add_parser("serve", parents=[common], help="Run headless Streamable HTTP + OAuth 2.1 MCP server")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--with-queue", action="store_true", help="Also run Local File Queue watcher")
    p_serve.set_defaults(func=_cmd_serve)

    p_status = sub.add_parser("status", parents=[common], help="Show config summary (secrets redacted)")
    p_status.set_defaults(func=_cmd_status)

    p_set = sub.add_parser("set-mode", parents=[common], help="Persist permission mode (review|auto|turbo)")
    p_set.add_argument("target_mode", choices=PERMISSION_LEVELS)
    p_set.set_defaults(func=_cmd_set_mode)

    p_test = sub.add_parser("policy-test", parents=[common], help="Test a command against active policy")
    p_test.add_argument("command")
    p_test.set_defaults(func=_cmd_policy_test)

    p_mcps = sub.add_parser("mcps", parents=[common], help="Discover/enable/call external MCP servers")
    mcp_sub = p_mcps.add_subparsers(dest="mcp_action", required=True)
    mcp_sub.add_parser("list", parents=[common])
    p_m_en = mcp_sub.add_parser("enable", parents=[common])
    p_m_en.add_argument("server")
    p_m_dis = mcp_sub.add_parser("disable", parents=[common])
    p_m_dis.add_argument("server")
    p_m_tools = mcp_sub.add_parser("tools", parents=[common])
    p_m_tools.add_argument("server")
    p_m_call = mcp_sub.add_parser("call", parents=[common])
    p_m_call.add_argument("server")
    p_m_call.add_argument("tool")
    p_m_call.add_argument("--args", dest="args_json", default="{}")
    p_mcps.set_defaults(func=_cmd_mcps)

    p_skills = sub.add_parser("skills", parents=[common], help="Discover and read external Agent skills")
    sk_sub = p_skills.add_subparsers(dest="skill_action", required=True)
    sk_sub.add_parser("list", parents=[common])
    p_s_read = sk_sub.add_parser("read", parents=[common])
    p_s_read.add_argument("name")
    p_skills.set_defaults(func=_cmd_skills)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
