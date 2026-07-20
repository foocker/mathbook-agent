from __future__ import annotations

import json
import re
from pathlib import Path

from .models import Issue


_EXPLICIT_HEADING = re.compile(r"^##\s+(P-\d+)\b\s*[:\-]?\s*(.*)$", re.IGNORECASE)
_CHAPTER_HEADING = re.compile(r"^##\s+Chapter\s+(\d+)", re.IGNORECASE)
_STATUS = re.compile(r"^\s*-\s*Status\s*:\s*(open|resolved|closed|done)\s*$", re.IGNORECASE)


def _kind(text: str) -> str:
    return "agent"


def _issue_from_parts(issue_id: str, chapter: str, title: str, body: list[str], ordinal: int) -> Issue:
    lines = [title.strip(), *[line.strip() for line in body if line.strip()]]
    text = "\n".join(line for line in lines if line)
    status = "open"
    resolved_chapter = chapter
    for line in body:
        match = _STATUS.match(line)
        if match:
            status = match.group(1).lower()
            if status == "done":
                status = "resolved"
        chapter_match = re.match(r"^\s*-\s*Chapter\s*:\s*(\d+)\s*$", line, re.IGNORECASE)
        if chapter_match:
            resolved_chapter = chapter_match.group(1).zfill(2)
    return Issue(
        id=issue_id or f"problem-{ordinal:04d}",
        chapter=resolved_chapter,
        text=text,
        status=status,
        kind=_kind(text),
    )


def parse_problem_inbox(root: Path) -> list[Issue]:
    """Parse both the legacy bullet inbox and stable ``## P-###`` issues.

    Explicit issue headings are one issue with metadata/body bullets. Legacy
    ``## Chapter NN`` headings retain one bullet = one issue for compatibility.
    Resolved issues are kept in the source file as comments and are ignored.
    """
    path = root / "problems.md"
    if not path.exists():
        return []
    text = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
    issues: list[Issue] = []
    chapter = ""
    explicit: tuple[str, str, str, list[str]] | None = None

    def flush() -> None:
        nonlocal explicit
        if explicit is None:
            return
        issue_id, explicit_chapter, title, body = explicit
        issue = _issue_from_parts(issue_id, explicit_chapter or chapter, title, body, len(issues) + 1)
        if issue.status not in {"resolved", "closed"}:
            issues.append(issue)
        explicit = None

    for line in text.splitlines():
        heading = _EXPLICIT_HEADING.match(line)
        if heading:
            flush()
            explicit = (heading.group(1).upper(), chapter, heading.group(2).strip(), [])
            continue
        chapter_heading = _CHAPTER_HEADING.match(line)
        if chapter_heading:
            flush()
            chapter = chapter_heading.group(1).zfill(2)
            continue
        if explicit is not None:
            explicit[3].append(line)
            continue
        bullet = re.match(r"^\s*-\s+(.+)", line)
        if bullet:
            raw = bullet.group(1).strip()
            explicit_id = re.match(r"^(P-\d+)\s*:\s*(.*)$", raw, re.IGNORECASE)
            if explicit_id:
                raw_id = explicit_id.group(1).upper()
                raw = explicit_id.group(2)
            else:
                raw_id = ""
            issue = _issue_from_parts(raw_id, chapter, raw, [], len(issues) + 1)
            if issue.status not in {"resolved", "closed"}:
                issues.append(issue)
    flush()
    return issues


def load_issue_registry(root: Path) -> dict[str, dict]:
    path = root / ".mathbook" / "issues.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return {str(item.get("id")): item for item in payload.get("issues", []) if item.get("id")}


def write_issue_registry(root: Path, issues: list[Issue]) -> Path:
    path = root / ".mathbook" / "issues.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = load_issue_registry(root)
    rows = []
    seen: set[str] = set()
    for issue in issues:
        preserved = {
            key: value for key, value in previous.get(issue.id, {}).items()
            if key not in issue.__dict__
        }
        rows.append({**issue.__dict__, **preserved})
        seen.add(issue.id)
    rows.extend(
        row for issue_id, row in previous.items()
        if issue_id not in seen and str(row.get("status", "")) in {"resolved", "closed"}
    )
    payload = {"issues": rows}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def annotate_issue_resolution(root: Path, issue_id: str, resolution: str, validation: str) -> Path:
    path = root / ".mathbook" / "issues.json"
    registry = load_issue_registry(root)
    if issue_id not in registry:
        raise ValueError(f"cannot annotate unknown issue: {issue_id}")
    registry[issue_id] = {
        **registry[issue_id],
        "status": "resolved",
        "resolution": resolution,
        "validation": validation,
    }
    path.write_text(json.dumps({"issues": list(registry.values())}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
