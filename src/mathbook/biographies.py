from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path

from .gates import gate_status
from .models import BiographyConfig, ProjectConfig, SkillConfig


PLAN_PATH = Path("blueprint/biography-plan.json")
LEDGER_PATH = Path("logs/biography-ledger.json")
MARKER_RE = re.compile(r"^\s*%\s*MATHBOOK_BIOGRAPHY:\s*([a-z0-9][a-z0-9-]*)\s*$", re.MULTILINE)


def _read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def load_biography_plan(root: Path) -> dict:
    return _read_object(root / PLAN_PATH)


def load_biography_ledger(root: Path) -> dict:
    return _read_object(root / LEDGER_PATH)


def plan_sha256(root: Path) -> str:
    path = root / PLAN_PATH
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def biography_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for relative in (PLAN_PATH, LEDGER_PATH):
        path = root / relative
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(path.read_bytes() if path.exists() else b"<missing>")
    for path in sorted((root / "chapters").glob("[0-9]*.tex")):
        text = path.read_text(encoding="utf-8")
        if "MATHBOOK_BIOGRAPHY:" not in text:
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(text.encode("utf-8"))
    return digest.hexdigest()


def _settings(plan: dict) -> dict:
    value = plan.get("settings", {})
    return value if isinstance(value, dict) else {}


def _format(plan: dict) -> dict:
    value = _settings(plan).get("format", {})
    return value if isinstance(value, dict) else {}


