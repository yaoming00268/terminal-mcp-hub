from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import AppConfig
from policy import resolve_and_check_path


def truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n... [truncated {omitted} chars] ...\n{text[-tail:]}"


def run_powershell(command: str, cwd: Path, cfg: AppConfig, timeout_seconds: Optional[int] = None) -> Dict[str, Any]:
    timeout_limit = max(1, min(int(timeout_seconds or cfg.command_timeout_seconds), 600))
    wrapped = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [Console]::OutputEncoding; "
        f"{command}"
    )
    shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
    args = [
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
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_limit,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        exit_code = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = -1
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + f"\n命令超时（>{timeout_limit}s）。"
    except Exception as exc:
        timed_out = False
        exit_code = -1
        stdout = ""
        stderr = str(exc)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return {
        "cwd": str(cwd),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_ms": elapsed_ms,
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
    import tempfile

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

    shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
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
            f"Set-Location -LiteralPath '{str(cwd).replace(chr(39), chr(39)*2)}'\n"
            "$__err = $null\n"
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
        timed_out = False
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
                timed_out = proc.returncode == 124
                return {
                    "cwd": str(cwd),
                    "exit_code": proc.returncode,
                    "timed_out": timed_out,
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
        "default_cwd": cfg.default_cwd,
        "allowed_roots": list(cfg.allowed_roots),
        "user_profile": os.environ.get("USERPROFILE", ""),
        "local_appdata": local_app,
        "tools": {
            name: shutil.which(name)
            for name in ("pwsh", "powershell", "dotnet", "cargo", "python", "node", "git", "ffmpeg", "ffprobe", "cloudflared")
        },
    }
