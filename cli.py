#!/usr/bin/env python3
"""
Silent headless CLI (no GUI / no PySide6 required) for Terminal MCP Hub.

Subcommands:
  stdio        Run direct stdio MCP server (zero Qt, zero network, full tool parity)
  serve        Run headless Streamable HTTP + OAuth 2.1 MCP server (optionally with file queue)
  bridge       Forward stdio MCP to a running Terminal MCP Hub HTTP/GUI server
  watch        Run headless Local File Queue watcher (auto-discovers all Gemini Desktop folders)
  exec         Execute a host PowerShell command/script directly (no extra folder or GUI required)
  stage-image  Stage local image(s) / build contact sheet for Google Drive-Hop multimodal vision
  install-mcp  Register terminal-mcp-hub in Antigravity / Gemini CLI / Claude / Cursor MCP config
  doctor       Diagnose environment, Gemini Desktop folders, Drive-Hop vision, and MCP readiness
  status       Print current configuration summary (secrets redacted)
  set-mode     Switch permission mode: review | auto | turbo
  policy-test  Evaluate a command against current policy rules
  mcps         Discover/enable/disable/list-tools/call external MCP servers
  skills       Discover/read external Agent skills
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure module imports succeed regardless of caller's current working directory
_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from config import APP_VERSION, CONFIG_PATH, PERMISSION_LEVELS, AppConfig
from policy import evaluate_command
from tools_core import MCP_TOOLS, dispatch_headless_tool

SERVER_NAME = "terminal-mcp-hub"
SERVER_VERSION = APP_VERSION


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


def _headless_tool_call(name: str, args: Dict[str, Any], cfg: AppConfig) -> Dict[str, Any]:
    return dispatch_headless_tool(name, args, cfg)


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
        if not isinstance(req, dict):
            _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            continue
        req_id = req.get("id")
        if req_id is None:
            # Notifications (e.g. notifications/initialized) expect no response
            continue
        method = req.get("method", "")
        raw_params = req.get("params")
        if raw_params is None:
            params: Dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: expected JSON object."}})
            continue
        try:
            if method == "initialize":
                _emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                            "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                        },
                    }
                )
            elif method == "ping":
                _emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                _emit({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            elif method == "tools/call":
                raw_args = params.get("arguments")
                if raw_args is not None and not isinstance(raw_args, dict):
                    _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object."}})
                    continue
                res = _headless_tool_call(str(params.get("name", "")), raw_args or {}, cfg)
                _emit({"jsonrpc": "2.0", "id": req_id, "result": res})
            elif method == "resources/list":
                _emit({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
            elif method == "prompts/list":
                _emit({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
            else:
                _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
        except ValueError as exc:
            _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}})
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
    if not args.quiet:
        roots = [str(p) for p in watcher.active_queue_roots()]
        print(f"[file-queue] auto_discover={cfg.file_queue_auto_discover} roots={len(roots)}", flush=True)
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
        print(f"[terminal-mcp-hub] HTTP MCP: {runtime.local_base_url()}/mcp (mode={cfg.permission_level})", flush=True)
        if watcher:
            print(f"[terminal-mcp-hub] File Queue: {watcher.queue_root()} (auto_discover={cfg.file_queue_auto_discover})", flush=True)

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


def _cmd_exec(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    tool_args: Dict[str, Any] = {
        "encoding": args.encoding,
    }
    if args.command:
        tool_args["command"] = args.command
    if args.script_file:
        sf = Path(args.script_file).expanduser()
        if not sf.is_file():
            err_msg = f"Script file not found: {sf}"
            if args.json_output:
                print(json.dumps({"error": err_msg}, ensure_ascii=False))
            else:
                print(err_msg, file=sys.stderr)
            return 1
        tool_args["script"] = sf.read_text(encoding="utf-8-sig")
    elif args.script:
        tool_args["script"] = args.script
    if args.argv:
        argv_tokens = list(args.argv)
        if argv_tokens and argv_tokens[0] == "--":
            argv_tokens = argv_tokens[1:]
        tool_args["args"] = argv_tokens
    if args.cwd:
        tool_args["cwd"] = args.cwd
    else:
        cur_cwd = str(Path.cwd())
        tool_args["cwd"] = cur_cwd
        if cur_cwd not in cfg.allowed_roots:
            cfg.allowed_roots.append(cur_cwd)
    if args.timeout:
        tool_args["timeout_seconds"] = args.timeout
    if args.env_profile:
        tool_args["env_profile"] = args.env_profile

    res = _headless_tool_call("run_command", tool_args, cfg)
    text = res["content"][0]["text"]
    if args.json_output:
        print(text)
    else:
        data = json.loads(text)
        if data.get("stdout"):
            print(data["stdout"])
        if data.get("stderr"):
            print(data["stderr"], file=sys.stderr)
        if data.get("error") or data.get("reason"):
            print(data.get("error") or data.get("reason"), file=sys.stderr)
    return 1 if res.get("isError") else 0


def _cmd_stage_image(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    tool_args: Dict[str, Any] = {
        "source_paths": list(args.images),
        "max_width": args.max_width,
        "columns": args.columns,
        "cleanup_previous": args.cleanup_previous,
    }
    if args.dest:
        tool_args["dest_dir"] = args.dest
    if args.output_name:
        tool_args["output_name"] = args.output_name
    if args.contact_sheet:
        tool_args["contact_sheet"] = True
    elif args.no_contact_sheet:
        tool_args["contact_sheet"] = False
    res = _headless_tool_call("stage_image_for_drive_hop", tool_args, cfg)
    print(res["content"][0]["text"])
    return 1 if res.get("isError") else 0


def _resolve_mcp_config_target(target: str) -> Path:
    home = Path.home()
    t = target.strip().lower()
    if t == "antigravity":
        return home / ".gemini" / "config" / "mcp_config.json"
    if t == "gemini-cli":
        return home / ".gemini" / "settings.json"
    if t == "cursor":
        return home / ".cursor" / "mcp.json"
    if t == "claude":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            return Path(appdata) / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    return Path(target).expanduser().resolve()


def _cmd_install_mcp(args: argparse.Namespace) -> int:
    target_path = _resolve_mcp_config_target(args.target)
    py_exe = args.python or sys.executable
    cli_py = str(_APP_DIR / "cli.py")
    server_name = args.name or SERVER_NAME

    entry: Dict[str, Any] = {
        "command": py_exe,
        "args": [cli_py, "stdio"],
        "env": {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        },
    }
    if args.mode:
        entry["args"].extend(["--mode", args.mode])

    data: Dict[str, Any] = {}
    if target_path.is_file():
        data = json.loads(target_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Target MCP config is not a JSON object: {target_path}")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"mcpServers in {target_path} is not a JSON object")
    servers[server_name] = entry

    if not args.dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = target_path.with_suffix(target_path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target_path)

    print(
        json.dumps(
            {
                "ok": True,
                "dry_run": bool(args.dry_run),
                "config_path": str(target_path),
                "server_name": server_name,
                "entry": entry,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    from file_queue import FileQueueWatcher, discover_gemini_mounted_folders

    cfg = _load_cfg(args)
    watcher = FileQueueWatcher(cfg=cfg, handle_tool_call=lambda n, a, c: _headless_tool_call(n, a, cfg))
    mounted = discover_gemini_mounted_folders()
    pillow_ok = True
    try:
        import PIL  # noqa: F401
    except ImportError:
        pillow_ok = False

    report = {
        "version": SERVER_VERSION,
        "python": sys.executable,
        "app_dir": str(_APP_DIR),
        "permission_mode": cfg.permission_level,
        "effective_default_cwd": str(cfg.effective_default_cwd()),
        "default_cwd_exists": Path(cfg.default_cwd).is_dir() if cfg.default_cwd else False,
        "file_queue_enabled": cfg.file_queue_enabled,
        "file_queue_auto_discover": cfg.file_queue_auto_discover,
        "auto_gitignore_queue": cfg.auto_gitignore_queue,
        "primary_queue_dir": str(cfg.effective_queue_dir()),
        "active_queue_roots": [str(p) for p in watcher.active_queue_roots()],
        "gemini_desktop_mounted_folders": [str(p) for p in mounted],
        "pillow_available": pillow_ok,
        "gdrive_cli_installed": bool(shutil.which("gdrive")),
        "tool_count": len(MCP_TOOLS),
        "tools": [t["name"] for t in MCP_TOOLS],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from file_queue import discover_gemini_mounted_folders

    cfg = _load_cfg(args)
    print(
        json.dumps(
            {
                "version": SERVER_VERSION,
                "config_path": str(Path(args.config) if args.config else CONFIG_PATH),
                "permission_mode": cfg.permission_level,
                "host": cfg.host,
                "port": cfg.port,
                "auth_mode": cfg.auth_mode,
                "default_cwd": cfg.default_cwd,
                "effective_default_cwd": str(cfg.effective_default_cwd()),
                "allowed_roots": cfg.allowed_roots,
                "file_queue_enabled": cfg.file_queue_enabled,
                "file_queue_auto_discover": cfg.file_queue_auto_discover,
                "file_queue_dir": str(cfg.effective_queue_dir()),
                "gemini_mounted_folders": [str(p) for p in discover_gemini_mounted_folders()],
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
    dec = evaluate_command(args.command, args.cwd, cfg)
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

    p_exec = sub.add_parser("exec", parents=[common], help="Run a host PowerShell command/script directly without any queue folder")
    p_exec.add_argument("command", nargs="?", default="", help="Command string to execute")
    p_exec.add_argument("--script", default="", help="Inline multi-line PowerShell script")
    p_exec.add_argument("--script-file", default="", help="Path to a .ps1 script file to execute")
    p_exec.add_argument("--argv", nargs=argparse.REMAINDER, default=None, help="Direct argv tokens (consumes remaining arguments, including flags like -c)")
    p_exec.add_argument("--encoding", choices=("plain", "base64"), default="plain")
    p_exec.add_argument("--env-profile", default=None)
    p_exec.add_argument("--timeout", type=int, default=None)
    p_exec.add_argument("--json", dest="json_output", action="store_true", help="Print full JSON result")
    p_exec.set_defaults(func=_cmd_exec)

    p_stage = sub.add_parser("stage-image", parents=[common], help="Stage local image(s) for Google Drive-Hop multimodal vision")
    p_stage.add_argument("images", nargs="+", help="Local image file path(s)")
    p_stage.add_argument("--dest", default=None, help="Destination staging folder")
    p_stage.add_argument("--output-name", default=None, help="Output filename")
    sheet_grp = p_stage.add_mutually_exclusive_group()
    sheet_grp.add_argument("--contact-sheet", action="store_true", help="Force contact sheet stitching")
    sheet_grp.add_argument("--no-contact-sheet", action="store_true", help="Disable contact sheet stitching")
    p_stage.add_argument("--max-width", type=int, default=1920)
    p_stage.add_argument("--columns", type=int, default=2)
    p_stage.add_argument("--cleanup-previous", action="store_true")
    p_stage.set_defaults(func=_cmd_stage_image)

    p_inst = sub.add_parser("install-mcp", parents=[common], help="Register terminal-mcp-hub in an MCP client config")
    p_inst.add_argument("--target", default="antigravity", help="Target preset (antigravity|gemini-cli|claude|cursor) or JSON path")
    p_inst.add_argument("--name", default=SERVER_NAME, help="Server key in mcpServers")
    p_inst.add_argument("--python", default="", help="Python executable path (defaults to current Python)")
    p_inst.add_argument("--dry-run", action="store_true", help="Print planned config without writing")
    p_inst.set_defaults(func=_cmd_install_mcp)

    p_doc = sub.add_parser("doctor", parents=[common], help="Run environment & Gemini Desktop readiness diagnostics")
    p_doc.set_defaults(func=_cmd_doctor)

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
