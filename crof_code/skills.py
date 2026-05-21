"""Skills: model-invokable capabilities defined by a markdown file with frontmatter.

Layout (either form works):
    <root>/<name>.md
    <root>/<name>/SKILL.md

Discovered roots, in precedence order (later overrides earlier):
    global:   ~/.claude/skills/, ~/.agents/skills/, ~/.crof/skills/
    project:  <cwd>/.claude/skills/, <cwd>/.agents/skills/, <cwd>/.crof/skills/

Project always overrides global; within a scope, crof's own dir wins on name collision.

Frontmatter (subset of YAML — flat 'key: value' pairs only):
    ---
    name: my-skill
    description: One-line summary that tells the model when to invoke this skill.
    ---

The body below the frontmatter is the instructions returned when the skill is invoked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from crof_code.config import CONFIG_DIR

GLOBAL_SKILLS_DIR = CONFIG_DIR / "skills"
PROJECT_SKILLS_REL = Path(".crof") / "skills"

# Per-scope root lists in precedence order (later entries override earlier ones).
def _global_roots() -> list[tuple[Path, str]]:
    return [
        (Path.home() / ".claude" / "skills", "claude"),
        (Path.home() / ".agents" / "skills", "agents"),
        (GLOBAL_SKILLS_DIR, "crof"),
    ]


def _project_roots(cwd: Path) -> list[tuple[Path, str]]:
    return [
        (cwd / ".claude" / "skills", "claude"),
        (cwd / ".agents" / "skills", "agents"),
        (cwd / PROJECT_SKILLS_REL, "crof"),
    ]

SKILL_TEMPLATE = """---
name: {name}
description: <one-line summary: what this skill does and when to use it>
---

# {name}

When this skill is invoked, follow these instructions:

1. ...
2. ...
3. ...

## Notes
- Replace this content with the actual instructions.
"""


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path
    frontmatter: dict = field(default_factory=dict)
    scope: str = "global"  # "global" or "project"
    source: str = "crof"   # "crof", "claude", or "agents"


# ---------- parsing ----------

def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Parse '---'-delimited frontmatter.

    Supports flat top-level `key: value` pairs plus YAML block scalars
    (`key: |` and `key: >`, with optional chomping `+`/`-`). For our display
    purposes both fold continuation lines into a single space-joined string.
    Nested mappings and unindented list values (`key:\\n  - item`) are skipped.
    """
    if not text.startswith("---"):
        return {}, text
    rest = text[3:]
    end = rest.find("\n---")
    if end < 0:
        return {}, text
    fm_block = rest[:end]
    body = rest[end + 4:].lstrip("\r\n")

    fm: dict = {}
    lines = fm_block.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        # Only top-level keys (no leading whitespace).
        if raw[:1] in (" ", "\t") or ":" not in raw:
            i += 1
            continue
        key, _, val = raw.partition(":")
        key = key.strip()
        val = val.strip()

        # Block scalar: `|`, `>`, with optional `+`/`-` chomping indicator.
        if val and val.rstrip("+-") in ("|", ">"):
            collected: list[str] = []
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                if nxt[:1] not in (" ", "\t"):
                    break
                collected.append(nxt.strip())
                j += 1
            fm[key] = " ".join(collected).strip()
            i = j
            continue

        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        fm[key] = val
        i += 1
    return fm, body


def _load_skill_file(path: Path, fallback_name: Optional[str], scope: str, source: str) -> Optional[Skill]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    fm, body = parse_frontmatter(text)
    name = fm.get("name") or fallback_name or path.stem
    if not name:
        return None
    return Skill(
        name=name,
        description=fm.get("description", "").strip(),
        body=body.strip(),
        path=path,
        frontmatter=fm,
        scope=scope,
        source=source,
    )


def _load_root(out: dict[str, Skill], root: Path, scope: str, source: str) -> None:
    if not root.exists() or not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        skill: Optional[Skill] = None
        if entry.is_file() and entry.suffix.lower() == ".md":
            skill = _load_skill_file(entry, fallback_name=entry.stem, scope=scope, source=source)
        elif entry.is_dir():
            skill_md = entry / "SKILL.md"
            if skill_md.exists():
                skill = _load_skill_file(skill_md, fallback_name=entry.name, scope=scope, source=source)
        if skill:
            out[skill.name] = skill  # last write wins → dedupe by name


# ---------- discovery ----------

def discover_skills(cwd: Optional[Path] = None) -> dict[str, Skill]:
    """Return {name: Skill}, deduped by name.

    Precedence (later overrides earlier):
      global  claude → agent → crof
      project claude → agent → crof
    """
    skills: dict[str, Skill] = {}
    for root, source in _global_roots():
        _load_root(skills, root, "global", source)
    if cwd is not None:
        for root, source in _project_roots(cwd):
            _load_root(skills, root, "project", source)
    return skills


# ---------- scaffold ----------

def scaffold_skill(name: str, where: str, cwd: Optional[Path] = None) -> Path:
    """Create a new skill directory + SKILL.md. `where` is 'global' or 'project'."""
    if where == "project":
        if cwd is None:
            cwd = Path.cwd()
        root = cwd / PROJECT_SKILLS_REL
    else:
        root = GLOBAL_SKILLS_DIR
    root.mkdir(parents=True, exist_ok=True)
    skill_dir = root / name
    skill_dir.mkdir(exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        skill_md.write_text(SKILL_TEMPLATE.format(name=name))
    return skill_md


# ---------- model integration ----------

def system_prompt_section(skills: dict[str, Skill]) -> str:
    if not skills:
        return ""
    lines = ["\n## Available skills",
             "Call the `skill` tool with a skill's `name` to load its instructions, then follow them.\n"]
    for name in sorted(skills.keys()):
        s = skills[name]
        desc = s.description or "(no description)"
        lines.append(f"- **{name}**: {desc}")
    return "\n".join(lines)


def tool_schema(skills: dict[str, Skill]) -> list[dict]:
    """Return the `skill` tool schema if any skills are loaded, else []."""
    if not skills:
        return []
    return [{
        "name": "skill",
        "description": (
            "Load the detailed instructions for one of the available skills. "
            "Call this when the user's request matches a skill's description, "
            "then follow the instructions in the returned text."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "enum": sorted(skills.keys()),
                    "description": "The skill name to invoke.",
                },
            },
            "required": ["name"],
        },
    }]


def render_skill(skill: Skill) -> str:
    """Format a skill's instructions for return to the model."""
    return (
        f"# Skill: {skill.name}\n"
        f"{skill.description}\n\n"
        f"---\n\n"
        f"{skill.body}"
    )
