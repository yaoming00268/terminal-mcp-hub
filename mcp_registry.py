from __future__ import annotations

import atexit
import collections
import json
import os
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from config import APP_DIR, APP_VERSION


def _is_self_server(srv: "ExternalMcpServer") -> bool:
    """Prevent Terminal MCP Hub from discovering and recursively proxying itself."""
    if srv.name.strip().lower() == "terminal-mcp-hub":
        return True
    if srv.transport == "stdio":
        self_scripts = {
            str((APP_DIR / "cli.py").resolve()).lower(),
            str((APP_DIR / "stdio_bridge.py").resolve()).lower(),
        }
        for arg in srv.args:
            try:
                resolved = str(Path(arg).expanduser().resolve()).lower()
            except OSError:
                continue
            if resolved in self_scripts:
                return True
    return False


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

    def fingerprint(self) -> Tuple[Any, ...]:
        return (
            self.transport,
            self.command,
            tuple(self.args),
            tuple(sorted(self.env.items())),
            self.url,
            tuple(sorted(self.headers.items())),
            self.cwd,
        )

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
            if _is_self_server(srv):
                continue
            key = f"{srv.source}:{srv.name}" if srv.name in found else srv.name
            if srv.name not in found:
                found[srv.name] = srv
            elif found[srv.name].source != srv.source:
                # Keep first by priority; avoid duplicate clutter
                found[key] = srv

    return sorted(found.values(), key=lambda s: (s.source, s.name.lower()))


