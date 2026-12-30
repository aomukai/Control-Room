"""Progressive skill catalogue for Control Room agent turns.

Only each skill's name and short description go into the tool description;
the full instructions are returned by read_skill when the model asks for them.
"""

from dataclasses import dataclass
from pathlib import Path
import re


_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_FIELD = re.compile(r"^(name|description):\s*(.*?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str


def _load_skill(path):
    text = Path(path).read_text(encoding="utf-8")
    match = _FRONTMATTER.match(text)
    if not match:
        raise ValueError(f"Skill file has no frontmatter: {path}")
    fields = {key: value for key, value in _FIELD.findall(match.group(1))}
    name, description = fields.get("name", "").strip(), fields.get("description", "").strip()
    if not name or not description:
        raise ValueError(f"Skill file needs name and description: {path}")
    body = text[match.end():].strip()
    if not body:
        raise ValueError(f"Skill file has no instructions: {path}")
    return Skill(name, description, body)


class SkillCatalog:
    """A small catalogue of skills loaded lazily from markdown files."""

    def __init__(self, skills):
        self._skills = {}
        for skill in skills:
            if skill.name in self._skills:
                raise ValueError(f"Duplicate skill name: {skill.name}")
            self._skills[skill.name] = skill
        if not self._skills:
            raise ValueError("A skill catalogue needs at least one skill.")

    @classmethod
    def builtin(cls, *, rollover=False):
        paths = {"mind-memory": Path(__file__).with_name("omp_memory_skill.md")}
        paths["gramps"] = Path(__file__).with_name("gramps_skill.md")
        paths["mind-reading"] = Path(__file__).with_name("mind_reading_skill.md")
        paths["lantern-line"] = Path(__file__).with_name("lantern_line_skill.md")
        if rollover:
            paths["ripcord"] = Path(__file__).with_name("ripcord_skill.md")
        return cls(_load_skill(path) for path in paths.values())

    def catalogue(self):
        return [{"name": skill.name, "description": skill.description}
                for skill in self._skills.values()]

    def tool_description(self):
        entries = "; ".join(f"{skill.name} — {skill.description}"
                            for skill in self._skills.values())
        return ("Load the full instructions for a skill when its summary is relevant. "
                f"Available skills: {entries}. Pass only the skill name.")

    def read(self, name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A skill name is required.")
        skill = self._skills.get(name.strip())
        if skill is None:
            raise ValueError("Unknown skill.")
        return {"name": skill.name, "description": skill.description,
                "instructions": skill.instructions}
