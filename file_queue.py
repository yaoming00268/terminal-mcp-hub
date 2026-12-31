from __future__ import annotations

import datetime
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from config import AppConfig

PROTOCOL_TEXT = """# Local File Queue Protocol (Terminal MCP Hub)

This folder is monitored locally by **Terminal MCP Hub** (zero tunnel, zero public network).
Every request is strictly governed by the GUI's permission level, directory allowlist,
command allowlist, hard denylist, interactive approval popup, and `audit.log`.

## Directories
- `requests/`  — Write `<id>.json` here to submit a request.
- `responses/` — Poll `<id>.json` here for the result.
- `archive/`   — Processed requests are moved here automatically.

## Request JSON Format
```json
{
  "id": "req-001",
  "tool": "run_command",
  "arguments": {
    "command": "git status",
    "cwd": "/path/to/workspace",
    "timeout_seconds": 120
  }
}
```
Supported tools:
- Terminal & files: `run_command` (supports `run_as_admin`), `list_directory`, `read_file`, `write_file`, `get_environment`, `get_policy_status`
- Permission control: `request_permission_change` (`review` / `auto` / `turbo`)
- External MCP hub: `list_external_mcps`, `list_external_mcp_tools`, `call_external_mcp_tool`
- External Skill hub: `list_external_skills`, `read_external_skill`
(Arguments may be placed inside `"arguments"` or directly at the top level of the JSON object.)

```json
{
  "id": "req-admin-001",
  "tool": "run_command",
  "arguments": {
    "command": "whoami /groups",
    "cwd": "/path/to/workspace",
    "run_as_admin": true
  }
}
```
Note: `run_as_admin: true` always prompts the user in the desktop GUI and then triggers Windows UAC.

To ask the user to change permission mode (`review` / `auto` / `turbo`):
```json
{
  "id": "req-perm-001",
  "tool": "request_permission_change",
  "arguments": {
    "target_mode": "auto",
    "reason": "Run build and test commands without pausing on each step."
  }
}
```

## Response JSON Format
```json
{
  "id": "req-001",
  "ok": true,
  "tool": "run_command",
  "timestamp": "2026-12-30 14:50:00",
  "result": { ... }
}
```
Always use a unique `id` per request (e.g. timestamp or counter) and wait for `responses/<id>.json`.
"""


