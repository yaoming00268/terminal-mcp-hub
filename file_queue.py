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

## Zero-Extra-Folder Mode (Recommended for Gemini Desktop)
You do **NOT** need to connect a separate `.terminal_hub` folder.
With `file_queue_auto_discover` enabled (default), simply write requests inside **any connected
project folder**: `<connected_folder>/.terminal_hub/requests/<id>.json`.
Terminal MCP Hub automatically detects it, drops `.terminal_hub/.gitignore` (`*`) to keep Git clean,
and defaults `cwd` to `<connected_folder>` when omitted!

Global fallback queue: `%LOCALAPPDATA%\\TerminalMcpHub\\queue`.

## Directories
- `requests/`  — Write `<id>.json` here to submit a request.
- `status/`    — Live status `<id>.json` (`queued` / `waiting_approval` / `running` / `completed` / `cancelled` / `failed`), elapsed time, and last 20 stdout/stderr lines.
- `responses/` — Final result `<id>.json`.
- `archive/`   — Processed requests are moved here automatically.
- `vision/`    — Temporary staged images for Google Drive-Hop multimodal vision.

## Request JSON Format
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
Complex commands require zero quoting gymnastics:
- `"script": "multi-line PowerShell..."` (auto-executed via temp `.ps1` file)
- `"args": ["cargo", "build", "--release"]` (direct argv invocation)
- `"encoding": "base64"` (UTF-16LE `-EncodedCommand` or UTF-8 base64)
- `"env_profile": "msvc_x64"` (built-in: `msvc_x64`, `cargo`, or custom profiles in `config.json`)
- `"session_id": "build"` (reuses a persistent PowerShell session preserving env vars & CWD)

Supported tools:
- Terminal & files: `run_command` (supports `script`, `args`, `encoding`, `env_profile`, `session_id`, `run_as_admin`), `cancel_request`, `list_directory`, `read_file`, `write_file`, `get_environment`, `get_policy_status`
- Drive-Hop Vision staging: `stage_image_for_drive_hop`, `cleanup_staged_images`
- Permission control: `request_permission_change` (`review` / `auto` / `turbo`)
- External MCP hub: `list_external_mcps`, `list_external_mcp_tools`, `call_external_mcp_tool`
- External Skill hub: `list_external_skills`, `read_external_skill`

