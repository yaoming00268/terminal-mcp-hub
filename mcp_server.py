from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import html
import ipaddress
import json
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from config import AUDIT_LOG_PATH, CERT_PATH, KEY_PATH, PERMISSION_LABELS, AppConfig
from executor import (
    build_command_body,
    cancel_active_request,
    get_environment,
    list_directory,
    read_text_file,
    register_cancel_event,
    reset_session,
    run_powershell,
    run_powershell_admin,
    unregister_request,
    write_text_file,
)
from mcp_registry import ExternalMcpClient, discover_external_mcps
from policy import evaluate_command, evaluate_write_file, resolve_and_check_path
from skill_registry import discover_external_skills, read_skill_content

SERVER_NAME = "terminal-mcp-hub"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


@dataclass
class AuditEvent:
    timestamp: str
    client: str
    tool: str
    cwd: str
    command_or_target: str
    decision: str  # "ALLOW" | "ASK_ALLOW" | "ASK_DENY" | "DENY"
    reason: str
    exit_code: Optional[int] = None
    elapsed_ms: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass
class ApprovalRequest:
    request_id: str
    client: str
    tool: str
    command_or_target: str
    cwd: str
    reason: str
    suggested_prefix: str
    timeout_seconds: int
    event: threading.Event = field(default_factory=threading.Event)
    result: str = "deny"  # "allow_once" | "allow_and_whitelist" | "deny"


@dataclass
class PermissionChangeRequest:
    request_id: str
    client: str
    current_mode: str
    target_mode: str
    reason: str
    timeout_seconds: int
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False


@dataclass
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: List[str]
    client_secret: str = ""


@dataclass
class OAuthCode:
    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    scope: str
    expires_at: float


@dataclass
class OAuthToken:
    access_token: str
    refresh_token: str
    client_id: str
    scope: str
    expires_at: float


class OAuthStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.clients: Dict[str, OAuthClient] = {}
        self.codes: Dict[str, OAuthCode] = {}
        self.access_tokens: Dict[str, OAuthToken] = {}
        self.refresh_tokens: Dict[str, OAuthToken] = {}

    def register_client(self, client_name: str, redirect_uris: List[str]) -> OAuthClient:
        client_id = f"mcp_{secrets.token_urlsafe(16)}"
        client = OAuthClient(
            client_id=client_id,
            client_name=client_name or "MCP Client",
            redirect_uris=redirect_uris,
        )
        with self._lock:
            self.clients[client_id] = client
        return client

    def get_client(self, client_id: str) -> Optional[OAuthClient]:
        with self._lock:
            return self.clients.get(client_id)

    def create_code(
        self,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
    ) -> str:
        code = secrets.token_urlsafe(32)
        entry = OAuthCode(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            expires_at=time.time() + 300,
        )
        with self._lock:
            self.codes[code] = entry
        return code

    def consume_code(self, code: str) -> Optional[OAuthCode]:
        with self._lock:
            entry = self.codes.pop(code, None)
        if not entry or entry.expires_at < time.time():
            return None
        return entry

    def issue_token(self, client_id: str, scope: str) -> OAuthToken:
        access = f"tmh_{secrets.token_urlsafe(32)}"
        refresh = f"tmhr_{secrets.token_urlsafe(32)}"
        tok = OAuthToken(
            access_token=access,
            refresh_token=refresh,
            client_id=client_id,
            scope=scope,
            expires_at=time.time() + 86400,
        )
        with self._lock:
            self.access_tokens[access] = tok
            self.refresh_tokens[refresh] = tok
        return tok

    def rotate_refresh_token(self, refresh_token: str) -> Optional[OAuthToken]:
        with self._lock:
            old = self.refresh_tokens.pop(refresh_token, None)
            if old:
                self.access_tokens.pop(old.access_token, None)
        if not old:
            return None
        return self.issue_token(old.client_id, old.scope)

    def verify_access_token(self, token: str) -> bool:
        with self._lock:
            tok = self.access_tokens.get(token)
            if not tok:
                return False
            if tok.expires_at < time.time():
                self.access_tokens.pop(token, None)
                return False
            return True

    def revoke_all(self) -> int:
        with self._lock:
            count = len(self.access_tokens)
            self.codes.clear()
            self.access_tokens.clear()
            self.refresh_tokens.clear()
            return count


