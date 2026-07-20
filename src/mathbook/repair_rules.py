from __future__ import annotations

import json
import re
from pathlib import Path


RULES_PATH = Path("blueprint/repair-rules.json")


def load_repair_rules(root: Path) -> list[dict]:
    path = root / RULES_PATH
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid {RULES_PATH.as_posix()}: {exc}") from exc
    rules = payload.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError(f"{RULES_PATH.as_posix()} must contain a rules array")
    return [rule for rule in rules if isinstance(rule, dict) and rule.get("id")]


def _paths(root: Path, rule: dict) -> list[Path]:
    patterns = rule.get("globs") or ["book.tex", "chapters/*.tex", "figures/**/*.tex"]
    paths: set[Path] = set()
    for pattern in patterns:
        paths.update(path for path in root.glob(str(pattern)) if path.is_file())
    return sorted(paths)


def matching_repair_rules(root: Path, issue_text: str) -> list[dict]:
    lowered = issue_text.lower()
    matches = []
    for rule in load_repair_rules(root):
        terms = [str(value).lower() for value in rule.get("issue_terms", []) if str(value).strip()]
        if terms and any(term in lowered for term in terms):
            matches.append(rule)
    return matches


def lint_rule_failures(root: Path) -> list[str]:
    failures: list[str] = []
    for rule in load_repair_rules(root):
        for path in _paths(root, rule):
            for line_number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                code = re.split(r"(?<!\\)%", line, maxsplit=1)[0]
                for check in rule.get("lint", []):
                    if not isinstance(check, dict) or not check.get("pattern"):
                        continue
                    if re.search(str(check["pattern"]), code):
                        message = str(check.get("message", rule["id"]))
                        failures.append(f"{path.relative_to(root).as_posix()}:{line_number}: {message}")
    return failures


def apply_repair_rules(root: Path, rules: list[dict]) -> tuple[list[Path], int]:
    changed: list[Path] = []
    replacements = 0
    for rule in rules:
        for path in _paths(root, rule):
            original = path.read_text(encoding="utf-8")
            updated = original
            for operation in rule.get("replacements", []):
                if not isinstance(operation, dict):
                    continue
                kind = str(operation.get("type", "literal"))
                replacement = str(operation.get("replacement", ""))
                if kind == "literal":
                    old = str(operation.get("from", ""))
                    if not old:
                        continue
                    count = updated.count(old)
                    updated = updated.replace(old, replacement)
                elif kind == "regex":
                    pattern = str(operation.get("pattern", ""))
                    if not pattern:
                        continue
                    updated, count = re.subn(pattern, lambda _: replacement, updated)
                else:
                    raise ValueError(f"unsupported repair operation type: {kind}")
                replacements += count
            if updated != original:
                path.write_text(updated, encoding="utf-8")
                if path not in changed:
                    changed.append(path)
    return changed, replacements
