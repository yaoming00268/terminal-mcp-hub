from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n", re.DOTALL)


@dataclass
class ExternalSkill:
    name: str
    description: str
    source: str
    skill_md: Path

    @property
    def skill_dir(self) -> Path:
        return self.skill_md.parent

    def to_public_dict(self, enabled: bool) -> Dict[str, object]:
        return {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "path": str(self.skill_md),
            "enabled": enabled,
        }


def default_skill_dirs() -> List[Tuple[str, Path]]:
    home = Path.home()
    return [
        ("antigravity", home / ".gemini" / "config" / "skills"),
        ("gemini", home / ".gemini" / "skills"),
        ("claude", home / ".claude" / "skills"),
        ("agents", home / ".agents" / "skills"),
    ]


def _parse_frontmatter(text: str, fallback_name: str) -> Tuple[str, str]:
    name = fallback_name
    desc = ""
    m = FRONTMATTER_RE.match(text)
    if m:
        block = m.group(1)
        m_name = re.search(r"^name:\s*(.+)$", block, re.MULTILINE)
        if m_name:
            name = m_name.group(1).strip().strip("\"'")
        m_desc = re.search(r"^description:\s*(?:>-?\s*\r?\n((?:\s+.*\r?\n?)+)|(.+))$", block, re.MULTILINE)
        if m_desc:
            raw = m_desc.group(1) or m_desc.group(2) or ""
            desc = re.sub(r"\s+", " ", raw).strip().strip("\"'")
    if not desc:
        body = FRONTMATTER_RE.sub("", text).strip().splitlines()
        for line in body:
            clean = line.strip().lstrip("#").strip()
            if clean:
                desc = clean[:180]
                break
    return name, desc


def discover_external_skills(extra_dirs: List[str] | None = None, include_defaults: bool = True) -> List[ExternalSkill]:
    sources: List[Tuple[str, Path]] = []
    if include_defaults:
        sources.extend(default_skill_dirs())
    for raw in extra_dirs or []:
        p = Path(raw.strip()).expanduser()
        if p.exists():
            sources.append((f"custom:{p.name}", p))

    found: Dict[str, ExternalSkill] = {}
    for source, base in sources:
        if not base.exists():
            continue
        md_files: List[Path] = []
        if base.is_file() and base.name.lower() == "skill.md":
            md_files = [base]
        elif base.is_dir():
            direct = base / "SKILL.md"
            if direct.is_file():
                md_files.append(direct)
            for child in sorted(base.iterdir()):
                if child.is_dir():
                    cand = child / "SKILL.md"
                    if cand.is_file():
                        md_files.append(cand)
        for md in md_files:
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            name, desc = _parse_frontmatter(text, md.parent.name)
            if name not in found:
                found[name] = ExternalSkill(name=name, description=desc, source=source, skill_md=md)
    return sorted(found.values(), key=lambda s: (s.source, s.name.lower()))


def read_skill_content(skill: ExternalSkill, max_chars: int = 48000) -> Dict[str, object]:
    text = skill.skill_md.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars]"
    helpers: List[str] = []
    for p in sorted(skill.skill_dir.rglob("*")):
        if p.is_file() and p != skill.skill_md and len(helpers) < 50:
            helpers.append(str(p.relative_to(skill.skill_dir)))
    return {
        "name": skill.name,
        "description": skill.description,
        "source": skill.source,
        "path": str(skill.skill_md),
        "truncated": truncated,
        "helper_files": helpers,
        "content": text,
    }