def ensure_local_tls_cert(cert_path: Path = CERT_PATH, key_path: Path = KEY_PATH) -> Tuple[Path, Path]:
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Terminal MCP Hub Localhost")]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "run_command",
        "description": (
            "Execute a Windows PowerShell command on the host machine. Supports single-line `command`, "
            "multi-line `script` (temp .ps1 file, zero escaping pain), `args` array, `encoding: \"base64\"`, "
            "reusable `env_profile` (e.g. msvc_x64/cargo), and persistent `session_id`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "PowerShell command string (optional if script/args given)."},
                "script": {"type": "string", "description": "Multi-line PowerShell script executed via temp .ps1 file (no quote escaping needed)."},
                "args": {"type": "array", "items": {"type": "string"}, "description": "Direct argv token list, e.g. ['cargo', 'build', '--release']."},
                "encoding": {"type": "string", "enum": ["plain", "base64"], "default": "plain", "description": "Set 'base64' for UTF-16LE/UTF-8 base64 encoded command/script."},
                "env_profile": {"type": "string", "description": "Optional environment profile from config (e.g. 'msvc_x64', 'cargo')."},
                "session_id": {"type": "string", "description": "Optional persistent PowerShell session ID to reuse env vars and CWD across calls."},
                "cwd": {"type": "string", "description": "Working directory (unrestricted in turbo mode)."},
                "timeout_seconds": {"type": "integer", "description": "Optional timeout (1..600)."},
                "run_as_admin": {
                    "type": "boolean",
                    "default": False,
                    "description": "Request elevated Administrator (UAC) PowerShell execution. Always requires explicit user approval in GUI.",
                },
            },
        },
    },
    {
        "name": "cancel_request",
        "description": "Cancel a running or waiting_approval file-queue/command request by its ID and terminate its process tree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": {"type": "string", "description": "Request ID to cancel."},
                "reset_session": {"type": "string", "description": "Optional persistent PowerShell session_id to terminate/reset."},
                "reset_external_mcp": {"type": "string", "description": "Optional persistent external MCP server name to restart/reset."},
            },
        },
    },
    {
        "name": "list_directory",
        "description": "List files and folders inside an allowed directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path (defaults to configured default CWD)."},
                "max_entries": {"type": "integer", "default": 200},
            },
        },
    },
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file inside an allowed directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path inside allowed roots."},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer", "default": 400},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Write or append UTF-8 text to a file inside allowed roots. "
            "Subject to GUI permission level and optional user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path inside allowed roots."},
                "content": {"type": "string", "description": "UTF-8 content to write."},
                "append": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "get_environment",
        "description": "Inspect host environment paths, allowed roots, permission level, and available CLI tools.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_policy_status",
        "description": "Return current agent permission mode (review/auto/turbo), allowed roots, and rule counts (no secrets).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "request_permission_change",
        "description": (
            "Ask the user to switch the host permission mode between 'review' (ask before sensitive ops), "
            "'auto' (risk-based auto execution), and 'turbo' (unrestricted). Requires explicit user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_mode": {
                    "type": "string",
                    "enum": ["review", "auto", "turbo"],
                    "description": "Desired permission mode.",
                },
                "reason": {
                    "type": "string",
                    "description": "Clear explanation shown to the user explaining why the mode change is needed.",
                },
            },
            "required": ["target_mode", "reason"],
        },
    },
    {
        "name": "list_external_mcps",
        "description": "List external MCP servers discovered from Antigravity/Gemini CLI/Claude/Cursor and custom user paths (secrets redacted).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_external_mcp_tools",
        "description": "Query tools/list from an enabled external MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {"server": {"type": "string", "description": "External MCP server name."}},
            "required": ["server"],
        },
    },
    {
        "name": "call_external_mcp_tool",
        "description": "Invoke a tool on an enabled external MCP server (subject to review/auto/turbo permission mode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "External MCP server name."},
                "tool": {"type": "string", "description": "Tool name exposed by that external server."},
                "arguments": {"type": "object", "description": "Tool arguments object.", "default": {}},
            },
            "required": ["server", "tool"],
        },
    },
    {
        "name": "list_external_skills",
        "description": "List external Agent skills (SKILL.md) discovered from Antigravity/Gemini/Claude/custom folders.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_external_skill",
        "description": "Read the full SKILL.md content and helper file list for an enabled external skill.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name."}},
            "required": ["name"],
        },
    },
]


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


