from __future__ import annotations

import json
import os
import subprocess
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class ExternalMcpServer:
    name: str
    source: str
    transport: str  # "stdio" | "http"
    command: str = ""
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    cwd: str = ""

    def to_public_dict(self, enabled: bool) -> Dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "transport": self.transport,
            "command": self.command if self.transport == "stdio" else "",
            "arg_count": len(self.args) if self.transport == "stdio" else 0,
            "env_keys": sorted(self.env.keys()) if self.env else [],
            "url": self.url if self.transport == "http" else "",
            "enabled": enabled,
        }


def default_mcp_config_paths() -> List[Tuple[str, Path]]:
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    return [
        ("antigravity", home / ".gemini" / "config" / "mcp_config.json"),
        ("gemini-cli", home / ".gemini" / "settings.json"),
        ("claude-desktop", appdata / "Claude" / "claude_desktop_config.json"),
        ("cursor", home / ".cursor" / "mcp.json"),
    ]


def _parse_mcp_file(source: str, path: Path) -> List[ExternalMcpServer]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    servers_obj = raw.get("mcpServers") or raw.get("servers") or {}
    if not isinstance(servers_obj, dict):
        return []

    out: List[ExternalMcpServer] = []
    for name, cfg in servers_obj.items():
        if not isinstance(cfg, dict):
            continue
        http_url = str(cfg.get("httpUrl") or cfg.get("url") or cfg.get("serverUrl") or "").strip()
        cmd = str(cfg.get("command") or "").strip()
        if http_url and not cmd:
            headers = {str(k): str(v) for k, v in (cfg.get("headers") or {}).items()} if isinstance(cfg.get("headers"), dict) else {}
            out.append(
                ExternalMcpServer(
                    name=str(name),
                    source=source,
                    transport="http",
                    url=http_url,
                    headers=headers,
                )
            )
        elif cmd:
            args = [str(a) for a in (cfg.get("args") or [])] if isinstance(cfg.get("args"), list) else []
            env = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} if isinstance(cfg.get("env"), dict) else {}
            cwd = str(cfg.get("cwd") or "").strip()
            out.append(
                ExternalMcpServer(
                    name=str(name),
                    source=source,
                    transport="stdio",
                    command=cmd,
                    args=args,
                    env=env,
                    cwd=cwd,
                )
            )
    return out


def discover_external_mcps(extra_paths: List[str] | None = None, include_defaults: bool = True) -> List[ExternalMcpServer]:
    """Discover MCP servers from known agent config files plus user-selected JSON files/folders."""
    found: Dict[str, ExternalMcpServer] = {}
    candidates: List[Tuple[str, Path]] = []

    if include_defaults:
        candidates.extend(default_mcp_config_paths())

    for raw in extra_paths or []:
        p = Path(raw.strip()).expanduser()
        if p.is_file():
            candidates.append((f"custom:{p.name}", p))
        elif p.is_dir():
            for child in sorted(p.glob("*.json")):
                candidates.append((f"dir:{child.name}", child))

    for source, path in candidates:
        for srv in _parse_mcp_file(source, path):
            key = f"{srv.source}:{srv.name}" if srv.name in found else srv.name
            if srv.name not in found:
                found[srv.name] = srv
            elif found[srv.name].source != srv.source:
                # Keep first by priority; avoid duplicate clutter
                found[key] = srv

    return sorted(found.values(), key=lambda s: (s.source, s.name.lower()))


class ExternalMcpClient:
    """One-shot MCP client (stdio JSON-RPC or Streamable HTTP) for calling an external MCP server."""

    @staticmethod
    def _stdio_roundtrip(server: ExternalMcpServer, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        env = os.environ.copy()
        env.update(server.env)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [server.command, *server.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=server.cwd or None,
            creationflags=creationflags,
        )
        assert proc.stdin is not None and proc.stdout is not None
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "terminal-mcp-hub", "version": "2.0.0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
        ]
        result_box: Dict[str, Any] = {}
        err_box: List[str] = []

        def _reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                text = line.strip()
                if not text or not text.startswith("{"):
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == 2:
                    result_box["msg"] = msg
                    return

        def _stderr_reader() -> None:
            if proc.stderr is not None:
                err_box.append(proc.stderr.read(4000))

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        te = threading.Thread(target=_stderr_reader, daemon=True)
        te.start()
        try:
            for m in messages:
                proc.stdin.write(json.dumps(m, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            t.join(timeout=timeout)
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()

        if "msg" not in result_box:
            detail = "".join(err_box).strip()[:500]
            raise TimeoutError(f"External MCP server '{server.name}' did not respond within {timeout}s. {detail}".strip())
        resp = result_box["msg"]
        if "error" in resp:
            raise RuntimeError(f"MCP error from '{server.name}': {resp['error']}")
        return resp.get("result") or {}

    @staticmethod
    def _http_roundtrip(server: ExternalMcpServer, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **server.headers,
        }

        def _post(body: Dict[str, Any], sid: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
            hdrs = dict(headers)
            if sid:
                hdrs["Mcp-Session-Id"] = sid
            req = urllib.request.Request(
                server.url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                new_sid = resp.headers.get("Mcp-Session-Id") or sid
                if resp.status == 202:
                    return None, new_sid
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return None, new_sid
                if raw.startswith("data:") or "\ndata:" in raw:
                    for line in reversed(raw.splitlines()):
                        if line.startswith("data:"):
                            return json.loads(line[5:].strip()), new_sid
                return json.loads(raw), new_sid

        _, sid = _post(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "terminal-mcp-hub", "version": "2.0.0"}}}
        )
        try:
            _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        except Exception:
            pass
        resp, _ = _post({"jsonrpc": "2.0", "id": 2, "method": method, "params": params}, sid)
        if not resp:
            raise RuntimeError(f"Empty response from HTTP MCP '{server.name}'.")
        if "error" in resp:
            raise RuntimeError(f"MCP error from '{server.name}': {resp['error']}")
        return resp.get("result") or {}

    @classmethod
    def list_tools(cls, server: ExternalMcpServer, timeout: float = 30.0) -> List[Dict[str, Any]]:
        if server.transport == "http":
            res = cls._http_roundtrip(server, "tools/list", {}, timeout=timeout)
        else:
            res = cls._stdio_roundtrip(server, "tools/list", {}, timeout=timeout)
        return list(res.get("tools") or [])

    @classmethod
    def call_tool(cls, server: ExternalMcpServer, tool: str, arguments: Dict[str, Any], timeout: float = 120.0) -> Dict[str, Any]:
        params = {"name": tool, "arguments": arguments or {}}
        if server.transport == "http":
            return cls._http_roundtrip(server, "tools/call", params, timeout=timeout)
        return cls._stdio_roundtrip(server, "tools/call", params, timeout=timeout)
