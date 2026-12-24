"""Progressive SKILL.md loader and slash-command prompt template expander (Pi-inspired)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pkm_agent.mcp_server.indexer import parse_frontmatter
from pkm_agent.models import ToolSpec


@dataclass(slots=True)
class SkillInfo:
    name: str
    description: str
    triggers: list[str]
    path: Path


@dataclass(slots=True)
class PromptTemplate:
    name: str
    description: str
    body: str
    path: Path


class SkillLoader:
    """Discovers skills/*/SKILL.md, renders a tiny catalog prompt, and loads full instructions on demand."""

    def __init__(self, skills_dir: Path | None = None) -> None:
        self.skills_dir = skills_dir.resolve() if skills_dir else None
        self._skills: dict[str, SkillInfo] = {}
        self.reload()

    def reload(self) -> int:
        self._skills.clear()
        if not self.skills_dir or not self.skills_dir.is_dir():
            return 0
        for skill_md in sorted(self.skills_dir.glob("*/SKILL.md")):
            raw = skill_md.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw, fallback_title=skill_md.parent.name)
            name = str(meta.get("name") or skill_md.parent.name).strip()
            desc = str(meta.get("description") or "").strip()
            triggers = meta.get("triggers") or []
            if isinstance(triggers, str):
                triggers = [triggers]
            self._skills[name] = SkillInfo(
                name=name,
                description=desc,
                triggers=[str(t) for t in triggers],
                path=skill_md,
            )
        return len(self._skills)

    def list_skills(self) -> list[SkillInfo]:
        return list(self._skills.values())

    def get_tool_spec(self) -> ToolSpec:
        names = list(self._skills.keys())
        return ToolSpec(
            name="load_skill",
            description="按需加载指定领域的 SKILL.md 完整操作规范（渐进式披露，避免污染初始上下文）。",
            input_schema={
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "enum": names,
                        "description": f"要加载的技能名称，可选：{', '.join(names)}",
                    }
                },
                "required": ["skill_name"],
            },
            server_name="local",
        )

    def build_catalog_prompt(self) -> str:
        if not self._skills:
            return ""
        lines = ["\n可用按需技能（遇到匹配任务时先调用 `load_skill` 读取完整规范）："]
        for info in self._skills.values():
            trig = f"（触发词：{', '.join(info.triggers[:5])}）" if info.triggers else ""
            lines.append(f"- `{info.name}`: {info.description}{trig}")
        return "\n".join(lines)

    def load_skill(self, skill_name: str) -> tuple[str, bool]:
        info = self._skills.get(skill_name.strip())
        if info is None:
            avail = ", ".join(self._skills.keys()) or "(none)"
            return f"Skill '{skill_name}' not found. Available skills: {avail}", True
        raw = info.path.read_text(encoding="utf-8", errors="replace")
        _, body = parse_frontmatter(raw, fallback_title=info.name)
        return body.strip(), False


class PromptTemplateLoader:
    """Loads prompts/*.md slash command templates and expands `/cmd args` user inputs."""

    def __init__(self, prompts_dir: Path | None = None) -> None:
        self.prompts_dir = prompts_dir.resolve() if prompts_dir else None
        self._templates: dict[str, PromptTemplate] = {}
        self.reload()

    def reload(self) -> int:
        self._templates.clear()
        if not self.prompts_dir or not self.prompts_dir.is_dir():
            return 0
        for md_file in sorted(self.prompts_dir.glob("*.md")):
            raw = md_file.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw, fallback_title=md_file.stem)
            name = str(meta.get("name") or md_file.stem).strip().lstrip("/")
            desc = str(meta.get("description") or "").strip()
            self._templates[name] = PromptTemplate(
                name=name,
                description=desc,
                body=body.strip(),
                path=md_file,
            )
        return len(self._templates)

    def list_templates(self) -> list[dict[str, str]]:
        return [{"name": f"/{t.name}", "description": t.description} for t in self._templates.values()]

    def expand(self, user_input: str) -> tuple[str, str | None]:
        """If user_input starts with `/template_name`, return (expanded_prompt, template_name)."""
        text = user_input.strip()
        if not text.startswith("/"):
            return user_input, None
        parts = text[1:].split(maxsplit=1)
        cmd = parts[0].strip()
        args = parts[1].strip() if len(parts) > 1 else "全部相关内容"
        tpl = self._templates.get(cmd)
        if tpl is None:
            return user_input, None
        expanded = tpl.body.replace("{{args}}", args)
        return expanded, tpl.name


def default_repo_dir(subdir: str) -> Path | None:
    """Locate bundled skills/ or prompts/ directory relative to CWD, frozen bundle, repo root, or sys.prefix share dir."""
    import sys

    from pkm_agent._packaging import frozen_bundle_dir, is_frozen

    candidates: list[Path] = [Path.cwd() / subdir]
    bundle_dir = frozen_bundle_dir()
    if bundle_dir is not None:
        candidates.append(bundle_dir / subdir)
    if is_frozen():
        candidates.append(Path(sys.executable).resolve().parent / subdir)
    candidates.extend(
        [
            Path(__file__).resolve().parents[3] / subdir,
            Path(sys.prefix) / "share" / "pkm-agent" / subdir,
        ]
    )
    for p in candidates:
        if p.is_dir():
            return p
    return None