def _valid_redirect_uri(uri: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(uri)
    except Exception:
        return False
    if parsed.scheme == "https" and parsed.netloc:
        return True
    if parsed.scheme == "http" and (parsed.hostname in ("127.0.0.1", "localhost")):
        return True
    return False


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class McpServerRuntime:
    def __init__(
        self,
        cfg: AppConfig,
        on_audit: Optional[Callable[[AuditEvent], None]] = None,
        on_approval_request: Optional[Callable[[ApprovalRequest], None]] = None,
        on_permission_change_request: Optional[Callable[[PermissionChangeRequest], None]] = None,
        on_permission_changed: Optional[Callable[[str], None]] = None,
        on_whitelist_add: Optional[Callable[[str], None]] = None,
        on_status_change: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.on_audit = on_audit
        self.on_approval_request = on_approval_request
        self.on_permission_change_request = on_permission_change_request
        self.on_permission_changed = on_permission_changed
        self.on_whitelist_add = on_whitelist_add
        self.on_status_change = on_status_change
        self.oauth_store = OAuthStore()
        self.public_base_url: str = ""
        self._sessions: Dict[str, float] = {}
        self._sessions_lock = threading.Lock()
        self._uvicorn_server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self.running = False
        self.last_error = ""
        self.app = self._build_app()

    def _request_origin(self, request: Request) -> str:
        if self.public_base_url:
            return self.public_base_url.rstrip("/")
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or f"{self.cfg.host}:{self.cfg.port}"
        return f"{proto}://{host}".rstrip("/")

    def _record_audit(self, ev: AuditEvent) -> None:
        try:
            with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "ts": ev.timestamp,
                            "client": ev.client,
                            "tool": ev.tool,
                            "cwd": ev.cwd,
                            "target": ev.command_or_target,
                            "decision": ev.decision,
                            "reason": ev.reason,
                            "exit_code": ev.exit_code,
                            "elapsed_ms": ev.elapsed_ms,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except Exception:
            pass
        if self.on_audit:
            self.on_audit(ev)

    def _check_auth(self, request: Request, path_token: Optional[str] = None) -> Tuple[bool, str]:
        client_host = request.client.host if request.client else ""
        mode = self.cfg.auth_mode

        if mode == "localhost_no_auth" and _is_loopback(client_host) and not request.headers.get("cf-connecting-ip") and not request.headers.get("x-forwarded-for"):
            return True, "localhost"

        # Optional secret URL path
        if self.cfg.allow_secret_path and path_token:
            if hmac.compare_digest(path_token, self.cfg.bearer_token):
                return True, "path_token"

        # X-API-Key header
        api_key = request.headers.get("x-api-key", "").strip()
        if api_key and hmac.compare_digest(api_key, self.cfg.bearer_token):
            return True, "api_key"

        # Authorization: Bearer <token>
        auth_header = request.headers.get("authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            presented = auth_header[7:].strip()
            if presented and hmac.compare_digest(presented, self.cfg.bearer_token):
                return True, "bearer_static"
            if mode == "oauth_and_token" and presented and self.oauth_store.verify_access_token(presented):
                return True, "oauth_bearer"

        return False, "unauthorized"

    def _ask_user(self, client: str, tool: str, target: str, cwd: str, reason: str, suggested_prefix: str) -> str:
        if not self.on_approval_request:
            return "deny"
        req = ApprovalRequest(
            request_id=secrets.token_hex(6),
            client=client,
            tool=tool,
            command_or_target=target,
            cwd=cwd,
            reason=reason,
            suggested_prefix=suggested_prefix,
            timeout_seconds=max(10, int(self.cfg.approval_timeout_seconds)),
        )
        self.on_approval_request(req)
        signaled = req.event.wait(timeout=req.timeout_seconds)
        if not signaled:
            return "deny"
        if req.result == "allow_and_whitelist" and suggested_prefix and self.on_whitelist_add:
            self.on_whitelist_add(suggested_prefix)
        return req.result

    def _handle_tool_call(self, tool_name: str, args: Dict[str, Any], client_label: str) -> Dict[str, Any]:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if tool_name == "list_external_mcps":
            servers = discover_external_mcps(self.cfg.external_mcp_paths, self.cfg.external_mcp_auto_discover)
            disabled_set = set(self.cfg.disabled_external_mcps)
            payload = {"servers": [s.to_public_dict(s.name not in disabled_set) for s in servers]}
            self._record_audit(AuditEvent(ts, client_label, tool_name, "", "(mcps)", "ALLOW", f"Listed {len(servers)} external MCPs", 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "list_external_mcp_tools":
            srv_name = str(args.get("server", "")).strip()
            servers = discover_external_mcps(self.cfg.external_mcp_paths, self.cfg.external_mcp_auto_discover)
            target_srv = next((s for s in servers if s.name == srv_name), None)
            if not target_srv:
                return {"content": [{"type": "text", "text": json.dumps({"error": f"External MCP not found: {srv_name}"}, ensure_ascii=False)}], "isError": True}
            if srv_name in self.cfg.disabled_external_mcps:
                return {"content": [{"type": "text", "text": json.dumps({"blocked": True, "reason": f"External MCP '{srv_name}' is disabled in GUI ('外部 MCP 与 Skill' tab)."}, ensure_ascii=False)}], "isError": True}
            try:
                tools = ExternalMcpClient.list_tools(target_srv)
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", srv_name, "ALLOW", f"Listed {len(tools)} tools", 0, 0))
                return {"content": [{"type": "text", "text": json.dumps({"server": srv_name, "tools": tools}, ensure_ascii=False, indent=2)}], "isError": False}
            except Exception as exc:
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", srv_name, "DENY", str(exc)))
                return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}], "isError": True}

        if tool_name == "call_external_mcp_tool":
            srv_name = str(args.get("server", "")).strip()
            ext_tool = str(args.get("tool", "")).strip()
            ext_args = args.get("arguments") or {}
            servers = discover_external_mcps(self.cfg.external_mcp_paths, self.cfg.external_mcp_auto_discover)
            target_srv = next((s for s in servers if s.name == srv_name), None)
            if not target_srv:
                return {"content": [{"type": "text", "text": json.dumps({"error": f"External MCP not found: {srv_name}"}, ensure_ascii=False)}], "isError": True}
            if srv_name in self.cfg.disabled_external_mcps:
                return {"content": [{"type": "text", "text": json.dumps({"blocked": True, "reason": f"External MCP '{srv_name}' is disabled in GUI ('外部 MCP 与 Skill' tab)."}, ensure_ascii=False)}], "isError": True}
            audit_decision = "ALLOW"
            if self.cfg.permission_level == "review":
                preview = f"{srv_name}.{ext_tool}({json.dumps(ext_args, ensure_ascii=False)[:400]})"
                ans = self._ask_user(client_label, "call_external_mcp_tool", preview, "", f"Review mode: approve calling external MCP '{srv_name}' tool '{ext_tool}'?", "")
                if ans not in ("allow_once", "allow_and_whitelist"):
                    self._record_audit(AuditEvent(ts, client_label, tool_name, "", preview, "ASK_DENY", "User denied external MCP call"))
                    return {"content": [{"type": "text", "text": json.dumps({"blocked": True, "reason": "User denied external MCP call."}, ensure_ascii=False)}], "isError": True}
                audit_decision = "ASK_ALLOW"
            try:
                ext_res = ExternalMcpClient.call_tool(target_srv, ext_tool, ext_args)
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", f"{srv_name}.{ext_tool}", audit_decision, "External MCP call completed", 0, 0))
                return {"content": [{"type": "text", "text": json.dumps({"server": srv_name, "tool": ext_tool, "result": ext_res}, ensure_ascii=False, indent=2)}], "isError": bool(ext_res.get("isError"))}
            except Exception as exc:
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", f"{srv_name}.{ext_tool}", "DENY", str(exc)))
                return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}], "isError": True}

        if tool_name == "list_external_skills":
            skills = discover_external_skills(self.cfg.external_skill_dirs, self.cfg.external_skill_auto_discover)
            disabled = set(self.cfg.disabled_external_skills)
            payload = {"skills": [sk.to_public_dict(sk.name not in disabled) for sk in skills]}
            self._record_audit(AuditEvent(ts, client_label, tool_name, "", "(skills)", "ALLOW", f"Listed {len(skills)} external skills", 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "read_external_skill":
            sk_name = str(args.get("name", "")).strip()
            skills = discover_external_skills(self.cfg.external_skill_dirs, self.cfg.external_skill_auto_discover)
            target_sk = next((sk for sk in skills if sk.name.lower() == sk_name.lower()), None)
            if not target_sk:
                return {"content": [{"type": "text", "text": json.dumps({"error": f"External skill not found: {sk_name}"}, ensure_ascii=False)}], "isError": True}
            if target_sk.name in self.cfg.disabled_external_skills:
                return {"content": [{"type": "text", "text": json.dumps({"blocked": True, "reason": f"External skill '{target_sk.name}' is disabled in GUI."}, ensure_ascii=False)}], "isError": True}
            payload = read_skill_content(target_sk, max_chars=self.cfg.max_output_chars)
            self._record_audit(AuditEvent(ts, client_label, tool_name, str(target_sk.skill_dir), target_sk.name, "ALLOW", "Read external SKILL.md", 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "cancel_request":
            target_id = str(args.get("target_id") or args.get("id") or "").strip()
            sess_id = str(args.get("reset_session") or "").strip()
            ext_mcp = str(args.get("reset_external_mcp") or "").strip()
            cancelled = cancel_active_request(target_id) if target_id else False
            session_reset = reset_session(sess_id) if sess_id else False
            ext_mcp_reset = ExternalMcpClient.close_server(ext_mcp) if ext_mcp else False
            payload = {
                "ok": True,
                "target_id": target_id or None,
                "cancelled": cancelled,
                "reset_session": sess_id or None,
                "session_reset": session_reset,
                "reset_external_mcp": ext_mcp or None,
                "external_mcp_reset": ext_mcp_reset,
            }
            self._record_audit(AuditEvent(ts, client_label, tool_name, "", target_id or sess_id or ext_mcp, "ALLOW", f"cancelled={cancelled} session_reset={session_reset} ext_mcp_reset={ext_mcp_reset}", 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "get_policy_status":
            dir_restricted = self.cfg.permission_level != "turbo"
            payload = {
                "permission_mode": self.cfg.permission_level,
                "permission_level": self.cfg.permission_level,
                "permission_label": PERMISSION_LABELS.get(self.cfg.permission_level, self.cfg.permission_level),
                "directory_restrictions_active": dir_restricted,
                "directory_note": (
                    "Turbo mode: directory allowlist is completely disabled (any path allowed)."
                    if not dir_restricted
                    else "Directory allowlist enforced in review/auto mode."
                ),
                "queue_dir": str(self.cfg.effective_queue_dir()),
                "default_cwd": self.cfg.default_cwd,
                "allowed_roots": list(self.cfg.allowed_roots),
                "default_env_profile": self.cfg.default_env_profile,
                "env_profiles": list((self.cfg.env_profiles or {}).keys()),
                "allow_permission_change_requests": self.cfg.allow_permission_change_requests,
                "turbo_enforce_denylist": self.cfg.turbo_enforce_denylist,
                "turbo_restrict_dirs": False,
                "readonly_rule_count": len(self.cfg.readonly_prefixes),
                "allowlist_rule_count": len(self.cfg.allowlist_prefixes),
                "risky_rule_count": len(self.cfg.risky_patterns),
                "denylist_rule_count": len(self.cfg.denylist_patterns),
            }
            self._record_audit(AuditEvent(ts, client_label, tool_name, "", "(policy)", "ALLOW", "Read permission status", 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "request_permission_change":
            target_mode = str(args.get("target_mode", "")).strip().lower()
            reason = str(args.get("reason", "")).strip() or "AI requested permission mode change."
            if target_mode not in ("review", "auto", "turbo"):
                return {
                    "content": [{"type": "text", "text": json.dumps({"approved": False, "error": f"Invalid mode: {target_mode}"}, ensure_ascii=False)}],
                    "isError": True,
                }
            prev_mode = self.cfg.permission_level
            if target_mode == prev_mode:
                return {
                    "content": [{"type": "text", "text": json.dumps({"approved": True, "changed": False, "previous_mode": prev_mode, "current_mode": prev_mode}, ensure_ascii=False)}],
                    "isError": False,
                }
            if not self.cfg.allow_permission_change_requests or not self.on_permission_change_request:
                msg = (
                    "Permission mode change requests are disabled or running headless. "
                    f"User can manually switch via GUI or `terminal-mcp-cli set-mode {target_mode}`."
                )
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", f"{prev_mode} -> {target_mode}", "DENY", msg))
                return {"content": [{"type": "text", "text": json.dumps({"approved": False, "previous_mode": prev_mode, "current_mode": prev_mode, "reason": msg}, ensure_ascii=False)}], "isError": True}

            req = PermissionChangeRequest(
                request_id=secrets.token_hex(6),
                client=client_label,
                current_mode=prev_mode,
                target_mode=target_mode,
                reason=reason,
                timeout_seconds=max(10, int(self.cfg.approval_timeout_seconds)),
            )
            self.on_permission_change_request(req)
            signaled = req.event.wait(timeout=req.timeout_seconds)
            if not signaled or not req.approved:
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", f"{prev_mode} -> {target_mode}", "ASK_DENY", "User denied or timed out"))
                return {
                    "content": [{"type": "text", "text": json.dumps({"approved": False, "changed": False, "previous_mode": prev_mode, "current_mode": self.cfg.permission_level, "reason": "User denied permission mode change or request timed out."}, ensure_ascii=False)}],
                    "isError": True,
                }

            self.cfg.permission_level = target_mode
            self.cfg.save()
            if self.on_permission_changed:
                self.on_permission_changed(target_mode)
            self._record_audit(AuditEvent(ts, client_label, tool_name, "", f"{prev_mode} -> {target_mode}", "ASK_ALLOW", f"User approved: {reason}"))
            return {
                "content": [{"type": "text", "text": json.dumps({"approved": True, "changed": True, "previous_mode": prev_mode, "current_mode": target_mode}, ensure_ascii=False)}],
                "isError": False,
            }

        if tool_name == "get_environment":
            payload = get_environment(self.cfg)
            self._record_audit(AuditEvent(ts, client_label, tool_name, self.cfg.default_cwd, "(env)", "ALLOW", "读取宿主环境信息", 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "list_directory":
            req_path = args.get("path") or self.cfg.default_cwd
            try:
                payload = list_directory(req_path, self.cfg, max_entries=int(args.get("max_entries", 200)))
                self._record_audit(AuditEvent(ts, client_label, tool_name, str(req_path), str(req_path), "ALLOW", "目录白名单内读取", 0, 0))
                return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}
            except Exception as exc:
                self._record_audit(AuditEvent(ts, client_label, tool_name, str(req_path), str(req_path), "DENY", str(exc)))
                return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}], "isError": True}

        if tool_name == "read_file":
            req_path = str(args.get("path", ""))
            try:
                payload = read_text_file(
                    req_path,
                    self.cfg,
                    start_line=int(args.get("start_line", 1)),
                    end_line=int(args.get("end_line", 400)),
                )
                self._record_audit(AuditEvent(ts, client_label, tool_name, str(Path(req_path).parent), req_path, "ALLOW", "目录白名单内读取", 0, 0))
                return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}
            except Exception as exc:
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", req_path, "DENY", str(exc)))
                return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}], "isError": True}

        if tool_name == "write_file":
            req_path = str(args.get("path", ""))
            content = str(args.get("content", ""))
            append = bool(args.get("append", False))
            decision, resolved = evaluate_write_file(req_path, self.cfg)
            audit_decision = decision.action
            if decision.action == "DENY":
                self._record_audit(AuditEvent(ts, client_label, tool_name, "", req_path, "DENY", decision.reason))
                return {"content": [{"type": "text", "text": json.dumps({"error": decision.reason}, ensure_ascii=False)}], "isError": True}
            if decision.action == "ASK":
                ans = self._ask_user(client_label, tool_name, f"{'[append]' if append else '[overwrite]'} {req_path} ({len(content)} chars)", str(resolved.parent if resolved else ""), decision.reason, "")
                if ans not in ("allow_once", "allow_and_whitelist"):
                    self._record_audit(AuditEvent(ts, client_label, tool_name, "", req_path, "ASK_DENY", "用户拒绝或审批超时"))
                    return {"content": [{"type": "text", "text": json.dumps({"error": "用户拒绝或审批超时。"}, ensure_ascii=False)}], "isError": True}
                audit_decision = "ASK_ALLOW"
            assert resolved is not None
            payload = write_text_file(resolved, content, append=append)
            self._record_audit(AuditEvent(ts, client_label, tool_name, str(resolved.parent), req_path, audit_decision, decision.reason, 0, 0))
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

        if tool_name == "run_command":
            raw_command = str(args.get("command", ""))
            raw_script = str(args.get("script", ""))
            raw_args = args.get("args") if isinstance(args.get("args"), list) else None
            encoding = str(args.get("encoding", "plain"))
            env_profile = args.get("env_profile")
            session_id = args.get("session_id")
            req_id = str(args.get("_request_id") or "").strip() or None
            status_cb = args.get("_status_cb")
            req_cwd = args.get("cwd") or self.cfg.default_cwd
            timeout_opt = args.get("timeout_seconds")
            run_as_admin = bool(args.get("run_as_admin", False))

            try:
                command, display_cmd = build_command_body(
                    command=raw_command,
                    script=raw_script,
                    args=raw_args,
                    encoding=encoding,
                )
            except Exception as exc:
                return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}], "isError": True}

            decision = evaluate_command(command, req_cwd, self.cfg)
            audit_decision = decision.action

            if decision.action == "DENY":
                self._record_audit(AuditEvent(ts, client_label, tool_name, str(req_cwd), display_cmd, "DENY", decision.reason))
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"blocked": True, "reason": decision.reason}, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": True,
                }

            # In review/auto mode, require GUI approval before UAC elevation;
            # in turbo mode, go directly to OS UAC prompt (no redundant double prompt).
            if run_as_admin and self.cfg.permission_level != "turbo":
                if callable(status_cb):
                    status_cb("waiting_approval")
                admin_reason = "请求以管理员权限 (UAC) 运行 PowerShell 命令，请确认命令安全。"
                ans = self._ask_user(client_label, "run_command (ADMIN)", display_cmd, str(req_cwd), admin_reason, "")
                if ans not in ("allow_once", "allow_and_whitelist"):
                    self._record_audit(AuditEvent(ts, client_label, tool_name, str(req_cwd), f"[ADMIN] {display_cmd}", "ASK_DENY", "User denied admin elevation or timed out"))
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"blocked": True, "reason": "用户拒绝管理员提权执行或审批超时。"}, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": True,
                    }
                audit_decision = "ASK_ALLOW"
            elif decision.action == "ASK":
                if callable(status_cb):
                    status_cb("waiting_approval")
                ans = self._ask_user(client_label, tool_name, display_cmd, str(req_cwd), decision.reason, decision.suggested_prefix)
                if ans not in ("allow_once", "allow_and_whitelist"):
                    self._record_audit(AuditEvent(ts, client_label, tool_name, str(req_cwd), display_cmd, "ASK_DENY", "用户拒绝或审批超时"))
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"blocked": True, "reason": "用户拒绝执行或审批超时。"}, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": True,
                    }
                audit_decision = "ASK_ALLOW"

            cwd_path = resolve_and_check_path(req_cwd, self.cfg, must_exist=True, expect_dir=True)
            cancel_ev = register_cancel_event(req_id) if req_id else None
            def _progress(tail_lines: List[str], elapsed_ms: int, pid: Optional[int]) -> None:
                if callable(status_cb):
                    status_cb("running", tail_lines, elapsed_ms, pid)
            if callable(status_cb):
                status_cb("running", [], 0, None)
            try:
                if run_as_admin:
                    res = run_powershell_admin(command, cwd_path, self.cfg, timeout_seconds=timeout_opt)
                else:
                    res = run_powershell(
                        raw_command,
                        cwd_path,
                        self.cfg,
                        timeout_seconds=timeout_opt,
                        script=raw_script,
                        args=raw_args,
                        encoding=encoding,
                        env_profile=str(env_profile) if env_profile is not None else None,
                        session_id=str(session_id) if session_id else None,
                        request_id=req_id,
                        cancel_event=cancel_ev,
                        on_progress=_progress if callable(status_cb) else None,
                    )
            finally:
                if req_id:
                    unregister_request(req_id)
            self._record_audit(
                AuditEvent(
                    ts,
                    client_label,
                    tool_name,
                    str(cwd_path),
                    f"[ADMIN] {display_cmd}" if run_as_admin else display_cmd,
                    audit_decision,
                    "UAC elevated" if run_as_admin else decision.reason,
                    exit_code=res["exit_code"],
                    elapsed_ms=res["elapsed_ms"],
                    stdout=res["stdout"],
                    stderr=res["stderr"],
                )
            )
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                "isError": res["exit_code"] != 0,
            }

        raise KeyError(f"Unknown tool: {tool_name}")

    def _process_jsonrpc(self, msg: Dict[str, Any], client_label: str) -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        # Notifications have no id
        if req_id is None:
            return None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
            if method == "tools/call":
                name = str(params.get("name", ""))
                args = params.get("arguments") or {}
                result = self._handle_tool_call(name, args, client_label)
                return {"jsonrpc": "2.0", "id": req_id, "result": result}
            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }

    def _build_app(self) -> FastAPI:
        app = FastAPI(title="Terminal MCP Hub", docs_url=None, redoc_url=None)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
        )

        trace_log = Path(__file__).resolve().parent / "http_trace.log"

        @app.middleware("http")
        async def _trace_requests(request: Request, call_next):
            t0 = time.monotonic()
            resp = await call_next(request)
            ms = int((time.monotonic() - t0) * 1000)
            try:
                ua = request.headers.get("user-agent", "")[:80]
                ip = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                with trace_log.open("a", encoding="utf-8") as fh:
                    fh.write(f"{ts} {resp.status_code} {ms}ms {request.method} {request.url.path} ip={ip} ua={ua}\n")
            except Exception:
                pass
            return resp

        @app.get("/health")
        async def health() -> JSONResponse:
            return JSONResponse({"status": "ok", "server": SERVER_NAME, "version": SERVER_VERSION})

        @app.get("/.well-known/oauth-protected-resource")
        @app.get("/.well-known/oauth-protected-resource/mcp")
        @app.get("/mcp/.well-known/oauth-protected-resource")
        async def oauth_protected_resource(request: Request) -> Response:
            if self.cfg.auth_mode != "oauth_and_token":
                return JSONResponse({"error": "OAuth disabled"}, status_code=404)
            origin = self._request_origin(request)
            return JSONResponse(
                {
                    "resource": f"{origin}/mcp",
                    "authorization_servers": [origin],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": ["terminal"],
                }
            )

        @app.get("/.well-known/oauth-authorization-server")
        @app.get("/.well-known/openid-configuration")
        async def oauth_as_metadata(request: Request) -> Response:
            if self.cfg.auth_mode != "oauth_and_token":
                return JSONResponse({"error": "OAuth disabled"}, status_code=404)
            origin = self._request_origin(request)
            return JSONResponse(
                {
                    "issuer": origin,
                    "authorization_endpoint": f"{origin}/oauth/authorize",
                    "token_endpoint": f"{origin}/oauth/token",
                    "registration_endpoint": f"{origin}/oauth/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                    "scopes_supported": ["terminal"],
                }
            )

        @app.post("/oauth/register")
        async def oauth_register(request: Request) -> Response:
            if self.cfg.auth_mode != "oauth_and_token":
                return JSONResponse({"error": "OAuth disabled"}, status_code=404)
            try:
                body = await request.json()
            except Exception:
                return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
            uris = body.get("redirect_uris") or []
            if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and _valid_redirect_uri(u) for u in uris):
                return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
            client_name = str(body.get("client_name", "MCP Client"))[:100]
            client = self.oauth_store.register_client(client_name, uris)
            return JSONResponse(
                {
                    "client_id": client.client_id,
                    "client_name": client.client_name,
                    "redirect_uris": client.redirect_uris,
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
                status_code=201,
            )

        def _render_auth_page(params: Dict[str, str], error_msg: str = "") -> HTMLResponse:
            esc = html.escape
            err_html = f'<div class="err">{esc(error_msg)}</div>' if error_msg else ""
            hidden_fields = "\n".join(
                f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
                for k, v in params.items()
            )
            level_label = PERMISSION_LABELS.get(self.cfg.permission_level, self.cfg.permission_level)
            roots = ", ".join(self.cfg.allowed_roots) or "(无)"
            return HTMLResponse(
                f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Terminal MCP Hub 授权确认</title>
<style>
  body{{background:#0f172a;color:#e2e8f0;font-family:system-ui,-apple-system,Segoe UI,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:20px}}
  .card{{background:#1e293b;border:1px solid #334155;border-radius:16px;padding:28px;max-width:440px;width:100%;box-shadow:0 20px 50px rgba(0,0,0,.45)}}
  h1{{margin:0 0 8px;font-size:20px}}
  p{{color:#94a3b8;font-size:13px;line-height:1.5;margin:6px 0}}
  .meta{{background:#0f172a;border:1px solid #334155;border-radius:10px;padding:12px;margin:16px 0;font-size:12px}}
  .meta div{{margin:4px 0;word-break:break-all}}
  label{{display:block;font-size:13px;font-weight:600;margin:14px 0 6px}}
  input[type=password],input[type=text]{{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #475569;background:#0f172a;color:#f8fafc;font-size:18px;letter-spacing:4px;text-align:center}}
  button{{margin-top:16px;width:100%;padding:12px;border:0;border-radius:10px;background:#3b82f6;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
  button:hover{{background:#2563eb}}
  .err{{background:#450a0a;border:1px solid #dc2626;color:#fecaca;border-radius:8px;padding:10px;font-size:13px;margin:12px 0}}
</style>
</head>
<body>
<div class="card">
  <h1>授权连接到 Terminal MCP Hub</h1>
  <p>外部 AI 客户端正在请求访问你本机的受控终端工具。请输入桌面 GUI 中显示的 <b>6 位配对码</b> 以批准授权。</p>
  <div class="meta">
    <div><b>客户端 ID:</b> {esc(params.get('client_id',''))}</div>
    <div><b>回调地址:</b> {esc(params.get('redirect_uri',''))}</div>
    <div><b>当前权限档位:</b> {esc(level_label)}</div>
    <div><b>目录白名单:</b> {esc(roots)}</div>
  </div>
  {err_html}
  <form method="post" action="/oauth/authorize">
    {hidden_fields}
    <label for="pin">6 位配对码</label>
    <input id="pin" name="pin" type="password" inputmode="numeric" autocomplete="one-time-code" placeholder="••••••" required>
    <button type="submit">批准并连接</button>
  </form>
</div>
</body>
</html>"""
            )

        @app.get("/oauth/authorize")
        async def oauth_authorize_get(request: Request) -> Response:
            if self.cfg.auth_mode != "oauth_and_token":
                return JSONResponse({"error": "OAuth disabled"}, status_code=404)
            q = dict(request.query_params)
            client_id = q.get("client_id", "")
            redirect_uri = q.get("redirect_uri", "")
            response_type = q.get("response_type", "")
            if response_type != "code":
                return HTMLResponse("Unsupported response_type", status_code=400)
            client = self.oauth_store.get_client(client_id)
            if not client or redirect_uri not in client.redirect_uris:
                return HTMLResponse("Invalid client_id or redirect_uri", status_code=400)
            return _render_auth_page(q)

        @app.post("/oauth/authorize")
        async def oauth_authorize_post(request: Request) -> Response:
            if self.cfg.auth_mode != "oauth_and_token":
                return JSONResponse({"error": "OAuth disabled"}, status_code=404)
            form = await request.form()
            params = {k: str(v) for k, v in form.items() if k != "pin"}
            pin = str(form.get("pin", "")).strip()
            client = self.oauth_store.get_client(params.get("client_id", ""))
            redirect_uri = params.get("redirect_uri", "")
            if not client or redirect_uri not in client.redirect_uris:
                return HTMLResponse("Invalid client_id or redirect_uri", status_code=400)
            if not hmac.compare_digest(pin, self.cfg.pairing_pin):
                return _render_auth_page(params, error_msg="配对码不正确，请查看桌面 GUI 中的 6 位配对码。")
            code = self.oauth_store.create_code(
                client_id=client.client_id,
                redirect_uri=redirect_uri,
                code_challenge=params.get("code_challenge", ""),
                code_challenge_method=params.get("code_challenge_method", ""),
                scope=params.get("scope", "terminal"),
            )
            query = {"code": code}
            if params.get("state"):
                query["state"] = params["state"]
            sep = "&" if "?" in redirect_uri else "?"
            return RedirectResponse(f"{redirect_uri}{sep}{urllib.parse.urlencode(query)}", status_code=302)

        @app.post("/oauth/token")
        async def oauth_token(request: Request) -> Response:
            if self.cfg.auth_mode != "oauth_and_token":
                return JSONResponse({"error": "OAuth disabled"}, status_code=404)
            ctype = request.headers.get("content-type", "")
            if "application/json" in ctype:
                data = dict(await request.json())
            else:
                data = {k: str(v) for k, v in (await request.form()).items()}

            grant_type = data.get("grant_type", "")
            if grant_type == "authorization_code":
                code_str = data.get("code", "")
                entry = self.oauth_store.consume_code(code_str)
                if not entry:
                    return JSONResponse({"error": "invalid_grant", "error_description": "Invalid or expired code"}, status_code=400)
                if entry.redirect_uri and data.get("redirect_uri") and data["redirect_uri"] != entry.redirect_uri:
                    return JSONResponse({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status_code=400)
                if entry.code_challenge:
                    verifier = data.get("code_verifier", "")
                    if not verifier:
                        return JSONResponse({"error": "invalid_grant", "error_description": "Missing code_verifier"}, status_code=400)
                    if entry.code_challenge_method == "S256" and not hmac.compare_digest(_pkce_s256(verifier), entry.code_challenge):
                        return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)
                tok = self.oauth_store.issue_token(entry.client_id, entry.scope)
                return JSONResponse(
                    {
                        "access_token": tok.access_token,
                        "token_type": "Bearer",
                        "expires_in": 86400,
                        "refresh_token": tok.refresh_token,
                        "scope": tok.scope,
                    }
                )
            if grant_type == "refresh_token":
                tok = self.oauth_store.rotate_refresh_token(data.get("refresh_token", ""))
                if not tok:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                return JSONResponse(
                    {
                        "access_token": tok.access_token,
                        "token_type": "Bearer",
                        "expires_in": 86400,
                        "refresh_token": tok.refresh_token,
                        "scope": tok.scope,
                    }
                )
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

        async def _handle_mcp_post(request: Request, path_token: Optional[str] = None) -> Response:
            ok, auth_kind = self._check_auth(request, path_token=path_token)
            if not ok:
                origin = self._request_origin(request)
                headers = {}
                if self.cfg.auth_mode == "oauth_and_token":
                    headers["WWW-Authenticate"] = (
                        f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'
                    )
                else:
                    headers["WWW-Authenticate"] = 'Bearer realm="terminal-mcp-hub"'
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)

            try:
                body = await request.json()
            except Exception:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                    status_code=400,
                )

            session_id = request.headers.get("mcp-session-id")
            if not session_id:
                session_id = secrets.token_hex(12)
            with self._sessions_lock:
                self._sessions[session_id] = time.time()

            peer = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")
            client_label = f"{peer} ({auth_kind})"

            def _log_rpc(req_obj: dict, resp_obj: Optional[dict]) -> None:
                try:
                    m = req_obj.get("method", "")
                    rid = req_obj.get("id")
                    pv = (req_obj.get("params") or {}).get("protocolVersion", "") if isinstance(req_obj.get("params"), dict) else ""
                    err = resp_obj.get("error") if isinstance(resp_obj, dict) else None
                    acc = request.headers.get("accept", "")[:60]
                    has_sid = "Y" if request.headers.get("mcp-session-id") else "N"
                    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    with trace_log.open("a", encoding="utf-8") as fh:
                        fh.write(f"{ts} RPC method={m} id={rid} pv={pv} sid={has_sid} accept={acc} err={err}\n")
                except Exception:
                    pass

            if isinstance(body, list):
                responses = []
                for item in body:
                    if isinstance(item, dict):
                        r = self._process_jsonrpc(item, client_label)
                        _log_rpc(item, r)
                        if r is not None:
                            responses.append(r)
                if not responses:
                    return Response(status_code=202, headers={"Mcp-Session-Id": session_id})
                return JSONResponse(responses, headers={"Mcp-Session-Id": session_id})

            if not isinstance(body, dict):
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                    status_code=400,
                )

            resp = self._process_jsonrpc(body, client_label)
            _log_rpc(body, resp)
            if resp is None:
                return Response(status_code=202, headers={"Mcp-Session-Id": session_id})
            return JSONResponse(resp, headers={"Mcp-Session-Id": session_id})

        @app.post("/mcp")
        async def mcp_post(request: Request) -> Response:
            return await _handle_mcp_post(request)

        @app.post("/mcp/{path_token}")
        async def mcp_post_secret(request: Request, path_token: str) -> Response:
            return await _handle_mcp_post(request, path_token=path_token)

        @app.head("/mcp")
        @app.head("/mcp/{path_token}")
        async def mcp_head(request: Request, path_token: Optional[str] = None) -> Response:
            ok, _ = self._check_auth(request, path_token=path_token)
            if not ok:
                origin = self._request_origin(request)
                hdr = (
                    f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'
                    if self.cfg.auth_mode == "oauth_and_token"
                    else 'Bearer realm="terminal-mcp-hub"'
                )
                return Response(status_code=401, headers={"WWW-Authenticate": hdr})
            return Response(status_code=200)

        @app.get("/mcp")
        @app.get("/mcp/{path_token}")
        async def mcp_get(request: Request, path_token: Optional[str] = None) -> Response:
            ok, _ = self._check_auth(request, path_token=path_token)
            if not ok:
                origin = self._request_origin(request)
                hdr = (
                    f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'
                    if self.cfg.auth_mode == "oauth_and_token"
                    else 'Bearer realm="terminal-mcp-hub"'
                )
                return Response(status_code=401, headers={"WWW-Authenticate": hdr})

            accept = request.headers.get("accept", "").lower()
            if "text/event-stream" in accept:
                async def _sse_keepalive():
                    yield ": connected\n\n"
                    for _ in range(40):
                        if await request.is_disconnected():
                            break
                        await asyncio.sleep(15)
                        if await request.is_disconnected():
                            break
                        yield ": ping\n\n"

                return StreamingResponse(
                    _sse_keepalive(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )
            return Response(status_code=405, headers={"Allow": "POST, DELETE, HEAD, OPTIONS"})

        @app.delete("/mcp")
        @app.delete("/mcp/{path_token}")
        async def mcp_delete(request: Request, path_token: Optional[str] = None) -> Response:
            sid = request.headers.get("mcp-session-id")
            if sid:
                with self._sessions_lock:
                    self._sessions.pop(sid, None)
            return Response(status_code=204)

        return app

    def start(self) -> None:
        if self.running:
            return
        self.last_error = ""

        ssl_cert = None
        ssl_key = None
        try:
            if self.cfg.use_local_tls:
                cert_p, key_p = ensure_local_tls_cert()
                ssl_cert = str(cert_p)
                ssl_key = str(key_p)

            config = uvicorn.Config(
                app=self.app,
                host=self.cfg.host,
                port=int(self.cfg.port),
                log_level="warning",
                log_config=None,
                use_colors=False,
                ssl_certfile=ssl_cert,
                ssl_keyfile=ssl_key,
                access_log=False,
            )
            server = uvicorn.Server(config)
            self._uvicorn_server = server
        except Exception as exc:
            self.last_error = str(exc)
            self.running = False
            if self.on_status_change:
                self.on_status_change(False, self.last_error)
            return

        def _run() -> None:
            self.running = True
            if self.on_status_change:
                self.on_status_change(True, "")
            try:
                server.run()
            except BaseException as exc:
                self.last_error = str(exc)
            finally:
                self.running = False
                if self.on_status_change:
                    self.on_status_change(False, self.last_error)

        self._thread = threading.Thread(target=_run, daemon=True, name="mcp-uvicorn")
        self._thread.start()

    def stop(self) -> None:
        if self._uvicorn_server:
            self._uvicorn_server.should_exit = True
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._uvicorn_server = None
        self._thread = None
        self.running = False
        ExternalMcpClient.close_all()

    def local_base_url(self) -> str:
        scheme = "https" if self.cfg.use_local_tls else "http"
        host = "127.0.0.1" if self.cfg.host == "0.0.0.0" else self.cfg.host
        return f"{scheme}://{host}:{self.cfg.port}"
