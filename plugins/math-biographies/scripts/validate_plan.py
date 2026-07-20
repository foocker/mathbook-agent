from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


def validate(path: Path) -> list[str]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"cannot read plan: {exc}"]
    errors: list[str] = []
    if not isinstance(plan, dict) or plan.get("version") != 1:
        errors.append("plan must be an object with version 1")
        return errors
    settings = plan.get("settings", {})
    people = plan.get("people", [])
    if not isinstance(settings, dict):
        errors.append("settings must be an object")
        settings = {}
    if not isinstance(people, list):
        errors.append("people must be an array")
        people = []
    target = settings.get("target_count")
    if not isinstance(target, int) or target < 1:
        errors.append("target_count must be a positive integer")
    elif len(people) != target:
        errors.append(f"people count {len(people)} does not match target_count {target}")
    minimum, maximum = settings.get("min_length"), settings.get("max_length")
    if not isinstance(minimum, int) or not isinstance(maximum, int) or minimum < 1 or maximum < minimum:
        errors.append("invalid min_length/max_length")
    format_config = settings.get("format", {})
    if not isinstance(format_config, dict) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9*@-]*", str(format_config.get("environment", ""))):
        errors.append("format.environment is missing or invalid")
    if not isinstance(format_config, dict) or not str(format_config.get("title_template", "")).strip():
        errors.append("format.title_template is required")
    ids: list[str] = []
    for index, person in enumerate(people):
        if not isinstance(person, dict):
            errors.append(f"people[{index}] must be an object")
            continue
        person_id = str(person.get("person_id", ""))
        ids.append(person_id)
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", person_id):
            errors.append(f"people[{index}].person_id is invalid")
        for field in ("name", "chapter", "placement", "relevance"):
            if not str(person.get(field, "")).strip():
                errors.append(f"people[{index}].{field} is required")
        sources = person.get("sources", [])
        if not isinstance(sources, list) or not any(str(value).strip() for value in sources):
            errors.append(f"people[{index}].sources is required")
    duplicates = sorted({value for value in ids if value and ids.count(value) > 1})
    if duplicates:
        errors.append("duplicate person_id values: " + ", ".join(duplicates))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a MathBook biography plan")
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    errors = validate(args.plan)
    if errors:
        print("INVALID")
        for error in errors:
            print(f"- {error}")
        return 1
    print("VALID")
    return 0


if __name__ == "__main__":
    sys.exit(main())