def discover_gemini_mounted_folders() -> List[Path]:
    """Read Gemini Desktop's connected_folders.json (Windows) without modifying it."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    if not local_app:
        return []
    cf_path = Path(local_app) / "Gemini" / "connected_folders.json"
    if not cf_path.is_file():
        return []
    try:
        raw = json.loads(cf_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    found: List[Path] = []
    seen: Set[str] = set()
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    if isinstance(accounts, dict):
        for acc in accounts.values():
            if not isinstance(acc, dict):
                continue
            for item in acc.get("mounted") or []:
                if not isinstance(item, str) or not item.strip():
                    continue
                try:
                    p = Path(item).expanduser().resolve()
                except OSError:
                    continue
                key = str(p).lower()
                if key not in seen and p.is_dir():
                    seen.add(key)
                    found.append(p)
    return found


class FileQueueWatcher:
    def __init__(
        self,
        cfg: AppConfig,
        handle_tool_call: Callable[[str, Dict[str, Any], str], Dict[str, Any]],
        on_status: Optional[Callable[[bool, str], None]] = None,
        on_processed: Optional[Callable[[str, bool], None]] = None,
    ) -> None:
        self.cfg = cfg
        self._handle_tool_call = handle_tool_call
        self.on_status = on_status
        self.on_processed = on_processed
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._retry_counts: Dict[str, int] = {}
        self.running = False
        self.processed_count = 0

    def queue_root(self) -> Path:
        return self.cfg.effective_queue_dir()

    def active_queue_roots(self) -> List[Path]:
        """Return primary queue dir plus all auto-discovered Gemini/workspace queue dirs."""
        roots: List[Path] = []
        seen: Set[str] = set()

        def _add(p: Path) -> None:
            try:
                rp = p.resolve()
            except OSError:
                return
            key = str(rp).lower()
            if key not in seen:
                seen.add(key)
                roots.append(rp)

        # Always include configured primary queue dir
        primary = self.queue_root()
        _add(primary)

        if self.cfg.file_queue_auto_discover:
            # Check allowed_roots -> <root>/.terminal_hub (only if it already exists)
            for raw in self.cfg.allowed_roots:
                if not raw or not raw.strip():
                    continue
                p = Path(raw).expanduser()
                if (p / ".terminal_hub" / "requests").is_dir():
                    _add(p / ".terminal_hub")
                elif (p / "requests").is_dir():
                    _add(p)

            # Check every folder mounted in Gemini Desktop connected_folders.json
            for mp in discover_gemini_mounted_folders():
                if mp.name.lower() == ".terminal_hub":
                    _add(mp)
                elif (mp / ".terminal_hub" / "requests").is_dir():
                    _add(mp / ".terminal_hub")
                elif (mp / "requests").is_dir() and (mp / "responses").is_dir():
                    _add(mp)
        return roots

    def ensure_dirs(self) -> Path:
        root = self.queue_root()
        (root / "requests").mkdir(parents=True, exist_ok=True)
        (root / "responses").mkdir(parents=True, exist_ok=True)
        (root / "archive").mkdir(parents=True, exist_ok=True)
        proto_path = root / "PROTOCOL.md"
        if not proto_path.exists():
            proto_path.write_text(PROTOCOL_TEXT, encoding="utf-8")
        return root

    def _write_response(self, resp_dir: Path, req_id: str, payload: Dict[str, Any]) -> None:
        safe_id = "".join(ch for ch in req_id if ch.isalnum() or ch in ("-", "_", ".")) or f"resp-{int(time.time()*1000)}"
        target = resp_dir / f"{safe_id}.json"
        tmp = resp_dir / f".{safe_id}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)

    def _archive(self, req_path: Path, archive_dir: Path) -> None:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = archive_dir / f"{stamp}_{req_path.name}"
        try:
            req_path.replace(dest)
        except OSError:
            try:
                req_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _process_one(self, req_path: Path, resp_dir: Path, archive_dir: Path) -> None:
        key = str(req_path)
        try:
            raw_text = req_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
        except Exception as exc:
            retries = self._retry_counts.get(key, 0) + 1
            self._retry_counts[key] = retries
            if retries < 5:
                return
            self._retry_counts.pop(key, None)
            req_id = req_path.stem
            self._write_response(
                resp_dir,
                req_id,
                {
                    "id": req_id,
                    "ok": False,
                    "tool": "",
                    "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "error": f"无效的请求 JSON: {exc}",
                },
            )
            self._archive(req_path, archive_dir)
            self.processed_count += 1
            if self.on_processed:
                self.on_processed(f"{req_id} (JSON 解析失败)", False)
            return

        self._retry_counts.pop(key, None)
        if not isinstance(data, dict):
            req_id = req_path.stem
            self._write_response(
                resp_dir,
                req_id,
                {
                    "id": req_id,
                    "ok": False,
                    "tool": "",
                    "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "error": "请求 JSON 必须是对象 {}。",
                },
            )
            self._archive(req_path, archive_dir)
            self.processed_count += 1
            if self.on_processed:
                self.on_processed(f"{req_id} (非对象)", False)
            return

        req_id = str(data.get("id") or req_path.stem)
        tool = str(data.get("tool") or "").strip()
        if isinstance(data.get("arguments"), dict):
            args = dict(data["arguments"])
        else:
            args = {k: v for k, v in data.items() if k not in ("id", "tool", "arguments")}

        # Move to archive before running so restarts never re-execute the same request
        self._archive(req_path, archive_dir)

        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ok = False
        try:
            mcp_result = self._handle_tool_call(tool, args, "file_queue (local)")
            is_err = bool(mcp_result.get("isError"))
            text_out = ""
            content_list = mcp_result.get("content") or []
            if content_list and isinstance(content_list[0], dict):
                text_out = str(content_list[0].get("text", ""))
            try:
                parsed_result: Any = json.loads(text_out) if text_out else {}
            except Exception:
                parsed_result = text_out
            ok = not is_err
            self._write_response(
                resp_dir,
                req_id,
                {
                    "id": req_id,
                    "ok": ok,
                    "tool": tool,
                    "timestamp": ts,
                    "result": parsed_result,
                },
            )
        except Exception as exc:
            ok = False
            self._write_response(
                resp_dir,
                req_id,
                {
                    "id": req_id,
                    "ok": False,
                    "tool": tool,
                    "timestamp": ts,
                    "error": str(exc),
                },
            )

        self.processed_count += 1
        if self.on_processed:
            self.on_processed(f"{req_id} · {tool}", ok)

    def start(self) -> None:
        if self.running:
            return
        try:
            root = self.ensure_dirs()
        except Exception as exc:
            self.running = False
            if self.on_status:
                self.on_status(False, str(exc))
            return

        self._stop_event.clear()

        def _loop() -> None:
            self.running = True
            if self.on_status:
                self.on_status(True, str(root))
            try:
                while not self._stop_event.is_set():
                    try:
                        self.ensure_dirs()
                        for cur_root in self.active_queue_roots():
                            req_dir = cur_root / "requests"
                            if not req_dir.is_dir():
                                continue
                            resp_dir = cur_root / "responses"
                            archive_dir = cur_root / "archive"
                            resp_dir.mkdir(parents=True, exist_ok=True)
                            archive_dir.mkdir(parents=True, exist_ok=True)
                            files = sorted(
                                (p for p in req_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json" and not p.name.startswith(".")),
                                key=lambda p: p.stat().st_mtime,
                            )
                            for f in files:
                                if self._stop_event.is_set():
                                    break
                                self._process_one(f, resp_dir, archive_dir)
                    except Exception:
                        pass
                    interval = max(0.1, min(self.cfg.file_queue_poll_ms / 1000.0, 5.0))
                    self._stop_event.wait(interval)
            finally:
                self.running = False
                if self.on_status:
                    self.on_status(False, "")

        self._thread = threading.Thread(target=_loop, daemon=True, name="file-queue-watcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self.running = False
