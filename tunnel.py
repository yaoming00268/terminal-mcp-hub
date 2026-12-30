from __future__ import annotations

import re
import shutil
import subprocess
import threading
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

from config import APP_DIR

TUNNEL_LOG_PATH = APP_DIR / "tunnel.log"

URL_PATTERNS = {
    "cloudflared_quick": re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE),
    "localhost_run": re.compile(r"https://[a-z0-9.-]+\.lhr\.life", re.IGNORECASE),
    "pinggy": re.compile(r"https://[a-z0-9.-]+\.(?:a\.)?(?:free\.)?pinggy\.(?:link|io|online)", re.IGNORECASE),
}

BACKEND_LABELS = {
    "localhost_run": "localhost.run (SSH 推荐，免安装)",
    "pinggy": "Pinggy (SSH 备用)",
    "cloudflared_quick": "Cloudflare Quick (trycloudflare)",
    "cloudflared_token": "Cloudflare Named Tunnel (Token)",
}


def find_cloudflared(custom_path: str = "") -> Optional[str]:
    if custom_path and Path(custom_path).is_file():
        return str(Path(custom_path))
    on_path = shutil.which("cloudflared")
    if on_path:
        return on_path
    candidates = [
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
        Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def find_ssh() -> Optional[str]:
    on_path = shutil.which("ssh")
    if on_path:
        return on_path
    win_ssh = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
    if win_ssh.is_file():
        return str(win_ssh)
    return None


def _friendly_error(text: str) -> str:
    low = text.lower()
    if "429" in low and "trycloudflare" in low:
        return "Cloudflare Quick Tunnel 被限流 (HTTP 429)，建议切换为 localhost.run (SSH)。"
    if "429" in low:
        return f"隧道服务限流 (HTTP 429)：{text}"
    if "permission denied" in low:
        return f"SSH 认证失败：{text}"
    if "could not resolve host" in low or "connection timed out" in low:
        return f"网络连接失败：{text}"
    return text


class TunnelManager:
    def __init__(
        self,
        on_url: Optional[Callable[[str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_exit: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        self.on_url = on_url
        self.on_log = on_log
        self.on_exit = on_exit
        self._proc: Optional[subprocess.Popen[str]] = None
        self._reader: Optional[threading.Thread] = None
        self.public_url: str = ""
        self.last_error: str = ""
        self.active_backend: str = ""
        self._stopping: bool = False

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(
        self,
        local_url: str,
        backend: str = "localhost_run",
        custom_cloudflared_path: str = "",
        cloudflare_token: str = "",
        manual_public_url: str = "",
    ) -> str:
        if self.running:
            return self.public_url

        parsed = urllib.parse.urlparse(local_url)
        host = parsed.hostname or "127.0.0.1"
        if host == "0.0.0.0":
            host = "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        self.public_url = ""
        self.last_error = ""
        self.active_backend = backend
        self._stopping = False

        if backend == "localhost_run":
            exe = find_ssh()
            if not exe:
                raise FileNotFoundError("未找到系统 ssh.exe，请启用 Windows OpenSSH Client。")
            if parsed.scheme == "https":
                raise ValueError("localhost.run SSH 转发仅支持本地 HTTP 目标；请在「安全与高级」中关闭本地自签名 HTTPS。")
            args = [
                exe,
                "-T",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=3",
                "-R", f"80:{host}:{port}",
                "nokey@localhost.run",
            ]
        elif backend == "pinggy":
            exe = find_ssh()
            if not exe:
                raise FileNotFoundError("未找到系统 ssh.exe，请启用 Windows OpenSSH Client。")
            if parsed.scheme == "https":
                raise ValueError("Pinggy SSH 转发仅支持本地 HTTP 目标；请在「安全与高级」中关闭本地自签名 HTTPS。")
            args = [
                exe,
                "-T",
                "-p", "443",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=3",
                "-R", f"0:{host}:{port}",
                "a.pinggy.io",
            ]
        elif backend == "cloudflared_quick":
            exe = find_cloudflared(custom_cloudflared_path)
            if not exe:
                raise FileNotFoundError("未找到 cloudflared.exe。可执行: winget install --id Cloudflare.cloudflared -e")
            args = [exe, "tunnel", "--url", local_url, "--no-autoupdate"]
            if parsed.scheme == "https":
                args.append("--no-tls-verify")
        elif backend == "cloudflared_token":
            exe = find_cloudflared(custom_cloudflared_path)
            if not exe:
                raise FileNotFoundError("未找到 cloudflared.exe。")
            tok = cloudflare_token.strip()
            if not tok:
                raise ValueError("请先在「安全与高级」中填写 Cloudflare Tunnel Token。")
            args = [exe, "tunnel", "--no-autoupdate", "run", "--token", tok]
            if manual_public_url.strip():
                self.public_url = manual_public_url.strip().rstrip("/")
        else:
            raise ValueError(f"不支持的隧道类型: {backend}")

        pattern = URL_PATTERNS.get(backend)
        try:
            TUNNEL_LOG_PATH.write_text(f"=== Start {backend}: {' '.join(a if a != cloudflare_token else '***' for a in args)} ===\n", encoding="utf-8")
        except Exception:
            pass

        self._proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        if self.public_url and self.on_url:
            self.on_url(self.public_url)

        def _watch() -> None:
            proc = self._proc
            if not proc or not proc.stdout:
                return
            last_non_empty = ""
            try:
                log_fh = TUNNEL_LOG_PATH.open("a", encoding="utf-8")
            except Exception:
                log_fh = None
            try:
                for line in proc.stdout:
                    text = line.strip()
                    if not text:
                        continue
                    last_non_empty = text
                    if log_fh:
                        log_fh.write(text + "\n")
                        log_fh.flush()
                    if self.on_log:
                        self.on_log(text)
                    low = text.lower()
                    if "faq" not in low and any(k in low for k in ("provisioning failed", "error:", "err ", "status 429", "permission denied (publickey", "timed out", "could not resolve host")):
                        self.last_error = _friendly_error(text)
                    if not self.public_url and pattern is not None:
                        m = pattern.search(text)
                        if m:
                            self.public_url = m.group(0)
                            if self.on_url:
                                self.on_url(self.public_url)
            finally:
                if log_fh:
                    log_fh.close()
            code = proc.wait()
            if self._stopping:
                err_msg = ""
            else:
                if code != 0 and not self.last_error and last_non_empty:
                    self.last_error = _friendly_error(last_non_empty)
                err_msg = self.last_error
            self.public_url = ""
            if self.on_exit:
                self.on_exit(code, err_msg)

        self._reader = threading.Thread(target=_watch, daemon=True, name="tunnel-watch")
        self._reader.start()
        return exe

    def stop(self) -> None:
        self._stopping = True
        proc = self._proc
        self._proc = None
        self.public_url = ""
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
