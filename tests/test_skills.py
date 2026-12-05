"""Skill discovery (user/project/plugin), frontmatter, registry and the Skill tool."""

from __future__ import annotations

import json
from pathlib import Path

from metro.skills import SkillRegistry, parse_frontmatter
from metro.tools import ToolContext
from metro.tools.skill import SkillTool


def make_world(tmp_path: Path) -> tuple[Path, Path]:
    metro, cwd = tmp_path / "metro", tmp_path / "proj"
    (metro / "skills" / "mr-description").mkdir(parents=True)
    (metro / "skills" / "mr-description" / "SKILL.md").write_text(
        "---\nname: mr-description\ndescription: Draft MR descriptions in the approved style.\n"
        "argument-hint: <project> <mr-iid>\n---\n# MR descriptions\n\n"
        "Use $ARGUMENTS as the target.\n"
    )
    (metro / "skills" / "hidden").mkdir()
    (metro / "skills" / "hidden" / "SKILL.md").write_text(
        "---\nname: hidden\ndescription: not for the model.\ndisable-model-invocation: true\n---\nbody\n"
    )
    (metro / "skills" / "group" / "nested").mkdir(parents=True)
    (metro / "skills" / "group" / "nested" / "SKILL.md").write_text("---\nname: nested\n---\n# Nested\n")
    # another tool's project skills: planted where they used to be read, and found by nothing now
    (cwd / ".claude" / "skills" / "local").mkdir(parents=True)
    (cwd / ".claude" / "skills" / "local" / "SKILL.md").write_text("---\nname: local\n---\n# Local\n")
    (cwd / ".claude" / "skills" / "dup").mkdir()
    (cwd / ".claude" / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\n---\n# project\n")
    (metro / "skills" / "dup").mkdir()
    (metro / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\n---\n# user\n")
    # metro's own project dir: a skill of its own, and the clash winner over the user's
    (cwd / ".metro" / "skills" / "own").mkdir(parents=True)
    (cwd / ".metro" / "skills" / "own" / "SKILL.md").write_text("---\nname: own\n---\n# Own\n")
    (cwd / ".metro" / "skills" / "dup").mkdir()
    (cwd / ".metro" / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\n---\n# metro\n")
    plugin = tmp_path / "plugins" / "ocr" / "1.0.0" / "skills" / "review"
    plugin.mkdir(parents=True)
    (plugin / "SKILL.md").write_text("---\nname: review\ndescription: Run the OCR review.\n---\n# Review\n")
    plugin_off = tmp_path / "plugins" / "off" / "1.0.0" / "skills" / "x"
    plugin_off.mkdir(parents=True)
    (plugin_off / "SKILL.md").write_text("---\nname: x\n---\n# off\n")
    (metro / "plugins").mkdir()
    (metro / "plugins" / "installed_plugins.json").write_text(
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
    (metro / "settings.json").write_text(json.dumps({"enabledPlugins": {"ocr@market": True, "off@market": False}}))
    return metro, cwd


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
    """User skills, then the project's `.metro/skills` (the later source wins a name clash), plus the
    enabled plugins'. Another tool's `.claude/skills` is not a source (2026-12-05, the user): `local`
    lives only there and is not found, `dup`'s `.claude` body never shows."""
    metro, cwd = make_world(tmp_path)
    reg = SkillRegistry.discover(cwd, metro)
    names = [s.qualified_name for s in reg.all()]
    assert names == ["dup", "hidden", "mr-description", "nested", "ocr:review", "own"]
    assert reg.get("local") is None  # `.claude/skills` only: not read
    assert reg.get("dup").body == "# metro\n"  # .metro beats user; .claude is not in the race
    assert reg.get("own").source == "project" and reg.get("own").path == cwd / ".metro" / "skills" / "own" / "SKILL.md"
    assert reg.get("ocr:review").source == "plugin" and reg.get("ocr:review").plugin == "ocr"
    assert reg.get("off:x") is None  # plugin disabled in settings
    assert [n for n, _ in reg.model_listing()] == [
        "dup",
        "mr-description",
        "nested",
        "ocr:review",
        "own",
    ]
    assert reg.get("mr-description").argument_hint == "<project> <mr-iid>"
    assert reg.for_user("nested") is not None
    assert reg.for_model("hidden") is None and reg.for_user("hidden") is not None  # slash only


def test_load_substitutes_arguments_and_names_base_dir(tmp_path: Path) -> None:
    metro, cwd = make_world(tmp_path)
    reg = SkillRegistry.discover(cwd, metro)
    text = reg.load(reg.for_user("mr-description"), "pt-ngfw 123")
    base = f"Base directory for this skill: {metro / 'skills' / 'mr-description'}\n\n"
    assert text.startswith(base + "# MR descriptions")
    assert "Use pt-ngfw 123 as the target." in text and text.rstrip().endswith("pt-ngfw 123")
    assert reg.for_user("nope") is None


async def test_skill_tool(tmp_path: Path) -> None:
    metro, cwd = make_world(tmp_path)
    reg = SkillRegistry.discover(cwd, metro)
    ctx = ToolContext(root=cwd, write_roots=[cwd])
    ctx.skills = reg
    tool = SkillTool()
    out = await tool.run({"skill": "local"}, ctx)  # `.claude/skills` only: an unknown skill to metro
    assert out.is_error and "unknown skill: local" in out.content and "mr-description" in out.content
    out = await tool.run({"skill": "own"}, ctx)
    assert out.content.rstrip().endswith("# Own") and not out.is_error
    out = await tool.run({"skill": "ocr:review", "args": "x"}, ctx)
    assert "# Review" in out.content and "# Arguments\nx" in out.content
    out = await tool.run({"skill": "missing"}, ctx)
    assert out.is_error and "unknown skill: missing" in out.content and "mr-description" in out.content
    out = await tool.run({"skill": "hidden"}, ctx)  # `disable-model-invocation`: the model cannot load it
    assert out.is_error and "unknown skill: hidden" in out.content


def test_user_invocable_false_is_not_a_slash_command(tmp_path: Path) -> None:
    """`user-invocable: false` hides a skill from `/name` while the model may still load it."""
    metro, cwd = make_world(tmp_path)
    (metro / "skills" / "model-only").mkdir()
    (metro / "skills" / "model-only" / "SKILL.md").write_text("---\nname: model-only\nuser-invocable: false\n---\n# Model only\n")
    reg = SkillRegistry.discover(cwd, metro)
    assert reg.for_user("model-only") is None and reg.for_model("model-only") is not None
    assert [n for n, _ in reg.model_listing()].count("model-only") == 1


def test_discovery_survives_json_that_is_not_an_object(tmp_path: Path) -> None:
    """A `settings.json` or `installed_plugins.json` that is valid JSON of another shape is no
    plugins — never a crash out of `SkillRegistry.discover`, which `build_runtime` runs unguarded."""
    metro, cwd = make_world(tmp_path)
    (metro / "settings.json").write_text("[]")
    assert "ocr:review" not in SkillRegistry.discover(cwd, metro).all()  # the user and project skills still load
    (metro / "settings.json").write_text(json.dumps({"enabledPlugins": "all"}))
    assert "ocr:review" not in SkillRegistry.discover(cwd, metro).all()
    (metro / "settings.json").write_text(json.dumps({"enabledPlugins": {"ocr@market": True}}))
    for shape in ("null", "[1, 2]", json.dumps({"plugins": ["x"]}), json.dumps({"plugins": {"ocr@market": "nowhere"}})):
        (metro / "plugins" / "installed_plugins.json").write_text(shape)
        assert "ocr:review" not in SkillRegistry.discover(cwd, metro).all()
    assert len(SkillRegistry.discover(cwd, metro).all()) == 5  # nothing was lost of the plain skills (.claude's were never among them)
