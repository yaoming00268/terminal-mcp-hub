#!/usr/bin/env python3
"""
Zero-dependency stdio MCP bridge that forwards local CLI/IDE MCP clients
(Gemini CLI, Antigravity, Claude Desktop, Cursor) to the running Terminal MCP Hub
GUI HTTP server so every client shares the exact same whitelist, permission level,
approval popup, and audit log.
"""

from __future__ import annotations

import json
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"


def _load_target() -> tuple[str, str, bool]:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    scheme = "https" if cfg.get("use_local_tls") else "http"
    host = cfg.get("host", "127.0.0.1")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = int(cfg.get("port", 8765))
    token = str(cfg.get("bearer_token", ""))
    return f"{scheme}://{host}:{port}/mcp", token, scheme == "https"


def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    session_id = ""
    ssl_ctx = ssl._create_unverified_context()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            continue

        req_id = payload.get("id")
        try:
            url, token, is_https = _load_target()
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if session_id:
                headers["Mcp-Session-Id"] = session_id

            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, context=ssl_ctx if is_https else None, timeout=300) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    session_id = sid
                if resp.status == 202:
                    continue
                body = resp.read().decode("utf-8", errors="replace").strip()
                if body:
                    sys.stdout.write(body + "\n")
                    sys.stdout.flush()
        except urllib.error.HTTPError as exc:
            if req_id is not None:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": f"HTTP {exc.code}: {exc.reason}"}})
        except Exception as exc:
            if req_id is not None:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32000,
                            "message": f"无法连接 Terminal MCP Hub GUI 服务（请先启动主程序）: {exc}",
                        },
                    }
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