class _PersistentStdioSession:
    """Long-lived stdio JSON-RPC session so stateful MCP servers (e.g. sandbox-mcp) preserve state across calls."""

    def __init__(self, server: ExternalMcpServer, init_timeout: float = 30.0) -> None:
        self.server = server
        self.fp = server.fingerprint()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._pending: Dict[int, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._stderr_tail: Deque[str] = collections.deque(maxlen=40)
        self._closed = False

        env = os.environ.copy()
        env.update(server.env)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [server.command, *server.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            cwd=server.cwd or None,
            creationflags=creationflags,
        )

        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True, name=f"mcp-out-{server.name}")
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True, name=f"mcp-err-{server.name}")
        self._stdout_thread.start()
        self._stderr_thread.start()

        try:
            self.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "terminal-mcp-hub", "version": APP_VERSION},
                },
                timeout=init_timeout,
            )
            self._notify("notifications/initialized")
        except Exception:
            self.close()
            raise

    def alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    def _wake_all_pending(self, reason: str) -> None:
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for ev, box in pending:
            box["transport_error"] = reason
            ev.set()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                text = line.strip()
                if not text or not text.startswith("{"):
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                req_id = msg.get("id")
                if isinstance(req_id, int):
                    with self._pending_lock:
                        entry = self._pending.pop(req_id, None)
                    if entry is not None:
                        ev, box = entry
                        box["msg"] = msg
                        ev.set()
        finally:
            self._wake_all_pending(self._format_stderr("process exited"))

    def _read_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            for line in self.proc.stderr:
                text = line.rstrip("\r\n")
                if text:
                    self._stderr_tail.append(text)
        except Exception:
            pass

    def _format_stderr(self, prefix: str) -> str:
        tail = "\n".join(self._stderr_tail).strip()
        if tail:
            return f"{prefix}: {tail[-500:]}"
        return prefix

    def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        with self._write_lock:
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def request(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        if not self.alive():
            raise RuntimeError(self._format_stderr(f"External MCP server '{self.server.name}' is not running"))

        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (ev, box)

        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        try:
            with self._write_lock:
                assert self.proc.stdin is not None
                self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise RuntimeError(self._format_stderr(f"Failed writing to MCP '{self.server.name}': {exc}")) from exc

        if not ev.wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(
                self._format_stderr(f"External MCP server '{self.server.name}' did not respond within {timeout}s")
            )

        if "transport_error" in box:
            raise RuntimeError(f"External MCP server '{self.server.name}' {box['transport_error']}")

        resp = box["msg"]
        if "error" in resp:
            raise RuntimeError(f"MCP error from '{self.server.name}': {resp['error']}")
        return resp.get("result") or {}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self._wake_all_pending("closed")


class _PersistentHttpSession:
    """Caches Mcp-Session-Id for Streamable HTTP external MCP servers."""

    def __init__(self, server: ExternalMcpServer) -> None:
        self.server = server
        self.fp = server.fingerprint()
        self._lock = threading.Lock()
        self._next_id = 1
        self._session_id = ""
        self._initialized = False

    def _post(self, body: Dict[str, Any], timeout: float) -> Optional[Dict[str, Any]]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.server.headers,
        }
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            self.server.url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            new_sid = resp.headers.get("Mcp-Session-Id")
            if new_sid:
                self._session_id = new_sid
            if resp.status == 202:
                return None
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return None
            if raw.startswith("data:") or "\ndata:" in raw:
                for line in reversed(raw.splitlines()):
                    if line.startswith("data:"):
                        return json.loads(line[5:].strip())
            return json.loads(raw)

    def _ensure_init(self, timeout: float) -> None:
        if self._initialized:
            return
        self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "terminal-mcp-hub", "version": APP_VERSION},
                },
            },
            timeout=timeout,
        )
        self._next_id += 1
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=timeout)
        except Exception:
            pass
        self._initialized = True

    def request(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_init(timeout=min(timeout, 30.0))
                    req_id = self._next_id
                    self._next_id += 1
                    resp = self._post(
                        {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                        timeout=timeout,
                    )
                    if not resp:
                        raise RuntimeError(f"Empty response from HTTP MCP '{self.server.name}'.")
                    if "error" in resp:
                        raise RuntimeError(f"MCP error from '{self.server.name}': {resp['error']}")
                    return resp.get("result") or {}
                except urllib.error.HTTPError as exc:
                    # Stale session id (404/400): reset and re-initialize once
                    if attempt == 0 and exc.code in (400, 404) and self._session_id:
                        self._session_id = ""
                        self._initialized = False
                        continue
                    raise
            raise RuntimeError(f"Failed calling HTTP MCP '{self.server.name}'.")

    def close(self) -> None:
        with self._lock:
            self._session_id = ""
            self._initialized = False


class ExternalMcpClient:
    """Persistent MCP client pool (stdio JSON-RPC and Streamable HTTP).

    Reuses long-lived subprocesses and HTTP sessions per server so stateful MCP
    servers (such as sandbox-mcp holding sandbox_id in memory) preserve state
    across consecutive tool calls.
    """

    _pool_lock = threading.Lock()
    _stdio_sessions: Dict[str, _PersistentStdioSession] = {}
    _http_sessions: Dict[str, _PersistentHttpSession] = {}

    @classmethod
    def _get_stdio(cls, server: ExternalMcpServer) -> _PersistentStdioSession:
        fp = server.fingerprint()
        with cls._pool_lock:
            sess = cls._stdio_sessions.get(server.name)
            if sess is not None and sess.alive() and sess.fp == fp:
                return sess
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
                cls._stdio_sessions.pop(server.name, None)
            sess = _PersistentStdioSession(server)
            cls._stdio_sessions[server.name] = sess
            return sess

    @classmethod
    def _get_http(cls, server: ExternalMcpServer) -> _PersistentHttpSession:
        fp = server.fingerprint()
        with cls._pool_lock:
            sess = cls._http_sessions.get(server.name)
            if sess is not None and sess.fp == fp:
                return sess
            if sess is not None:
                sess.close()
            sess = _PersistentHttpSession(server)
            cls._http_sessions[server.name] = sess
            return sess

    @classmethod
    def _request(cls, server: ExternalMcpServer, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        if server.transport == "http":
            return cls._get_http(server).request(method, params, timeout=timeout)
        sess = cls._get_stdio(server)
        try:
            return sess.request(method, params, timeout=timeout)
        except Exception:
            # If the process crashed mid-flight, drop it so the next call restarts cleanly.
            if not sess.alive():
                with cls._pool_lock:
                    if cls._stdio_sessions.get(server.name) is sess:
                        cls._stdio_sessions.pop(server.name, None)
                sess.close()
            raise

    @classmethod
    def list_tools(cls, server: ExternalMcpServer, timeout: float = 30.0) -> List[Dict[str, Any]]:
        res = cls._request(server, "tools/list", {}, timeout=timeout)
        return list(res.get("tools") or [])

    @classmethod
    def call_tool(cls, server: ExternalMcpServer, tool: str, arguments: Dict[str, Any], timeout: float = 120.0) -> Dict[str, Any]:
        params = {"name": tool, "arguments": arguments or {}}
        return cls._request(server, "tools/call", params, timeout=timeout)

    @classmethod
    def close_server(cls, name: str) -> bool:
        closed = False
        with cls._pool_lock:
            s_stdio = cls._stdio_sessions.pop(name, None)
            s_http = cls._http_sessions.pop(name, None)
        if s_stdio is not None:
            s_stdio.close()
            closed = True
        if s_http is not None:
            s_http.close()
            closed = True
        return closed

    @classmethod
    def close_all(cls) -> None:
        with cls._pool_lock:
            stdio_list = list(cls._stdio_sessions.values())
            http_list = list(cls._http_sessions.values())
            cls._stdio_sessions.clear()
            cls._http_sessions.clear()
        for s in stdio_list:
            try:
                s.close()
            except Exception:
                pass
        for h in http_list:
            try:
                h.close()
            except Exception:
                pass

    @classmethod
    def active_sessions(cls) -> List[str]:
        with cls._pool_lock:
            alive_stdio = [k for k, v in cls._stdio_sessions.items() if v.alive()]
            http_keys = list(cls._http_sessions.keys())
        return sorted(set(alive_stdio + http_keys))


atexit.register(ExternalMcpClient.close_all)
