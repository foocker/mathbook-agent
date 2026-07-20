from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from .issues import load_issue_registry, parse_problem_inbox
from .models import ProjectConfig


STORE_VERSION = 1
SUMMARY_PATH = Path("logs/experiment-summary.json")

CATEGORY_TERMS = {
    "build": ("compile", "build", "latex", "xelatex", "font", "package", "编译"),
    "figures": ("figure", "image", "diagram", "tikz", "axis", "label overlap", "图", "插图"),
    "layout": ("layout", "spacing", "overflow", "page break", "margin", "排版", "间距"),
    "notation": ("notation", "symbol", "formula", "command", "backslash", "符号", "公式"),
    "sources": ("source", "citation", "claim", "reference", "provenance", "来源", "引用"),
    "pedagogy": ("reader", "intuition", "motivation", "transition", "too hard", "教学", "直观", "前置"),
    "exercises": ("exercise", "problem set", "answer", "hint", "习题", "答案", "提示"),
    "content": ("proof", "definition", "theorem", "example", "incorrect", "证明", "定义", "定理", "例"),
    "workflow": ("workflow", "agent", "prompt", "gate", "timeout", "queue", "流程", "代理"),
}


def resolve_experience_store(config: ProjectConfig, override: str | Path = "") -> Path:
    value = str(override or os.environ.get("MATHBOOK_EXPERIENCE_STORE", "") or config.experience.store).strip()
    if value:
        path = Path(value).expanduser()
        return path if path.is_absolute() else (config.root / path).resolve()
    return Path.home() / ".mathbook" / "repair-experience.json"