def validate_biography_plan(config: ProjectConfig) -> list[str]:
    path = config.root / PLAN_PATH
    if not path.exists():
        return [f"missing {PLAN_PATH.as_posix()}"]
    plan = load_biography_plan(config.root)
    if not plan:
        return [f"invalid JSON object in {PLAN_PATH.as_posix()}"]
    errors: list[str] = []
    if plan.get("version") != 1:
        errors.append("plan version must be 1")
    settings = _settings(plan)
    people = plan.get("people", [])
    if not isinstance(people, list):
        return errors + ["people must be an array"]
    target = settings.get("target_count", config.biographies.target_count)
    if not isinstance(target, int) or target < 1:
        errors.append("settings.target_count must be a positive integer")
    elif len(people) != target:
        errors.append(f"planned people count {len(people)} does not match target_count {target}")
    if config.biographies.target_count and target != config.biographies.target_count:
        errors.append(f"target_count must match book.toml value {config.biographies.target_count}")
    minimum = settings.get("min_length", config.biographies.min_length)
    maximum = settings.get("max_length", config.biographies.max_length)
    if not isinstance(minimum, int) or not isinstance(maximum, int) or minimum < 1 or maximum < minimum:
        errors.append("length range must contain positive integers with min_length <= max_length")
    elif minimum != config.biographies.min_length or maximum != config.biographies.max_length:
        errors.append(
            f"length range must match book.toml values {config.biographies.min_length}..{config.biographies.max_length}"
        )
    length_unit = str(settings.get("length_unit", config.biographies.length_unit)).strip()
    if length_unit != config.biographies.length_unit:
        errors.append(f"length_unit must match book.toml value {config.biographies.length_unit}")
    format_config = _format(plan)
    environment = str(format_config.get("environment", config.biographies.environment)).strip()
    if not environment or not re.fullmatch(r"[A-Za-z][A-Za-z0-9*@-]*", environment):
        errors.append("settings.format.environment must be a valid LaTeX environment name")
    elif config.biographies.environment and environment != config.biographies.environment:
        errors.append(f"format.environment must match book.toml value {config.biographies.environment}")
    title_template = str(format_config.get("title_template", config.biographies.title_template)).strip()
    if not title_template:
        errors.append("settings.format.title_template is required")
    elif config.biographies.title_template and title_template != config.biographies.title_template:
        errors.append("format.title_template must match the project-configured template")
    placement_rules = str(settings.get("placement_rules", "")).strip()
    if config.biographies.placement_rules and placement_rules != config.biographies.placement_rules:
        errors.append("settings.placement_rules must match the project-configured rules")
    ids: list[str] = []
    identity_owners: dict[str, str] = {}
    for index, person in enumerate(people, start=1):
        label = f"people[{index}]"
        if not isinstance(person, dict):
            errors.append(f"{label} must be an object")
            continue
        person_id = str(person.get("person_id", "")).strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", person_id):
            errors.append(f"{label}.person_id must use lower-case hyphen form")
        else:
            ids.append(person_id)
        if not str(person.get("name", "")).strip():
            errors.append(f"{label}.name is required")
        aliases = person.get("aliases", [])
        if not isinstance(aliases, list):
            errors.append(f"{label}.aliases must be an array when provided")
            aliases = []
        identity_values = [str(person.get("name", "")), *[str(value) for value in aliases if str(value).strip()]]
        for identity in identity_values:
            identity_key = "".join(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", identity.lower()))
            if not identity_key:
                continue
            owner = identity_owners.get(identity_key)
            if owner and owner != person_id:
                errors.append(f"same person name/alias is assigned to multiple IDs: {owner}, {person_id}")
            identity_owners[identity_key] = person_id
        chapter = str(person.get("chapter", "")).strip().zfill(2)
        if not chapter.isdigit() or int(chapter) < 1 or int(chapter) >= 99:
            errors.append(f"{label}.chapter must identify a numbered content chapter")
        elif config.chapter_count is not None and int(chapter) > config.chapter_count:
            errors.append(f"{label}.chapter is outside the configured book")
        if not str(person.get("placement", "")).strip():
            errors.append(f"{label}.placement is required")
        if not str(person.get("relevance", "")).strip():
            errors.append(f"{label}.relevance is required")
        sources = person.get("sources", [])
        if config.biographies.require_sources and (not isinstance(sources, list) or not any(str(value).strip() for value in sources)):
            errors.append(f"{label}.sources must cite at least one factual source")
    duplicates = sorted({person_id for person_id in ids if ids.count(person_id) > 1})
    if duplicates:
        errors.append("duplicate person_id values: " + ", ".join(duplicates))
    return errors


def _chapter_file(root: Path, chapter: str) -> Path | None:
    candidates = sorted((root / "chapters").glob(f"{chapter}*.tex"))
    return candidates[0] if candidates else None


def _existing_markers(root: Path) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted((root / "chapters").glob("[0-9]*.tex")):
        for person_id in MARKER_RE.findall(path.read_text(encoding="utf-8")):
            found.setdefault(person_id, []).append(path.relative_to(root).as_posix())
    return found


def _biography_body(text: str, person_id: str, environment: str) -> str | None:
    pattern = re.compile(
        rf"%\s*MATHBOOK_BIOGRAPHY:\s*{re.escape(person_id)}\s*\r?\n"
        rf"\s*\\begin\{{{re.escape(environment)}\}}(?:\{{[^\r\n]*\}})?"
        rf"(?P<body>.*?)\\end\{{{re.escape(environment)}\}}",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    return match.group("body") if match else None


def _measure_body(body: str, unit: str) -> int:
    plain = re.sub(r"%[^\r\n]*", "", body)
    plain = re.sub(r"\\[A-Za-z@]+\*?(?:\[[^\]]*\])?", "", plain)
    plain = plain.replace("{", "").replace("}", "")
    normalized = unit.strip().lower().replace("_", "-")
    if normalized in {"word", "words", "token", "tokens"}:
        return len(re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]", plain))
    return len(re.sub(r"\s+", "", plain))


def validate_biography_ledger(config: ProjectConfig) -> list[str]:
    plan_errors = validate_biography_plan(config)
    if plan_errors:
        return ["plan is not ready"]
    path = config.root / LEDGER_PATH
    if not path.exists():
        return [f"missing {LEDGER_PATH.as_posix()}"]
    ledger = load_biography_ledger(config.root)
    errors: list[str] = []
    if ledger.get("version") != 1:
        errors.append("ledger version must be 1")
    if ledger.get("plan_sha256") != plan_sha256(config.root):
        errors.append("ledger is not bound to the current biography plan")
    entries = ledger.get("entries", [])
    if not isinstance(entries, list):
        return errors + ["ledger entries must be an array"]
    plan = load_biography_plan(config.root)
    settings = _settings(plan)
    minimum = int(settings.get("min_length", config.biographies.min_length))
    maximum = int(settings.get("max_length", config.biographies.max_length))
    length_unit = str(settings.get("length_unit", config.biographies.length_unit))
    environment = str(_format(plan).get("environment", config.biographies.environment))
    people = {str(value["person_id"]): value for value in plan.get("people", []) if isinstance(value, dict) and value.get("person_id")}
    entry_ids: list[str] = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            errors.append(f"entries[{index}] must be an object")
            continue
        person_id = str(entry.get("person_id", ""))
        entry_ids.append(person_id)
        if person_id not in people:
            errors.append(f"ledger contains unplanned person: {person_id or '(missing)'}")
            continue
        planned_chapter = str(people[person_id].get("chapter", "")).zfill(2)
        if str(entry.get("chapter", "")).zfill(2) != planned_chapter:
            errors.append(f"ledger chapter differs from plan for {person_id}")
        if entry.get("status") != "inserted":
            errors.append(f"ledger status is not inserted for {person_id}")
        measured = entry.get("measured_length")
        if not isinstance(measured, int):
            errors.append(f"measured_length is missing for {person_id}")
        sources = entry.get("sources", [])
        if config.biographies.require_sources and (not isinstance(sources, list) or not any(str(value).strip() for value in sources)):
            errors.append(f"ledger sources are missing for {person_id}")
    duplicates = sorted({person_id for person_id in entry_ids if person_id and entry_ids.count(person_id) > 1})
    if duplicates:
        errors.append("duplicate ledger entries: " + ", ".join(duplicates))
    missing = sorted(set(people) - set(entry_ids))
    if missing:
        errors.append("planned people missing from ledger: " + ", ".join(missing))
    markers = _existing_markers(config.root)
    environment_blocks = 0
    begin_re = re.compile(rf"\\begin\{{{re.escape(environment)}\}}")
    for chapter_file in sorted((config.root / "chapters").glob("[0-9]*.tex")):
        environment_blocks += len(begin_re.findall(chapter_file.read_text(encoding="utf-8")))
    marker_count = sum(len(markers.get(person_id, [])) for person_id in people)
    if environment_blocks > marker_count:
        errors.append(
            f"found {environment_blocks - marker_count} untracked existing {environment} biography block(s); reconcile them instead of generating duplicates"
        )
    repeated = sorted(person_id for person_id, paths in markers.items() if len(paths) > 1)
    if repeated:
        errors.append("biography markers repeated across the book: " + ", ".join(repeated))
    missing_markers = sorted(set(people) - set(markers))
    if missing_markers:
        errors.append("planned biography blocks not found in chapters: " + ", ".join(missing_markers))
    for person_id, person in people.items():
        chapter = str(person.get("chapter", "")).zfill(2)
        chapter_file = _chapter_file(config.root, chapter)
        if chapter_file and person_id in markers and chapter_file.relative_to(config.root).as_posix() not in markers[person_id]:
            errors.append(f"biography block is in the wrong chapter for {person_id}")
        if chapter_file and person_id in markers:
            text = chapter_file.read_text(encoding="utf-8")
            body = _biography_body(text, person_id, environment)
            if body is None:
                errors.append(f"configured {environment} environment does not follow the marker for {person_id}")
            else:
                actual = _measure_body(body, length_unit)
                if not minimum <= actual <= maximum:
                    errors.append(f"actual length for {person_id} is {actual}, outside {minimum}..{maximum} {length_unit}")
                entry = next((value for value in entries if isinstance(value, dict) and value.get("person_id") == person_id), {})
                if entry.get("measured_length") != actual:
                    errors.append(f"ledger measured_length is stale for {person_id}: expected {actual}")
    return errors


def biography_stage(config: ProjectConfig) -> tuple[str, str]:
    plan_errors = validate_biography_plan(config)
    if plan_errors:
        return "biography_plan", "; ".join(plan_errors[:4])
    ledger_errors = validate_biography_ledger(config)
    if ledger_errors:
        return "biography_insert", "; ".join(ledger_errors[:4])
    if config.biographies.human_review:
        status = gate_status(
            config.root / "logs" / "human-gates" / "biography.md",
            biography_fingerprint(config.root),
        )
        if status != "approved":
            return "biography_review", status
    return "complete", "biography plan, insertion ledger, uniqueness, and review are current"


def biography_prompt_settings(config: ProjectConfig) -> str:
    settings = config.biographies
    return json.dumps(
        {
            "target_count": settings.target_count or "planner-selected",
            "min_length": settings.min_length,
            "max_length": settings.max_length,
            "length_unit": settings.length_unit,
            "environment": settings.environment or "project-selected",
            "title_template": settings.title_template or "project-selected",
            "placement_rules": settings.placement_rules,
            "require_sources": settings.require_sources,
            "human_review": settings.human_review,
        },
        ensure_ascii=False,
        indent=2,
    )


def configure_biographies(root: Path, settings: BiographyConfig) -> ProjectConfig:
    """Enable the optional capability without introducing product-specific defaults."""
    from .config import load_config, write_config

    config = load_config(root)
    modules = dict(config.modules)
    modules["biography"] = True
    skills = dict(config.skills)
    current = skills.get("biographies", SkillConfig(adapter="bundled", skill="math-biographies"))
    skills["biographies"] = replace(current, enabled=True)
    updated = replace(config, biographies=settings, modules=modules, skills=skills)
    write_config(updated)
    return updated