In `turbo` mode, **all directory allowlist restrictions are completely disabled** — pass any `cwd` or file path freely.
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
            candidates: List[Any] = list(acc.get("mounted") or [])
            by_chat = acc.get("byChat")
            if isinstance(by_chat, dict):
                for chat_dirs in by_chat.values():
                    if isinstance(chat_dirs, list):
                        candidates.extend(chat_dirs)
            for item in candidates:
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
        self._in_flight: Set[str] = set()
        self._in_flight_lock = threading.Lock()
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
                elif (p / "requests").is_dir() and ((p / "responses").is_dir() or (p / "PROTOCOL.md").is_file()):
                    _add(p)

            # Check every folder mounted in Gemini Desktop connected_folders.json
            for mp in discover_gemini_mounted_folders():
                if mp.name.lower() == ".terminal_hub":
                    _add(mp)
                elif (mp / ".terminal_hub" / "requests").is_dir():
                    _add(mp / ".terminal_hub")
                elif (mp / "requests").is_dir() and ((mp / "responses").is_dir() or (mp / "PROTOCOL.md").is_file()):
                    _add(mp)
        return roots

    def ensure_dirs(self) -> Path:
        root = self.queue_root()
        (root / "requests").mkdir(parents=True, exist_ok=True)
        (root / "status").mkdir(parents=True, exist_ok=True)
        (root / "responses").mkdir(parents=True, exist_ok=True)
        (root / "archive").mkdir(parents=True, exist_ok=True)
        proto_path = root / "PROTOCOL.md"
        if not proto_path.exists():
            proto_path.write_text(PROTOCOL_TEXT, encoding="utf-8")
        return root

    def _safe_id(self, req_id: str) -> str:
        return "".join(ch for ch in req_id if ch.isalnum() or ch in ("-", "_", ".")) or f"resp-{int(time.time()*1000)}"

    def _write_json_atomic(self, folder: Path, req_id: str, payload: Dict[str, Any]) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        safe_id = self._safe_id(req_id)
        target = folder / f"{safe_id}.json"
        tmp = folder / f".{safe_id}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)

    def _write_response(self, resp_dir: Path, req_id: str, payload: Dict[str, Any]) -> None:
        self._write_json_atomic(resp_dir, req_id, payload)

    def _write_status(self, status_dir: Path, req_id: str, payload: Dict[str, Any]) -> None:
        try:
            self._write_json_atomic(status_dir, req_id, payload)
        except Exception:
            pass

    def _archive(self, req_path: Path, archive_dir: Path) -> bool:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = archive_dir / f"{stamp}_{req_path.name}"
        try:
            req_path.replace(dest)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            try:
                req_path.unlink(missing_ok=True)
                return True
            except OSError:
                return False

    def _process_one(self, req_path: Path, resp_dir: Path, archive_dir: Path) -> None:
        key = str(req_path)
        try:
            raw_text = req_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
        except Exception as exc:
            with self._in_flight_lock:
                retries = self._retry_counts.get(key, 0) + 1
                self._retry_counts[key] = retries
                if retries < 5:
                    return
                self._retry_counts.pop(key, None)
            req_id = req_path.stem
            if not self._archive(req_path, archive_dir):
                return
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
            with self._in_flight_lock:
                self.processed_count += 1
            if self.on_processed:
                self.on_processed(f"{req_id} (JSON 解析失败)", False)
            return

        with self._in_flight_lock:
            self._retry_counts.pop(key, None)
        if not isinstance(data, dict):
            req_id = req_path.stem
            if not self._archive(req_path, archive_dir):
                return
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
            with self._in_flight_lock:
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

        # Move to archive before running so restarts or concurrent ticks never re-execute the same request
        if not self._archive(req_path, archive_dir):
            return
        queue_root_dir = resp_dir.parent
        if queue_root_dir.name.lower() == ".terminal_hub" and getattr(self.cfg, "auto_gitignore_queue", True):
            try:
                gi = queue_root_dir / ".gitignore"
                if not gi.exists():
                    gi.write_text("*\n", encoding="utf-8")
            except OSError:
                pass
        status_dir = queue_root_dir / "status"
        t_start = time.monotonic()
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        def _status_cb(state: str, tail_lines: Optional[List[str]] = None, elapsed_ms: Optional[int] = None, pid: Optional[int] = None) -> None:
            self._write_status(
                status_dir,
                req_id,
                {
                    "id": req_id,
                    "tool": tool,
                    "state": state,
                    "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_ms": elapsed_ms if elapsed_ms is not None else int((time.monotonic() - t_start) * 1000),
                    "pid": pid,
                    "tail": tail_lines or [],
                },
            )

        _status_cb("queued")
        # Infer workspace folder when request originates from <workspace>/.terminal_hub
        if queue_root_dir.name.lower() == ".terminal_hub":
            args["_queue_workspace"] = str(queue_root_dir.parent)
            if tool == "run_command" and not args.get("cwd"):
                args["cwd"] = str(queue_root_dir.parent)
            elif tool == "list_directory" and not args.get("path"):
                args["path"] = str(queue_root_dir.parent)
        # Inject internal metadata so tool handlers can emit live status & register cancel handles.
        if tool == "run_command":
            args["_request_id"] = req_id
            args["_status_cb"] = _status_cb

        # Run cancel_request immediately on its own path without blocking behind long commands.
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
            final_state = "completed" if ok else "failed"
            if isinstance(parsed_result, dict):
                if parsed_result.get("cancelled"):
                    final_state = "cancelled"
                elif parsed_result.get("timed_out"):
                    final_state = "timed_out"
            _status_cb(
                final_state,
                elapsed_ms=(parsed_result.get("elapsed_ms") if isinstance(parsed_result, dict) else None),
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
            _status_cb("failed", [str(exc)])

        with self._in_flight_lock:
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
                            status_dir = cur_root / "status"
                            archive_dir = cur_root / "archive"
                            status_dir.mkdir(parents=True, exist_ok=True)
                            resp_dir.mkdir(parents=True, exist_ok=True)
                            archive_dir.mkdir(parents=True, exist_ok=True)
                            sortable: List[tuple[float, Path]] = []
                            for p in req_dir.iterdir():
                                if not (p.suffix.lower() == ".json" and not p.name.startswith(".")):
                                    continue
                                try:
                                    if p.is_file():
                                        sortable.append((p.stat().st_mtime, p))
                                except OSError:
                                    continue
                            sortable.sort(key=lambda item: item[0])
                            files = [p for _, p in sortable]
                            for f in files:
                                if self._stop_event.is_set():
                                    break
                                # Skip files already handed to a worker thread.
                                fkey = str(f)
                                with self._in_flight_lock:
                                    if fkey in self._in_flight:
                                        continue
                                # Handle cancel_request inline on the watcher thread so it interrupts running commands immediately!
                                try:
                                    peek = json.loads(f.read_text(encoding="utf-8-sig"))
                                    if isinstance(peek, dict) and str(peek.get("tool") or "").strip() == "cancel_request":
                                        self._process_one(f, resp_dir, archive_dir)
                                        continue
                                except Exception:
                                    pass
                                with self._in_flight_lock:
                                    if fkey in self._in_flight:
                                        continue
                                    self._in_flight.add(fkey)
                                def _run_bg(fp=f, rd=resp_dir, ad=archive_dir, fk=fkey):
                                    try:
                                        self._process_one(fp, rd, ad)
                                    finally:
                                        with self._in_flight_lock:
                                            self._in_flight.discard(fk)
                                threading.Thread(
                                    target=_run_bg,
                                    daemon=True,
                                    name=f"fq-worker-{f.stem[:16]}",
                                ).start()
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
