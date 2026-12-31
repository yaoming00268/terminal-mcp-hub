from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from config import AppConfig

REDIRECTION_WRITE_RE = re.compile(r"(?<![-<>])(>>|>)\s*\S+")


@dataclass
class PolicyDecision:
    action: str  # "ALLOW" | "ASK" | "DENY"
    reason: str
    matched_rule: str = ""
    suggested_prefix: str = ""


def resolve_and_check_path(
    raw_path: Optional[str],
    cfg: AppConfig,
    must_exist: bool = True,
    expect_dir: bool = False,
) -> Path:
    base = raw_path.strip() if raw_path and raw_path.strip() else cfg.default_cwd
    if not base:
        raise ValueError("Path cannot be empty.")
    target = Path(base).expanduser().resolve()

    if must_exist and not target.exists():
        raise ValueError(f"Path does not exist: {target}")
    if expect_dir and target.exists() and not target.is_dir():
        raise ValueError(f"Path is not a directory: {target}")

    # Turbo mode NEVER enforces directory allowlists — unrestricted access everywhere!
    if cfg.permission_level == "turbo":
        return target

    roots: List[Path] = []
    for r in cfg.allowed_roots:
        r_clean = r.strip()
        if r_clean:
            roots.append(Path(r_clean).expanduser().resolve())

    if not roots:
        raise ValueError("Allowed directories list is empty. Add a workspace folder in settings.")

    allowed = any(target == root or root in target.parents for root in roots)
    if not allowed:
        roots_text = ", ".join(str(r) for r in roots)
        raise ValueError(f"Path '{target}' is outside allowed directories ({roots_text}).")

    return target


def _normalize_cmd(command: str) -> str:
    return re.sub(r"\s+", " ", command.strip())


def _extract_suggested_prefix(command: str) -> str:
    norm = _normalize_cmd(command)
    parts = norm.split(" ")
    if not parts:
        return ""
    if len(parts) >= 2 and not parts[1].startswith("-") and not re.search(r"[\\/:]", parts[1]):
        return f"{parts[0]} {parts[1]}"
    return parts[0]


def _match_prefix(command: str, prefixes: Iterable[str]) -> Optional[str]:
    norm = _normalize_cmd(command)
    norm_lower = norm.lower()
    for p in prefixes:
        p_norm = _normalize_cmd(p)
        if not p_norm:
            continue
        p_lower = p_norm.lower()
        if norm_lower == p_lower or norm_lower.startswith(p_lower + " ") or (
            p_lower.endswith("\\") and norm_lower.startswith(p_lower)
        ):
            return p_norm
    return None


def _match_regex(command: str, patterns: Iterable[str]) -> Optional[str]:
    for pattern in patterns:
        pat = pattern.strip()
        if not pat:
            continue
        try:
            if re.search(pat, command, re.IGNORECASE):
                return pat
        except re.error:
            continue
    return None


def _has_chaining(command: str) -> bool:
    """Detect unquoted chaining/subexpression tokens in PowerShell/shell commands."""
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "`" and not in_single:
            return True
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in (";", "|", "\n", "\r"):
                return True
            if ch == "&" and i + 1 < n and command[i + 1] == "&":
                return True
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return True
        elif in_double:
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return True
        i += 1
    return False


def evaluate_command(command: str, cwd: Optional[str], cfg: AppConfig) -> PolicyDecision:
    if not command or not command.strip():
        return PolicyDecision("DENY", "Command cannot be empty.")

    # 1. Directory check (completely bypassed in turbo mode!)
    try:
        resolve_and_check_path(cwd, cfg, must_exist=True, expect_dir=True)
    except ValueError as exc:
        return PolicyDecision("DENY", str(exc))

    # 2. Hard denylist (always enforced in review/auto; optional in turbo)
    if cfg.permission_level != "turbo" or cfg.turbo_enforce_denylist:
        denied_pat = _match_regex(command, cfg.denylist_patterns)
        if denied_pat:
            return PolicyDecision(
                "DENY",
                f"Blocked by catastrophic command guardrail: {denied_pat}",
                matched_rule=denied_pat,
            )

    level = cfg.permission_level
    has_chain = _has_chaining(command)
    has_redirect = bool(REDIRECTION_WRITE_RE.search(command))
    suggested = _extract_suggested_prefix(command)

    # 3. Turbo mode — unrestricted execution
    if level == "turbo":
        return PolicyDecision("ALLOW", "Turbo mode: unrestricted execution (no directory allowlist).")

    # 4. Review mode — read-only/safe commands run directly; everything else asks user
    if level == "review":
        if not has_chain and not has_redirect:
            matched_ro = _match_prefix(command, cfg.readonly_prefixes)
            if matched_ro:
                return PolicyDecision("ALLOW", f"Matched safe read-only command: {matched_ro}", matched_rule=matched_ro)
        if has_chain:
            reason = "Review mode: command contains chaining/pipeline/subexpression — user approval required."
        elif has_redirect:
            reason = "Review mode: command redirects output to a file — user approval required."
        else:
            reason = "Review mode: mutating or unknown command — user approval required."
        return PolicyDecision("ASK", reason, suggested_prefix=suggested)

    # 5. Auto mode — risk-based automatic decision
    risky_pat = _match_regex(command, cfg.risky_patterns)
    if risky_pat:
        return PolicyDecision(
            "ASK",
            f"Auto mode flagged sensitive operation ({risky_pat}) — user approval required.",
            matched_rule=risky_pat,
            suggested_prefix=suggested,
        )

    if has_chain and not cfg.allow_shell_chaining_in_auto:
        return PolicyDecision(
            "ASK",
            "Auto mode: chained command/pipeline detected — user approval required.",
            suggested_prefix=suggested,
        )

    matched_ro = _match_prefix(command, cfg.readonly_prefixes)
    if matched_ro:
        return PolicyDecision("ALLOW", f"Auto mode: safe read-only command ({matched_ro}).", matched_rule=matched_ro)

    matched_wl = _match_prefix(command, cfg.allowlist_prefixes)
    if matched_wl:
        return PolicyDecision("ALLOW", f"Auto mode: trusted dev command ({matched_wl}).", matched_rule=matched_wl)

    return PolicyDecision(
        "ASK",
        f"Auto mode: unrecognized command outside trusted list — user approval required.",
        suggested_prefix=suggested,
    )


def evaluate_write_file(target_path: str, cfg: AppConfig) -> Tuple[PolicyDecision, Optional[Path]]:
    try:
        resolved = resolve_and_check_path(target_path, cfg, must_exist=False, expect_dir=False)
    except ValueError as exc:
        return PolicyDecision("DENY", str(exc)), None

    level = cfg.permission_level
    if level == "turbo":
        return PolicyDecision("ALLOW", "Turbo mode: unrestricted file write enabled."), resolved
    if level == "auto":
        return PolicyDecision("ALLOW", "Auto mode: file write inside workspace allowed."), resolved
    # review mode asks before writing files
    return PolicyDecision("ASK", f"Review mode: approve writing file {resolved}?"), resolved
