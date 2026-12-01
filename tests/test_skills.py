"""Skill discovery (user/project/plugin), frontmatter, registry and the Skill tool."""

from __future__ import annotations

import json
from pathlib import Path

from metro.skills import SkillRegistry, parse_frontmatter
from metro.tools import ToolContext
from metro.tools.skill import SkillTool


def make_world(tmp_path: Path) -> tuple[Path, Path]:
    claude, cwd = tmp_path / "claude", tmp_path / "proj"
    (claude / "skills" / "mr-description").mkdir(parents=True)
    (claude / "skills" / "mr-description" / "SKILL.md").write_text(
        "---\nname: mr-description\ndescription: Draft MR descriptions in the approved style.\n"
        "argument-hint: <project> <mr-iid>\n---\n# MR descriptions\n\n"
        "Use $ARGUMENTS as the target.\n"
    )
    (claude / "skills" / "hidden").mkdir()
    (claude / "skills" / "hidden" / "SKILL.md").write_text(
        "---\nname: hidden\ndescription: not for the model.\ndisable-model-invocation: true\n---\nbody\n"
    )
    (claude / "skills" / "group" / "nested").mkdir(parents=True)
    (claude / "skills" / "group" / "nested" / "SKILL.md").write_text("---\nname: nested\n---\n# Nested\n")
    (cwd / ".claude" / "skills" / "local").mkdir(parents=True)
    (cwd / ".claude" / "skills" / "local" / "SKILL.md").write_text("---\nname: local\n---\n# Local\n")
    (cwd / ".claude" / "skills" / "dup").mkdir()
    (cwd / ".claude" / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\n---\n# project\n")
    (claude / "skills" / "dup").mkdir()
    (claude / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\n---\n# user\n")
    plugin = tmp_path / "plugins" / "ocr" / "1.0.0" / "skills" / "review"
    plugin.mkdir(parents=True)
    (plugin / "SKILL.md").write_text("---\nname: review\ndescription: Run the OCR review.\n---\n# Review\n")
    plugin_off = tmp_path / "plugins" / "off" / "1.0.0" / "skills" / "x"
    plugin_off.mkdir(parents=True)
    (plugin_off / "SKILL.md").write_text("---\nname: x\n---\n# off\n")
    (claude / "plugins").mkdir()
    (claude / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 1,
                "plugins": {
                    "ocr@market": [
                        {
                            "scope": "user",
                            "installPath": str(tmp_path / "plugins" / "ocr" / "1.0.0"),
                        }
                    ],
                    "off@market": [
                        {
                            "scope": "user",
                            "installPath": str(tmp_path / "plugins" / "off" / "1.0.0"),
                        }
                    ],
                },
            }
        )
    )
    (claude / "settings.json").write_text(json.dumps({"enabledPlugins": {"ocr@market": True, "off@market": False}}))
    return claude, cwd


def test_frontmatter_parser() -> None:
    meta, body = parse_frontmatter("---\nname: a\nflag: true\ncount: 3\nlist:\n  - x\n  - 'y'\ntext: >\n  folded\n  text\n---\nbody\n")
    assert meta == {
        "name": "a",
        "flag": True,
        "count": 3,
        "list": ["x", "y"],
        "text": "folded text",
    }
    assert body == "body\n"
    assert parse_frontmatter("no frontmatter\n") == ({}, "no frontmatter\n")
    assert parse_frontmatter("---\nunclosed: yes\n") == ({}, "---\nunclosed: yes\n")


def test_discovery_sources_precedence_and_plugins(tmp_path: Path) -> None:
    claude, cwd = make_world(tmp_path)
    reg = SkillRegistry.discover(cwd, claude)
    names = [s.qualified_name for s in reg.all()]
    assert names == ["dup", "hidden", "local", "mr-description", "nested", "ocr:review"]
    assert reg.get("dup").body == "# project\n"  # project wins over user
    assert reg.get("ocr:review").source == "plugin" and reg.get("ocr:review").plugin == "ocr"
    assert reg.get("off:x") is None  # plugin disabled in settings
    assert [n for n, _ in reg.model_listing()] == [
        "dup",
        "local",
        "mr-description",
        "nested",
        "ocr:review",
    ]
    assert reg.get("mr-description").argument_hint == "<project> <mr-iid>"
    assert reg.for_user("nested") is not None
    assert reg.for_model("hidden") is None and reg.for_user("hidden") is not None  # slash only


def test_load_substitutes_arguments_and_names_base_dir(tmp_path: Path) -> None:
    claude, cwd = make_world(tmp_path)
    reg = SkillRegistry.discover(cwd, claude)
    text = reg.load(reg.for_user("mr-description"), "pt-ngfw 123")
    base = f"Base directory for this skill: {claude / 'skills' / 'mr-description'}\n\n"
    assert text.startswith(base + "# MR descriptions")
    assert "Use pt-ngfw 123 as the target." in text and text.rstrip().endswith("pt-ngfw 123")
    assert reg.for_user("nope") is None


async def test_skill_tool(tmp_path: Path) -> None:
    claude, cwd = make_world(tmp_path)
    reg = SkillRegistry.discover(cwd, claude)
    ctx = ToolContext(root=cwd, write_roots=[cwd])
    ctx.skills = reg
    tool = SkillTool()
    out = await tool.run({"skill": "local"}, ctx)
    assert out.content.rstrip().endswith("# Local") and not out.is_error
    out = await tool.run({"skill": "ocr:review", "args": "x"}, ctx)
    assert "# Review" in out.content and "# Arguments\nx" in out.content
    out = await tool.run({"skill": "missing"}, ctx)
    assert out.is_error and "unknown skill: missing" in out.content and "mr-description" in out.content
    out = await tool.run({"skill": "hidden"}, ctx)  # `disable-model-invocation`: the model cannot load it
    assert out.is_error and "unknown skill: hidden" in out.content


def test_user_invocable_false_is_not_a_slash_command(tmp_path: Path) -> None:
    """`user-invocable: false` hides a skill from `/name` while the model may still load it."""
    claude, cwd = make_world(tmp_path)
    (claude / "skills" / "model-only").mkdir()
    (claude / "skills" / "model-only" / "SKILL.md").write_text("---\nname: model-only\nuser-invocable: false\n---\n# Model only\n")
    reg = SkillRegistry.discover(cwd, claude)
    assert reg.for_user("model-only") is None and reg.for_model("model-only") is not None
    assert [n for n, _ in reg.model_listing()].count("model-only") == 1
