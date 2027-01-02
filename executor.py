from __future__ import annotations

import base64
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import AppConfig
from policy import resolve_and_check_path

# Active command registry for live cancellation (request_id -> Popen / kill handle)
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PROCS: Dict[str, subprocess.Popen[str]] = {}
_CANCEL_EVENTS: Dict[str, threading.Event] = {}

ProgressCallback = Callable[[List[str], int, Optional[int]], None]


def _kill_proc_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    pid = proc.pid
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def register_cancel_event(request_id: str) -> threading.Event:
    ev = threading.Event()
    with _ACTIVE_LOCK:
        _CANCEL_EVENTS[request_id] = ev
    return ev


def unregister_request(request_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.pop(request_id, None)
        _CANCEL_EVENTS.pop(request_id, None)


def cancel_active_request(request_id: str) -> bool:
    """Signal cancellation and forcibly terminate any running subprocess tree for `request_id`."""
    killed = False
    with _ACTIVE_LOCK:
        ev = _CANCEL_EVENTS.get(request_id)
        if ev is not None:
            ev.set()
            killed = True
        proc = _ACTIVE_PROCS.get(request_id)
    if proc is not None:
        _kill_proc_tree(proc)
        killed = True
    return killed


def truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n... [truncated {omitted} chars] ...\n{text[-tail:]}"


def _shell_exe() -> str:
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _resolve_env_setup(cfg: AppConfig, env_profile: Optional[str]) -> str:
    name = (env_profile if env_profile is not None else cfg.default_env_profile or "").strip()
    if not name or name.lower() in ("none", "off"):
        return ""
    prof = (cfg.env_profiles or {}).get(name)
    if not isinstance(prof, dict):
        return ""
    parts: List[str] = []
    setup_script = str(prof.get("setup_script") or "").strip()
    if setup_script:
        parts.append(setup_script)
    env_vars = prof.get("env")
    if isinstance(env_vars, dict):
        for k, v in env_vars.items():
            if k:
                parts.append(f"[Environment]::SetEnvironmentVariable({_ps_quote(str(k))}, {_ps_quote(str(v))}, 'Process')")
    return "\n".join(parts) + ("\n" if parts else "")


def build_command_body(
    command: str = "",
    script: str = "",
    args: Optional[List[str]] = None,
    encoding: str = "plain",
) -> Tuple[str, str]:
    """Build executable PowerShell body + human-readable display string.

    Supports:
    - `command`: standard command string
    - `script`: multi-line PowerShell script (run via temp `.ps1` file — zero quoting pain)
    - `args`: list of argv tokens (direct invocation with safe single-quote escaping)
    - `encoding`: "plain" | "base64" (UTF-16LE standard PowerShell EncodedCommand, fallback UTF-8)
    """
    enc = (encoding or "plain").strip().lower()
    if enc == "base64":
        raw_b64 = (script or command).strip()
        decoded_bytes = base64.b64decode(raw_b64)
        # Prefer UTF-16LE only when null bytes are present (native PowerShell -EncodedCommand);
        # otherwise even-length ASCII UTF-8 payloads would mis-decode as UTF-16LE CJK text.
        if b"\x00" in decoded_bytes and len(decoded_bytes) % 2 == 0:
            decoded = decoded_bytes.decode("utf-16le", errors="replace")
        else:
            decoded = decoded_bytes.decode("utf-8", errors="replace")
        return decoded, f"[base64] {decoded[:200]}"

    if args and isinstance(args, list):
        toks = [str(a) for a in args]
        if not toks:
            raise ValueError("args list cannot be empty.")
        ps_call = "& " + _ps_quote(toks[0]) + (" " + " ".join(_ps_quote(t) for t in toks[1:]) if len(toks) > 1 else "")
        return ps_call, " ".join(toks)

    if script and script.strip():
        return script, f"[script] {script.strip().splitlines()[0][:200]}"

    if command and command.strip():
        return command, command

    raise ValueError("One of 'command', 'script', or 'args' is required.")


class _PersistentSession:
    """Long-lived PowerShell subprocess preserving env vars (vcvars64, conda, PATH) & CWD."""

    def __init__(self, session_id: str, init_cwd: Path, env_setup: str) -> None:
        self.session_id = session_id
        self.lock = threading.Lock()
        self.loaded_profiles: set[str] = set()
        self.proc = subprocess.Popen(
            [
                _shell_exe(),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "-",
            ],
            cwd=str(init_cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        prelude = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            f"Set-Location -LiteralPath {_ps_quote(str(init_cwd))}\n"
            f"{env_setup}\n"
        )
        assert self.proc.stdin is not None
        self.proc.stdin.write(prelude)
        self.proc.stdin.flush()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def close(self) -> None:
        _kill_proc_tree(self.proc)

    def run(
        self,
        body: str,
        cwd: Path,
        env_profile_key: str,
        env_setup: str,
        timeout_seconds: int,
        request_id: Optional[str],
        cancel_ev: Optional[threading.Event],
        on_progress: Optional[ProgressCallback],
    ) -> Dict[str, Any]:
        marker = f"__TMH_{secrets.token_hex(6)}__"
        end_prefix = f"{marker}END:"
        t0 = time.monotonic()

        with self.lock:
            if not self.alive():
                raise RuntimeError(f"Persistent session '{self.session_id}' has exited.")
            if request_id:
                with _ACTIVE_LOCK:
                    _ACTIVE_PROCS[request_id] = self.proc
            profile_block = ""
            if env_setup and env_profile_key not in self.loaded_profiles:
                profile_block = env_setup + "\n"
                self.loaded_profiles.add(env_profile_key)

            script_fd, script_path = tempfile.mkstemp(prefix="tmh_sess_", suffix=".ps1")
            try:
                with os.fdopen(script_fd, "w", encoding="utf-8-sig") as fh:
                    fh.write(f"Set-Location -LiteralPath {_ps_quote(str(cwd))}\n")
                    if profile_block:
                        fh.write(profile_block)
                    fh.write("$global:LASTEXITCODE = 0\n")
                    fh.write(body + "\n")
                wrapper = (
                    f"Write-Output '{marker}START'\n"
                    f"try {{ . {_ps_quote(script_path)}; $__rc = if ($null -eq $LASTEXITCODE) {{ 0 }} else {{ [int]$LASTEXITCODE }} }} "
                    "catch { Write-Output ($_ | Out-String); $__rc = 1 }\n"
                    f"Write-Output ('{end_prefix}' + $__rc)\n"
                )
                assert self.proc.stdin is not None and self.proc.stdout is not None
                self.proc.stdin.write(wrapper)
                self.proc.stdin.flush()

                out_lines: List[str] = []
                tail: deque[str] = deque(maxlen=20)
                started = False
                exit_code = 0
                cancelled = False
                timed_out = False
                last_cb = 0.0

                def _reader() -> None:
                    nonlocal started, exit_code
                    assert self.proc.stdout is not None
                    for line in self.proc.stdout:
                        clean = line.rstrip("\r\n")
                        if not started:
                            if clean == f"{marker}START":
                                started = True
                            continue
                        if clean.startswith(end_prefix):
                            try:
                                exit_code = int(clean[len(end_prefix):].strip())
                            except ValueError:
                                exit_code = 0
                            break
                        out_lines.append(clean)
                        tail.append(clean)
                        if on_progress:
                            now = time.monotonic()
                            if now - last_cb >= 0.4:
                                on_progress(list(tail), int((now - t0) * 1000), self.proc.pid)

                rt = threading.Thread(target=_reader, daemon=True)
                rt.start()
                deadline = t0 + timeout_seconds
                while rt.is_alive():
                    if cancel_ev is not None and cancel_ev.is_set():
                        cancelled = True
                        _kill_proc_tree(self.proc)
                        exit_code = -2
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        _kill_proc_tree(self.proc)
                        exit_code = -1
                        break
                    rt.join(timeout=0.15)
                rt.join(timeout=1.0)
            finally:
                try:
                    os.unlink(script_path)
                except OSError:
                    pass
                if request_id:
                    with _ACTIVE_LOCK:
                        _ACTIVE_PROCS.pop(request_id, None)

        stdout = "\n".join(out_lines)
        stderr = ""
        if cancelled:
            stderr = "Command cancelled by request."
        elif timed_out:
            stderr = f"Command timed out (>{timeout_seconds}s)."
        return {
            "cwd": str(cwd),
            "session_id": self.session_id,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "stdout": stdout,
            "stderr": stderr,
        }


_SESSION_LOCK = threading.Lock()
_SESSIONS: Dict[str, _PersistentSession] = {}


def reset_session(session_id: str) -> bool:
    with _SESSION_LOCK:
        sess = _SESSIONS.pop(session_id, None)
    if sess is not None:
        sess.close()
        return True
    return False


def run_powershell(
    command: str,
    cwd: Path,
    cfg: AppConfig,
    timeout_seconds: Optional[int] = None,
    *,
    script: str = "",
    args: Optional[List[str]] = None,
    encoding: str = "plain",
    env_profile: Optional[str] = None,
    session_id: Optional[str] = None,
    request_id: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    timeout_limit = max(1, min(int(timeout_seconds or cfg.command_timeout_seconds), 600))
    body, _ = build_command_body(command=command, script=script, args=args, encoding=encoding)
    env_key = (env_profile if env_profile is not None else cfg.default_env_profile or "").strip()
    env_setup = _resolve_env_setup(cfg, env_profile)

    # Persistent PowerShell session mode (reuses vcvars64/conda/PATH across calls!)
    if session_id and session_id.strip():
        sid = session_id.strip()
        with _SESSION_LOCK:
            sess = _SESSIONS.get(sid)
            if sess is None or not sess.alive():
                sess = _PersistentSession(sid, cwd, env_setup)
                if env_setup:
                    sess.loaded_profiles.add(env_key)
                _SESSIONS[sid] = sess
        res = sess.run(body, cwd, env_key, env_setup, timeout_limit, request_id, cancel_event, on_progress)
        res["stdout"] = truncate_text(res["stdout"], cfg.max_output_chars)
        res["stderr"] = truncate_text(res["stderr"], cfg.max_output_chars)
        return res

    # One-shot execution: always run multi-line `script` / `env_setup` via temp .ps1 file (zero escaping issues!)
    use_file = bool(script.strip() or env_setup or "\n" in body or encoding.lower() == "base64")
    shell_exe = _shell_exe()
    tmp_path: Optional[str] = None
    if use_file:
        fd, tmp_path = tempfile.mkstemp(prefix="tmh_cmd_", suffix=".ps1")
        with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
            fh.write("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n")
            fh.write("$OutputEncoding = [Console]::OutputEncoding\n")
            if env_setup:
                fh.write(env_setup + "\n")
            fh.write(body + "\n")
        cmd_args = [
            shell_exe,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            tmp_path,
        ]
    else:
        wrapped = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$OutputEncoding = [Console]::OutputEncoding; "
            f"{body}"
        )
        cmd_args = [
            shell_exe,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            wrapped,
        ]

    t0 = time.monotonic()
    timed_out = False
    cancelled = False
    out_lines: List[str] = []
    err_lines: List[str] = []
    tail: deque[str] = deque(maxlen=20)
    tail_lock = threading.Lock()
    last_cb = [0.0]

    def _pump(stream, dest: List[str], prefix: str, pid: int) -> None:
        if stream is None:
            return
        for line in stream:
            clean = line.rstrip("\r\n")
            dest.append(clean)
            with tail_lock:
                tail.append(f"{prefix}{clean}" if prefix else clean)
                snap = list(tail)
            if on_progress:
                now = time.monotonic()
                if now - last_cb[0] >= 0.4:
                    last_cb[0] = now
                    on_progress(snap, int((now - t0) * 1000), pid)

    try:
        proc = subprocess.Popen(
            cmd_args,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if request_id:
            with _ACTIVE_LOCK:
                _ACTIVE_PROCS[request_id] = proc
        if on_progress:
            on_progress([], 0, proc.pid)

        t_out = threading.Thread(target=_pump, args=(proc.stdout, out_lines, "", proc.pid), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, err_lines, "[err] ", proc.pid), daemon=True)
        t_out.start()
        t_err.start()

        deadline = t0 + timeout_limit
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_proc_tree(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_proc_tree(proc)
                break
            time.sleep(0.15)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        exit_code = -2 if cancelled else (-1 if timed_out else (proc.returncode if proc.returncode is not None else -1))
    except Exception as exc:
        exit_code = -1
        err_lines.append(str(exc))
    finally:
        if request_id:
            with _ACTIVE_LOCK:
                _ACTIVE_PROCS.pop(request_id, None)
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    stdout = "\n".join(out_lines)
    stderr = "\n".join(err_lines)
    if cancelled:
        stderr = (stderr + "\nCommand cancelled by request.").strip()
    elif timed_out:
        stderr = (stderr + f"\n命令超时（>{timeout_limit}s）。").strip()

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return {
        "cwd": str(cwd),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "elapsed_ms": elapsed_ms,
        "env_profile": env_key or None,
        "stdout": truncate_text(stdout, cfg.max_output_chars),
        "stderr": truncate_text(stderr, cfg.max_output_chars),
    }


def run_powershell_admin(
    command: str,
    cwd: Path,
    cfg: AppConfig,
    timeout_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """Run a PowerShell command elevated via Windows UAC (requires prior GUI approval)."""
    timeout_limit = max(5, min(int(timeout_seconds or cfg.command_timeout_seconds), 600))
    if os.name != "nt":
        return {
            "cwd": str(cwd),
            "exit_code": -1,
            "timed_out": False,
            "elapsed_ms": 0,
            "elevated": False,
            "stdout": "",
            "stderr": "Administrator UAC elevation is only supported on Windows.",
        }

    shell_exe = _shell_exe()
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="tmh_admin_") as tmpdir:
        tmp = Path(tmpdir)
        script_file = tmp / "run.ps1"
        out_file = tmp / "stdout.txt"
        err_file = tmp / "stderr.txt"
        code_file = tmp / "exitcode.txt"

        script_body = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            f"Set-Location -LiteralPath {_ps_quote(str(cwd))}\n"
            "try {\n"
            f"  & {{ {command} }} 1> '{out_file}' 2> '{err_file}'\n"
            "  $__code = if ($null -eq $LASTEXITCODE) { 0 } else { [int]$LASTEXITCODE }\n"
            "} catch {\n"
            f"  $_ | Out-String | Set-Content -LiteralPath '{err_file}' -Encoding UTF8\n"
            "  $__code = 1\n"
            "}\n"
            f"[System.IO.File]::WriteAllText('{code_file}', [string]$__code)\n"
        )
        script_file.write_text(script_body, encoding="utf-8-sig")

        launcher = (
            f"$p = Start-Process -FilePath '{shell_exe}' "
            f"-ArgumentList '-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File','{script_file}' "
            "-Verb RunAs -PassThru -WindowStyle Hidden; "
            f"if (-not $p.WaitForExit({timeout_limit * 1000})) {{ $p.Kill(); exit 124 }}; "
            "exit 0"
        )
        try:
            proc = subprocess.run(
                [shell_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", launcher],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_limit + 30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                return {
                    "cwd": str(cwd),
                    "exit_code": proc.returncode,
                    "timed_out": proc.returncode == 124,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "elevated": False,
                    "stdout": "",
                    "stderr": proc.stderr or "UAC prompt was cancelled or timed out.",
                }
        except Exception as exc:
            return {
                "cwd": str(cwd),
                "exit_code": -1,
                "timed_out": False,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "elevated": False,
                "stdout": "",
                "stderr": str(exc),
            }

        stdout = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else ""
        stderr = err_file.read_text(encoding="utf-8", errors="replace") if err_file.exists() else ""
        exit_code = int(code_file.read_text(encoding="utf-8").strip()) if code_file.exists() else 0
        return {
            "cwd": str(cwd),
            "exit_code": exit_code,
            "timed_out": False,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "elevated": True,
            "stdout": truncate_text(stdout, cfg.max_output_chars),
            "stderr": truncate_text(stderr, cfg.max_output_chars),
        }


def list_directory(path: Optional[str], cfg: AppConfig, max_entries: int = 200) -> Dict[str, Any]:
    target = resolve_and_check_path(path, cfg, must_exist=True, expect_dir=True)
    limit = max(1, min(int(max_entries), 1000))
    entries: List[Dict[str, Any]] = []
    truncated = False
    for idx, child in enumerate(sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))):
        if idx >= limit:
            truncated = True
            break
        try:
            stat = child.stat()
            size = stat.st_size if child.is_file() else None
        except OSError:
            size = None
        entries.append(
            {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": size,
            }
        )
    return {"path": str(target), "entries": entries, "truncated": truncated}


def read_text_file(path: str, cfg: AppConfig, start_line: int = 1, end_line: int = 400) -> Dict[str, Any]:
    target = resolve_and_check_path(path, cfg, must_exist=True, expect_dir=False)
    if not target.is_file():
        raise ValueError(f"目标不是文件: {target}")
    s = max(1, int(start_line))
    e = max(s, int(end_line))
    raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    selected = raw_lines[s - 1 : e]
    content = "\n".join(selected)
    return {
        "path": str(target),
        "total_lines": len(raw_lines),
        "start_line": s,
        "end_line": min(e, len(raw_lines)),
        "content": truncate_text(content, cfg.max_output_chars),
    }


def write_text_file(target: Path, content: str, append: bool = False) -> Dict[str, Any]:
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with target.open(mode, encoding="utf-8") as fh:
        fh.write(content)
    return {
        "path": str(target),
        "mode": "append" if append else "overwrite",
        "bytes_written": len(content.encode("utf-8")),
    }


def get_environment(cfg: AppConfig) -> Dict[str, Any]:
    local_app = os.environ.get("LOCALAPPDATA", "")
    return {
        "permission_level": cfg.permission_level,
        "directory_restrictions_active": cfg.permission_level != "turbo",
        "default_cwd": str(cfg.effective_default_cwd()),
        "configured_default_cwd": cfg.default_cwd,
        "allowed_roots": list(cfg.allowed_roots),
        "queue_dir": str(cfg.effective_queue_dir()),
        "file_queue_auto_discover": cfg.file_queue_auto_discover,
        "default_env_profile": cfg.default_env_profile,
        "env_profiles": list((cfg.env_profiles or {}).keys()),
        "user_profile": os.environ.get("USERPROFILE", ""),
        "local_appdata": local_app,
        "tools": {
            name: shutil.which(name)
            for name in ("pwsh", "powershell", "dotnet", "cargo", "python", "node", "git", "ffmpeg", "ffprobe", "cloudflared")
        },
    }
