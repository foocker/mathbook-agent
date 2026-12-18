from __future__ import annotations

import json
import tomllib
from pathlib import Path

from .models import AgentConfig, BiographyConfig, ExperienceConfig, PageBudgetConfig, ProjectConfig, SkillConfig


CONFIG_NAME = "book.toml"

DEFAULT_EDITORIAL_FEATURES: dict[str, bool] = {
    "stories": True,
    "quotations": True,
    "web_artwork_search": True,
}


DEFAULT_SKILLS: dict[str, SkillConfig] = {
    "ocr_extract": SkillConfig(adapter="bundled", tool="tools/ppocrvl1.6_api.py", required=True),
    "kb": SkillConfig(adapter="bundled", skill="kb-retriever", required=True),
    "artwork_search": SkillConfig(adapter="bundled", tool="tools/artwork_search.py"),
    "style": SkillConfig(adapter="bundled", skill="style-extractor"),
    "math_figures": SkillConfig(adapter="bundled", skill="opentikz"),
    "decorative_images": SkillConfig(adapter="bundled", skill="gpt-image-2", enabled=True),
    "ocr_repair": SkillConfig(adapter="bundled", tool="tools/ocr_repair_agent.py", required=True),
    "biographies": SkillConfig(adapter="bundled", skill="math-biographies"),
}


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _require_bool(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{path} must be a TOML boolean")
    return value


def write_config(config: ProjectConfig) -> Path:
    path = config.root / CONFIG_NAME
    chapter_count = "" if config.chapter_count is None else f"chapter_count = {config.chapter_count}\n"
    modules = config.modules or {
        "book_template": True,
        "source_integrity": True,
        "chapter_wiring": True,
        "claims": True,
        "figures": True,
        "tex_lint": True,
        "consistency": True,
        "biography": False,
        "afterword": False,
        "qr": False,
        "cover": False,
    }
    module_lines = "\n".join(f"{key} = {'true' if value else 'false'}" for key, value in sorted(modules.items()))
    calibration = ", ".join(_quote(value) for value in config.calibration_chapters)
    optional_review = ", ".join(_quote(value) for value in config.optional_review_chapters)
    source_paths = config.source_paths or ((config.source_path,) if config.source_path else ())
    source_paths_line = ", ".join(_quote(value) for value in source_paths)
    source_ids = config.source_ids or tuple(Path(value).stem for value in source_paths)
    source_ids_line = ", ".join(_quote(value) for value in source_ids)
    added_source_ids_line = ", ".join(_quote(value) for value in config.added_source_ids)
    outline_roles = ", ".join(_quote(value) for value in config.outline_roles)
    chapter_roles = ", ".join(_quote(value) for value in config.chapter_roles)
    source_review_roles = ", ".join(_quote(value) for value in config.source_review_roles)
    afterword_roles = ", ".join(_quote(value) for value in config.afterword_roles)
    cover_roles = ", ".join(_quote(value) for value in config.cover_roles)
    consistency_roles = ", ".join(_quote(value) for value in config.consistency_roles)
    biography_roles = ", ".join(_quote(value) for value in config.biography_roles)
    biographies = config.biographies
    editorial_features = config.editorial_features or DEFAULT_EDITORIAL_FEATURES
    editorial_lines = "\n".join(
        f"{key} = {'true' if value else 'false'}" for key, value in sorted(editorial_features.items())
    )
    skills = dict(DEFAULT_SKILLS)
    skills.update(config.skills)
    skill_blocks: list[str] = []
    for capability, spec in sorted(skills.items()):
        lines = [f"[skills.{capability}]", f"adapter = {_quote(spec.adapter)}"]
        if spec.skill:
            lines.append(f"skill = {_quote(spec.skill)}")
        if spec.tool:
            lines.append(f"tool = {_quote(spec.tool)}")
        if spec.command:
            lines.append(f"command = {_quote(spec.command)}")
        lines.extend([
            f"enabled = {'true' if spec.enabled else 'false'}",
            f"required = {'true' if spec.required else 'false'}",
        ])
        skill_blocks.append("\n".join(lines))
    workspace_root = config.skill_workspace_root
    agent = config.agent
    text = f"""schema_version = 1
title = {_quote(config.title)}
template = {_quote(config.template)}
source_path = {_quote(config.source_path)}
source_kind = {_quote(config.source_kind)}
source_paths = [{source_paths_line}]
source_ids = [{source_ids_line}]
added_source_ids = [{added_source_ids_line}]
{chapter_count}
[workflow]
calibration_chapters = [{calibration}]
optional_review_chapters = [{optional_review}]
outline_roles = [{outline_roles}]
chapter_roles = [{chapter_roles}]
source_review_roles = [{source_review_roles}]
afterword_roles = [{afterword_roles}]
cover_roles = [{cover_roles}]
consistency_roles = [{consistency_roles}]
biography_roles = [{biography_roles}]

[project_setup]
confirmed = {'true' if config.project_setup_complete else 'false'}

[editorial]
{editorial_lines}

[skill_runtime]
workspace_root = {_quote(workspace_root)}

[agent]
command = {_quote(agent.command)}
timeout_seconds = {agent.timeout_seconds}

[delivery.page_budget]
minimum = {config.page_budget.minimum}
target_min = {config.page_budget.target_min}
target_max = {config.page_budget.target_max}
soft_max = {config.page_budget.soft_max}

[experience]
mode = {_quote(config.experience.mode)}
store = {_quote(config.experience.store)}
max_patterns = {config.experience.max_patterns}

[biographies]
target_count = {biographies.target_count}
min_length = {biographies.min_length}
max_length = {biographies.max_length}
length_unit = {_quote(biographies.length_unit)}
environment = {_quote(biographies.environment)}
title_template = {_quote(biographies.title_template)}
placement_rules = {_quote(biographies.placement_rules)}
require_sources = {'true' if biographies.require_sources else 'false'}
human_review = {'true' if biographies.human_review else 'false'}

[modules]
{module_lines}

{chr(10).join(skill_blocks)}
"""
    path.write_text(text, encoding="utf-8")
    return path


def _from_toml(root: Path, payload: dict) -> ProjectConfig:
    workflow = payload.get("workflow", {})
    project_setup = payload.get("project_setup", {})
    editorial = payload.get("editorial", {})
    modules = payload.get("modules", {})
    raw_skills = payload.get("skills", {})
    skills = dict(DEFAULT_SKILLS)
    for capability, value in raw_skills.items():
        if not isinstance(value, dict):
            continue
        default = skills.get(str(capability), SkillConfig())
        skills[str(capability)] = SkillConfig(
            adapter=str(value.get("adapter", default.adapter)),
            skill=str(value.get("skill", default.skill)),
            tool=str(value.get("tool", default.tool)),
            enabled=_require_bool(value.get("enabled", default.enabled), f"skills.{capability}.enabled"),
            required=_require_bool(value.get("required", default.required), f"skills.{capability}.required"),
            command=str(value.get("command", default.command)),
        )
    runtime = payload.get("skill_runtime", {})
    agent = payload.get("agent", {})
    delivery = payload.get("delivery", {})
    raw_page_budget = delivery.get("page_budget", {})
    page_budget = PageBudgetConfig(
        minimum=int(raw_page_budget.get("minimum", 0)),
        target_min=int(raw_page_budget.get("target_min", raw_page_budget.get("minimum", 0))),
        target_max=int(raw_page_budget.get("target_max", 0)),
        soft_max=int(raw_page_budget.get("soft_max", 0)),
    )
    raw_experience = payload.get("experience", {})
    experience = ExperienceConfig(
        mode=str(raw_experience.get("mode", "auto")),
        store=str(raw_experience.get("store", "")),
        max_patterns=max(1, int(raw_experience.get("max_patterns", 8))),
    )
    raw_biographies = payload.get("biographies", {})
    biographies = BiographyConfig(
        target_count=max(0, int(raw_biographies.get("target_count", 0))),
        min_length=max(1, int(raw_biographies.get("min_length", 180))),
        max_length=max(1, int(raw_biographies.get("max_length", 320))),
        length_unit=str(raw_biographies.get("length_unit", "characters")),
        environment=str(raw_biographies.get("environment", "")),
        title_template=str(raw_biographies.get("title_template", "")),
        placement_rules=str(raw_biographies.get("placement_rules", "")),
        require_sources=_require_bool(raw_biographies.get("require_sources", True), "biographies.require_sources"),
        human_review=_require_bool(raw_biographies.get("human_review", True), "biographies.human_review"),
    )
    return ProjectConfig(
        root=root,
        title=str(payload.get("title", root.name)),
        template=str(payload.get("template", "elegantbook")),
        project_setup_complete=_require_bool(project_setup.get("confirmed", True), "project_setup.confirmed"),
        editorial_features={
            key: _require_bool(editorial.get(key, default), f"editorial.{key}")
            for key, default in DEFAULT_EDITORIAL_FEATURES.items()
        } | {
            str(key): _require_bool(value, f"editorial.{key}")
            for key, value in editorial.items()
            if key not in DEFAULT_EDITORIAL_FEATURES
        },
        source_path=str(payload.get("source_path", "")),
        source_kind=str(payload.get("source_kind", "unknown")),
        source_paths=tuple(str(value) for value in payload.get("source_paths", []) if str(value)) or ((str(payload.get("source_path", "")),) if payload.get("source_path") else ()),
        source_ids=tuple(str(value) for value in payload.get("source_ids", []) if str(value)),
        added_source_ids=tuple(str(value) for value in payload.get("added_source_ids", payload.get("supplemental_source_ids", [])) if str(value)),
        chapter_count=int(payload["chapter_count"]) if payload.get("chapter_count") is not None else None,
        calibration_chapters=tuple(str(value).zfill(2) for value in workflow.get("calibration_chapters", ["01"])),
        optional_review_chapters=tuple(str(value).zfill(2) for value in workflow.get("optional_review_chapters", ["02"])),
        outline_roles=tuple(str(value) for value in workflow.get("outline_roles", ["outline-planner", "pedagogy-critic", "style-editor", "figure-planner"])),
        chapter_roles=tuple(str(value) for value in workflow.get("chapter_roles", ["writer", "claim-reviewer", "pedagogy-critic", "style-editor", "figure-planner"])),
        source_review_roles=tuple(str(value) for value in workflow.get("source_review_roles", ["source-reviewer"])),
        afterword_roles=tuple(str(value) for value in workflow.get("afterword_roles", ["afterword-writer", "style-editor"])),
        cover_roles=tuple(str(value) for value in workflow.get("cover_roles", ["cover-designer", "style-editor"])),
        consistency_roles=tuple(str(value) for value in workflow.get("consistency_roles", ["book-editor", "style-editor"])),
        biography_roles=tuple(str(value) for value in workflow.get("biography_roles", ["historian", "claim-reviewer"])),
        modules={str(key): _require_bool(value, f"modules.{key}") for key, value in modules.items()},
        skills=skills,
        skill_workspace_root=str(runtime.get("workspace_root", "")),
        page_budget=page_budget,
        experience=experience,
        biographies=biographies,
        agent=AgentConfig(
            command=str(agent.get("command", "")),
            timeout_seconds=int(agent.get("timeout_seconds", 1800)),
        ),
    )


def detect_legacy_config(root: Path) -> ProjectConfig | None:
    legacy = root / "producer.config.json"
    if not legacy.exists():
        return None
    payload = json.loads(legacy.read_text(encoding="utf-8"))
    source_candidates = sorted((root / "sources" / "native-tex").glob("*"))
    source_kind = "native_tex"
    if not source_candidates:
        source_candidates = sorted((root / "sources" / "native-md").glob("*"))
        source_kind = "native_md"
    if not source_candidates:
        source_candidates = sorted((root / "sources" / "raw-pdf").glob("*"))
        source_kind = "pdf"
    source_path = source_candidates[0].relative_to(root).as_posix() if source_candidates else ""
    configured_source_id = str(payload.get("source_id", "")).strip()
    if not configured_source_id and payload.get("primary_kb_units"):
        kb_name = Path(str(payload["primary_kb_units"])).name
        configured_source_id = kb_name.removesuffix(".units.jsonl")
    source_id = configured_source_id or (Path(source_path).stem if source_path else "")
    return ProjectConfig(
        root=root,
        title=str(payload.get("book_title", root.name)),
        source_path=source_path,
        source_kind=source_kind,
        source_paths=(source_path,) if source_path else (),
        source_ids=(source_id,) if source_id else (),
        skills=dict(DEFAULT_SKILLS),
    )


def load_config(root: Path) -> ProjectConfig:
    root = root.resolve()
    path = root / CONFIG_NAME
    if path.exists():
        with path.open("rb") as handle:
            return _from_toml(root, tomllib.load(handle))
    legacy = detect_legacy_config(root)
    if legacy:
        return legacy
    raise FileNotFoundError(f"No {CONFIG_NAME} or producer.config.json found under {root}")