def load_experience_store(path: Path) -> dict:
    if not path.exists():
        return {"version": STORE_VERSION, "patterns": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid repair experience store {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("patterns", []), list):
        raise ValueError(f"invalid repair experience store shape: {path}")
    payload.setdefault("version", STORE_VERSION)
    payload.setdefault("patterns", [])
    return payload


@contextmanager
def _store_lock(path: Path):
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 12 * 60 * 60:
                    lock.rmdir()
                    continue
            except OSError:
                pass
            time.sleep(0.2)
    try:
        yield
    finally:
        try:
            lock.rmdir()
        except OSError:
            pass


def _category(text: str) -> str:
    lowered = text.lower()
    scored = [
        (sum(1 for term in terms if term in lowered), category)
        for category, terms in CATEGORY_TERMS.items()
    ]
    score, category = max(scored, default=(0, "other"))
    return category if score else "other"


def _problem_text(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if re.match(r"^\s*-\s*(status|chapter|location|detected at)\s*:", line, re.IGNORECASE):
            continue
        value = re.sub(r"^\s*#+\s*(?:P-\d+\s*[:\-]?\s*)?", "", line).strip()
        if value:
            lines.append(value)
    return " ".join(lines).strip()


def _normalized(text: str) -> str:
    value = _problem_text(text).lower()
    value = re.sub(r"`[^`]+`", " <artifact> ", value)
    value = re.sub(r"\b(?:p|problem)-\d+\b", " <issue> ", value)
    value = re.sub(r"\b\d+(?:\.\d+)*\b", " <n> ", value)
    value = re.sub(r"[^\w\u4e00-\u9fff<>]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _pattern_id(category: str, normalized: str) -> str:
    digest = hashlib.sha256(f"{category}\n{normalized}".encode("utf-8")).hexdigest()[:12]
    return f"exp-{category}-{digest}"


def _issue_rows(root: Path) -> list[dict]:
    parsed = parse_problem_inbox(root)
    registry = load_issue_registry(root)
    rows: list[dict] = []
    seen: set[str] = set()
    for issue in parsed:
        row = dict(issue.__dict__)
        row.update(registry.get(issue.id, {}))
        rows.append(row)
        seen.add(issue.id)
    rows.extend(dict(row) for issue_id, row in registry.items() if issue_id not in seen)
    return rows


def _experiment_id(config: ProjectConfig) -> str:
    seed = "\n".join([config.root.resolve().as_posix(), config.title, *config.source_ids])
    return "run-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def write_experiment_summary(config: ProjectConfig) -> Path:
    path = config.root / SUMMARY_PATH
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = {}
    rows = _issue_rows(config.root)
    unresolved = [str(row.get("id", "")) for row in rows if str(row.get("status", "open")).lower() not in {"resolved", "closed"}]
    if unresolved:
        raise ValueError("cannot capture an incomplete experiment; active issues: " + ", ".join(unresolved))
    patterns = []
    for row in rows:
        if str(row.get("status", "open")).lower() not in {"resolved", "closed"}:
            continue
        problem = _problem_text(str(row.get("text", "")))
        if not problem:
            continue
        patterns.append({
            "issue_id": str(row.get("id", "")),
            "category": str(row.get("category", "") or _category(problem)),
            "problem": problem,
            "repair": str(row.get("resolution", row.get("repair", ""))),
            "validation": str(row.get("validation", "")),
        })
    payload = {
        "version": 1,
        "experiment_id": str(existing.get("experiment_id", "") or _experiment_id(config)),
        "project": config.title,
        "project_root": config.root.resolve().as_posix(),
        "completed_at": datetime.now().isoformat(timespec="seconds"),
        "patterns": patterns,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _find_duplicate(patterns: list[dict], category: str, normalized: str) -> dict | None:
    for item in patterns:
        if str(item.get("category", "")) != category:
            continue
        candidate = str(item.get("normalized_key", ""))
        if candidate == normalized or SequenceMatcher(None, candidate, normalized).ratio() >= 0.9:
            return item
    return None


def _render_markdown(store: dict, path: Path) -> Path:
    output = path.with_suffix(".md")
    grouped: dict[str, list[dict]] = defaultdict(list)
    for pattern in store.get("patterns", []):
        grouped[str(pattern.get("category", "other"))].append(pattern)
    category_order = sorted(grouped, key=lambda key: (-sum(int(item.get("frequency", 0)) for item in grouped[key]), key))
    lines = [
        "# Repair Experience",
        "",
        "Historical patterns are advisory. The active project's problems.md is authoritative.",
        "",
    ]
    for category in category_order:
        lines.extend([f"## {category}", ""])
        for item in sorted(grouped[category], key=lambda row: (-int(row.get("frequency", 0)), str(row.get("title", "")))):
            lines.append(f"- [{int(item.get('frequency', 0))} experiments] {item.get('title', '')} (`{item.get('id', '')}`)")
            if item.get("repair"):
                lines.append(f"  Repair: {item['repair']}")
            if item.get("validation"):
                lines.append(f"  Validation: {item['validation']}")
        lines.append("")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return output


def ingest_experiment_summary(config: ProjectConfig, summary: Path, store_override: str | Path = "") -> tuple[Path, Path]:
    try:
        payload = json.loads(summary.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid experiment summary {summary}: {exc}") from exc
    experiment_id = str(payload.get("experiment_id", "")).strip()
    if not experiment_id or not isinstance(payload.get("patterns", []), list):
        raise ValueError("experiment summary requires experiment_id and a patterns array")
    store_path = resolve_experience_store(config, store_override)
    with _store_lock(store_path):
        store = load_experience_store(store_path)
        patterns = [item for item in store.get("patterns", []) if isinstance(item, dict)]
        seen_in_summary: set[str] = set()
        for raw in payload["patterns"]:
            if not isinstance(raw, dict):
                continue
            problem = _problem_text(str(raw.get("problem", "")))
            normalized = _normalized(problem)
            if not normalized:
                continue
            category = str(raw.get("category", "") or _category(problem))
            local_key = f"{category}:{normalized}"
            if local_key in seen_in_summary:
                continue
            seen_in_summary.add(local_key)
            match = _find_duplicate(patterns, category, normalized)
            if match is None:
                match = {
                    "id": _pattern_id(category, normalized),
                    "category": category,
                    "title": problem[:240],
                    "normalized_key": normalized,
                    "repair": str(raw.get("repair", "")),
                    "validation": str(raw.get("validation", "")),
                    "experiments": [],
                }
                patterns.append(match)
            experiments = {str(value) for value in match.get("experiments", [])}
            if experiment_id not in experiments:
                experiments.add(experiment_id)
            match["experiments"] = sorted(experiments)
            match["frequency"] = len(experiments)
            match["last_seen"] = str(payload.get("completed_at", ""))
            if not match.get("repair") and raw.get("repair"):
                match["repair"] = str(raw["repair"])
            if not match.get("validation") and raw.get("validation"):
                match["validation"] = str(raw["validation"])
        store["patterns"] = sorted(patterns, key=lambda row: (-int(row.get("frequency", 0)), str(row.get("category", "")), str(row.get("title", ""))))
        store["updated_at"] = datetime.now().isoformat(timespec="seconds")
        store_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = store_path.with_suffix(store_path.suffix + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(store_path)
        markdown = _render_markdown(store, store_path)
    return store_path, markdown


def capture_experiment(config: ProjectConfig, store_override: str | Path = "") -> tuple[Path, Path, Path]:
    summary = write_experiment_summary(config)
    store, markdown = ingest_experiment_summary(config, summary, store_override)
    return summary, store, markdown


def render_experience_store(config: ProjectConfig, store_override: str | Path = "") -> tuple[Path, Path]:
    path = resolve_experience_store(config, store_override)
    store = load_experience_store(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path, _render_markdown(store, path)


def relevant_experience(config: ProjectConfig, query: str, store_override: str | Path = "") -> str:
    if config.experience.mode.lower() == "off":
        return ""
    path = resolve_experience_store(config, store_override)
    store = load_experience_store(path)
    query_terms = set(_normalized(query).split())
    ranked = []
    for item in store.get("patterns", []):
        if not isinstance(item, dict):
            continue
        pattern_terms = set(str(item.get("normalized_key", "")).split())
        overlap = len(query_terms & pattern_terms)
        frequency = int(item.get("frequency", 0))
        ranked.append((overlap, frequency, item))
    matching = [row for row in ranked if row[0] > 0]
    selected = sorted(matching or ranked, key=lambda row: (-row[0], -row[1], str(row[2].get("id", ""))))[: config.experience.max_patterns]
    if not selected:
        return ""
    lines = [
        "Historical repair experience (advisory only; problems.md and current artifacts take precedence):"
    ]
    for _, _, item in selected:
        line = f"- [{item.get('frequency', 0)} experiments] [{item.get('category', 'other')}] {item.get('title', '')}"
        if item.get("repair"):
            line += f" Repair: {item['repair']}"
        if item.get("validation"):
            line += f" Validation: {item['validation']}"
        lines.append(line)
    return "\n".join(lines)
