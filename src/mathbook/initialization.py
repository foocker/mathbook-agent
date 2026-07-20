from __future__ import annotations

import json
from pathlib import Path

from .models import ProjectConfig
from .runner import run_agent
from .source_routing import native_companion, source_entries


PROMPT_PATH = Path("blueprint/initialization-prompt.md")
PLAN_PATH = Path("blueprint/source-plan.json")


def is_directory_instruction(config: ProjectConfig, instruction: str) -> bool:
    """Return whether interactive input is an existing directory path.

    A directory is never a useful free-form book brief.  This catches the
    common mistake of pasting the already-selected experiment path at the
    Studio prompt while leaving ordinary prose untouched.
    """
    value = instruction.strip().strip('"').strip("'").strip()
    if value.startswith("@"):
        value = value[1:].strip().strip('"').strip("'").strip()
    if not value:
        return False
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        return candidate.resolve().is_dir()
    except OSError:
        return False


def _source_rows(config: ProjectConfig) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for path, source_id in source_entries(config):
        companion = native_companion(config, path) if path.suffix.lower() == ".pdf" else None
        rows[source_id] = {
            "path": path.relative_to(config.root).as_posix(),
            "include_in_kb": companion is None,
            "include_for_style": False,
            "uses": ["companion-pdf"] if companion else [],
            "instruction": (
                f"Use as the layout/image companion for {companion[1]}; do not OCR, repair, or build a duplicate content KB."
                if companion else ""
            ),
        }
    return rows


def load_source_plan(root: Path) -> dict:
    path = root / PLAN_PATH
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def source_policy(root: Path, source_id: str) -> dict:
    sources = load_source_plan(root).get("sources", {})
    value = sources.get(source_id, {}) if isinstance(sources, dict) else {}
    return value if isinstance(value, dict) else {}


def write_initialization_prompt(root: Path, instruction: str) -> Path:
    path = root / PROMPT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Book Initialization Instruction\n\n"
        "This is the user's project-specific instruction. It may define any source roles, "
        "style references, content priorities, ratios, chapter mappings, reader level, or "
        "other constraints. The workflow engine must not reinterpret it as a universal rule.\n\n"
        "## User Instruction\n\n"
        f"{instruction.strip()}\n",
        encoding="utf-8",
    )
    return path


def _scaffold_plan(config: ProjectConfig, instruction: str) -> Path:
    path = config.root / PLAN_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_source_plan(config.root)
    sources = _source_rows(config)
    old_sources = existing.get("sources", {}) if isinstance(existing.get("sources", {}), dict) else {}
    for source_id, value in old_sources.items():
        if source_id in sources and isinstance(value, dict):
            sources[source_id].update(value)
    payload = {
        "version": 1,
        "instruction": instruction.strip(),
        "sources": sources,
        "constraints": existing.get("constraints", []),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _validate_plan(config: ProjectConfig) -> dict:
    payload = load_source_plan(config.root)
    sources = payload.get("sources")
    if not isinstance(sources, dict):
        raise ValueError("blueprint/source-plan.json must contain a sources object")
    missing = [source_id for source_id in config.source_ids if source_id not in sources]
    if missing:
        raise ValueError("source plan is missing registered sources: " + ", ".join(missing))
    for source_id, value in sources.items():
        if not isinstance(value, dict):
            raise ValueError(f"source plan entry must be an object: {source_id}")
        if not isinstance(value.get("include_in_kb", True), bool):
            raise ValueError(f"include_in_kb must be boolean: {source_id}")
        if not isinstance(value.get("include_for_style", False), bool):
            raise ValueError(f"include_for_style must be boolean: {source_id}")
    return payload


def configure_source_plan(
    config: ProjectConfig,
    instruction: str,
    *,
    added_source_id: str = "",
) -> Path:
    """Let Codex translate a free user brief into a minimal routing plan."""
    if added_source_id:
        instruction_path = config.root / "sources" / "additions" / f"{added_source_id}-instruction.md"
        instruction_path.parent.mkdir(parents=True, exist_ok=True)
        instruction_path.write_text(f"# Added Source Instruction\n\n{instruction.strip()}\n", encoding="utf-8")
        existing_instruction = str(load_source_plan(config.root).get("instruction", ""))
        plan = _scaffold_plan(config, existing_instruction)
        prompt_instruction_path = instruction_path.relative_to(config.root).as_posix()
    else:
        prompt_instruction_path = PROMPT_PATH.as_posix()
        write_initialization_prompt(config.root, instruction)
        plan = _scaffold_plan(config, instruction)
    command = config.agent.command.strip()
    if command:
        scope = (
            f"Update only the entry for `{added_source_id}` and global constraints that directly "
            "describe that addition. Do not change chapters, the approved outline, or other source entries."
            if added_source_id else
            "Configure all registered sources. Do not create chapters or approve any human gate."
        )
        prompt = f"""You are configuring a generic mathematical-book project.

Read `{prompt_instruction_path}` and the registered source paths in `book.toml`.
{scope}

Write `{PLAN_PATH.as_posix()}` as valid UTF-8 JSON with this minimal shape:
{{
  "version": 1,
  "instruction": "the user's instruction without converting it into universal policy",
  "sources": {{
    "source-id": {{
      "path": "registered path",
      "include_in_kb": true,
      "include_for_style": false,
      "uses": ["free-form role labels"],
      "instruction": "free-form source-specific guidance"
    }}
  }},
  "constraints": ["free-form project-specific constraints"]
}}

Only `include_in_kb` and `include_for_style` have engine semantics. Ratios, priorities,
chapter mappings, and all other policies remain free-form project constraints. Never
invent a ratio. Honor explicit duplicate/companion roles: when the user's instruction
says a PDF duplicates a native Markdown/TeX source and should not create a duplicate KB,
set that PDF's `include_in_kb` to false. A PDF used only for layout, figures, page lookup,
or verification does not need `include_for_style`. Never rewrite existing KB indexes,
chapters, or approved blueprints.
"""
        run_agent(config, prompt, "source-plan")
    _validate_plan(config)
    return plan
