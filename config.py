from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List

APP_DIR = Path(__file__).resolve().parent
APP_VERSION = "2.2.0"
CONFIG_PATH = APP_DIR / "config.json"
AUDIT_LOG_PATH = APP_DIR / "audit.log"
CERT_PATH = APP_DIR / "certs" / "local_cert.pem"
KEY_PATH = APP_DIR / "certs" / "local_key.pem"

# Agent-style permission modes
PERMISSION_LEVELS = ("review", "auto", "turbo")

LEGACY_MODE_MAP: Dict[str, str] = {
    "readonly": "review",
    "ask": "review",
    "allowlist": "auto",
    "full_guarded": "turbo",
}

PERMISSION_LABELS: Dict[str, str] = {
    "review": "请求审查 (Review)",
    "auto": "自动 (Auto)",
    "turbo": "极速 (Turbo)",
}

PERMISSION_DESCRIPTIONS: Dict[str, str] = {
    "review": "在工作区目录内运行只读安全命令；执行敏感、修改或未知操作前弹窗询问。",
    "auto": "自动评估命令风险：安全与常规开发命令自动放行，敏感/高风险操作弹窗询问或拦截。",
    "turbo": "无限制运行所有命令（可在「安全与高级」中开关灾难命令硬拦截）。",
}


def _default_workspace() -> str:
    return str(Path.cwd())


def default_global_queue_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "TerminalMcpHub" / "queue"
    return Path.home() / ".terminal_hub"


DEFAULT_ENV_PROFILES: Dict[str, Dict[str, Any]] = {
    "msvc_x64": {
        "description": "Auto-locate Visual Studio vcvars64.bat and load MSVC x64 + Windows SDK environment",
        "setup_script": (
            "$__vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\\Installer\\vswhere.exe'\n"
            "if (Test-Path $__vswhere) {\n"
            "  $__vs = & $__vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath\n"
            "  if ($__vs) {\n"
            "    $__vc = Join-Path $__vs 'VC\\Auxiliary\\Build\\vcvars64.bat'\n"
            "    if (Test-Path $__vc) {\n"
            "      cmd /c \"`\"$__vc`\" >nul && set\" | ForEach-Object {\n"
            "        if ($_ -match '^([^=]+)=(.*)$') { [Environment]::SetEnvironmentVariable($matches[1], $matches[2], 'Process') }\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "}\n"
        ),
    },
    "cargo": {
        "description": "Ensure Cargo bin directory is on PATH",
        "setup_script": "$__cb = Join-Path $env:USERPROFILE '.cargo\\bin'; if ((Test-Path $__cb) -and ($env:PATH -notlike \"*$__cb*\")) { $env:PATH = \"$__cb;$env:PATH\" }\n",
    },
}


DEFAULT_READONLY_PREFIXES: List[str] = [
    "Get-ChildItem",
    "dir",
    "ls",
    "Get-Content",
    "type",
    "cat",
    "Get-Location",
    "pwd",
    "Test-Path",
    "Select-String",
    "Get-Item",
    "Get-FileHash",
    "git status",
    "git diff",
    "git log",
    "git branch",
    "git rev-parse",
    "dotnet --version",
    "dotnet --info",
    "cargo --version",
    "rustc --version",
    "python --version",
    "node --version",
    "ffmpeg -version",
    "ffprobe -version",
    "where.exe",
    "Get-Command",
    "Write-Output",
    "echo",
]

DEFAULT_ALLOWLIST_PREFIXES: List[str] = [
    "dotnet build",
    "dotnet test",
    "dotnet run",
    "dotnet restore",
    "cargo build",
    "cargo test",
    "cargo check",
    "cargo clippy",
    "npm run",
    "npm test",
    "pnpm run",
    "pnpm test",
    "git add",
    "git commit",
    "git status",
    "git diff",
    "git log",
    "git branch",
    "python",
    "pytest",
    "node",
    "ffmpeg",
    "ffprobe",
    "New-Item",
    "Copy-Item",
    "Move-Item",
]

# Risky commands that trigger user review in `auto` mode
DEFAULT_RISKY_PATTERNS: List[str] = [
    r"\b(remove-item|rm|rmdir|del|erase)\b",
    r"\bgit\s+(push|reset\s+--hard|clean\s+-fd|rebase)\b",
    r"\b(pip|winget|choco|scoop|npm\s+install\s+-g)\b",
    r"\b(curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm)\b",
    r"\b(stop-process|taskkill|kill)\b",
    r"\breg\s+(add|delete|import)\b",
    r"\bnetsh\b|\bsc\s+(stop|delete|config)\b",
]

# Catastrophic destructive patterns (always blocked unless turbo disables denylist)
DEFAULT_DENYLIST_PATTERNS: List[str] = [
    r"\bformat-volume\b",
    r"\bdiskpart\b",
    r"\bbcdedit\b",
    r"\b(shutdown|restart-computer|stop-computer)\b",
    r"\breg\s+delete\s+hklm\\system\b",
    r"\b(remove-item|rm|rmdir|del|erase)\b.*(\b[a-z]:\\(\s|$|['\"])|-recurse\s+-force\s+[a-z]:\\)",
    r"\btakeown\b.*\\windows",
    r"\bset-mppreference\b",
    r"\binvoke-expression\b|\biex\b",
    r"\bdownloadstring\b|\bdownloadfile\b",
]


def _generate_token() -> str:
    return secrets.token_urlsafe(32)


def _generate_pin() -> str:
    return f"{secrets.randbelow(900000) + 100000}"


@dataclass
class AppConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    use_local_tls: bool = False
    auto_start_server: bool = True

    # Auth: "oauth_and_token" | "token_only" | "localhost_no_auth"
    auth_mode: str = "oauth_and_token"
    bearer_token: str = field(default_factory=_generate_token)
    pairing_pin: str = field(default_factory=_generate_pin)
    allow_secret_path: bool = False

    # Agent-style permission mode: "review" | "auto" | "turbo" (default: turbo — no allowlist friction)
    permission_level: str = "turbo"
    default_cwd: str = field(default_factory=_default_workspace)
    allowed_roots: List[str] = field(default_factory=lambda: [_default_workspace()])
    readonly_prefixes: List[str] = field(default_factory=lambda: list(DEFAULT_READONLY_PREFIXES))
    allowlist_prefixes: List[str] = field(default_factory=lambda: list(DEFAULT_ALLOWLIST_PREFIXES))
    risky_patterns: List[str] = field(default_factory=lambda: list(DEFAULT_RISKY_PATTERNS))
    denylist_patterns: List[str] = field(default_factory=lambda: list(DEFAULT_DENYLIST_PATTERNS))

    # Fine-grained toggles
    allow_permission_change_requests: bool = True
    allow_shell_chaining_in_auto: bool = True
    turbo_enforce_denylist: bool = False
    turbo_restrict_dirs: bool = False

    # Limits
    command_timeout_seconds: int = 120
    approval_timeout_seconds: int = 60
    max_output_chars: int = 48000

    # Tunnel
    tunnel_backend: str = "localhost_run"  # "localhost_run" | "pinggy" | "cloudflared_quick" | "cloudflared_token"
    cloudflared_path: str = ""
    cloudflare_tunnel_token: str = ""
    manual_public_url: str = ""

    # Local File Queue (auto-discovers any Gemini Desktop connected folder + global fallback)
    file_queue_enabled: bool = True
    file_queue_auto_discover: bool = True
    auto_gitignore_queue: bool = True
    file_queue_dir: str = ""
    file_queue_poll_ms: int = 300

    # Environment profiles (reusable setup snippets for run_command / persistent sessions)
    default_env_profile: str = ""
    env_profiles: Dict[str, Dict[str, Any]] = field(
        default_factory=lambda: json.loads(json.dumps(DEFAULT_ENV_PROFILES))
    )

    # External MCP & Skill Hub (all discovered MCPs & Skills are enabled by default; opt-out via disabled_*)
    external_mcp_auto_discover: bool = True
    external_mcp_paths: List[str] = field(default_factory=list)
    disabled_external_mcps: List[str] = field(default_factory=list)
    external_skill_auto_discover: bool = True
    external_skill_dirs: List[str] = field(default_factory=list)
    disabled_external_skills: List[str] = field(default_factory=list)

    def effective_queue_dir(self) -> Path:
        raw = (self.file_queue_dir or "").strip()
        if raw:
            return Path(raw)
        return default_global_queue_dir()

    def effective_default_cwd(self) -> Path:
        raw = (self.default_cwd or "").strip()
        if raw:
            p = Path(raw).expanduser()
            if p.is_dir():
                return p.resolve()
        for root in self.allowed_roots:
            r_clean = (root or "").strip()
            if r_clean:
                rp = Path(r_clean).expanduser()
                if rp.is_dir():
                    return rp.resolve()
        return Path.home().resolve()

    def save(self, path: Path = CONFIG_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "AppConfig":
        if not path.exists():
            cfg = cls()
            cfg.save(path)
            return cfg
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            cfg = cls()
            cfg.save(path)
            return cfg

        defaults = asdict(cls())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}

        lv = str(merged.get("permission_level", "review"))
        if lv in LEGACY_MODE_MAP:
            lv = LEGACY_MODE_MAP[lv]
        if lv not in PERMISSION_LEVELS:
            lv = "review"
        merged["permission_level"] = lv

        if merged.get("auth_mode") not in ("oauth_and_token", "token_only", "localhost_no_auth"):
            merged["auth_mode"] = "oauth_and_token"
        if not merged.get("bearer_token"):
            merged["bearer_token"] = _generate_token()
        if not merged.get("pairing_pin"):
            merged["pairing_pin"] = _generate_pin()
        # Turbo mode NEVER restricts directories regardless of legacy config flags.
        merged["turbo_restrict_dirs"] = False
        if not isinstance(merged.get("env_profiles"), dict):
            merged["env_profiles"] = json.loads(json.dumps(DEFAULT_ENV_PROFILES))
        return cls(**merged)

    def rotate_bearer_token(self) -> str:
        self.bearer_token = _generate_token()
        self.save()
        return self.bearer_token

    def rotate_pairing_pin(self) -> str:
        self.pairing_pin = _generate_pin()
        self.save()
        return self.pairing_pin
