from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .checks import NATIVE_TEXT_SUFFIXES, text_integrity_findings
from .initialization import source_policy
from .kb import canonical_sources
from .models import ProjectConfig
from .source_routing import is_companion_pdf, source_entries


MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
TEX_HEADING_RE = re.compile(r"\\(?:part|chapter|section|subsection|subsubsection)\*?\s*\{([^{}]+)\}")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")
HTML_IMAGE_RE = re.compile(r"<img\s+[^>]*src=[\"']([^\"']+)[\"']", re.IGNORECASE)
RIGHTS_RE = re.compile(
    r"copyright|license|licensed|creative commons|cc[- ]by|permission|attribution|arxiv|doi|world scientific",
    re.IGNORECASE,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_fingerprint(config: ProjectConfig) -> str:
    """Fingerprint canonical drafting inputs without hashing companion media."""
    digest = hashlib.sha256()
    candidates = [config.root / "blueprint" / "source-plan.json"]
    candidates.extend(source for source, _, _, _ in canonical_sources(config))
    candidates.extend(sorted((config.root / "sources" / "kb").glob("*.units.jsonl")))
    for path in sorted({candidate.resolve() for candidate in candidates if candidate.exists()}):
        try:
            relative = path.relative_to(config.root.resolve()).as_posix()
        except ValueError:
            relative = path.as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _text_summary(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    headings: list[dict[str, object]] = []
    rights_evidence: list[dict[str, object]] = []
    for number, line in enumerate(lines, 1):
        md = MD_HEADING_RE.match(line)
        tex = TEX_HEADING_RE.search(line)
        if md and len(headings) < 160:
            headings.append({"line": number, "level": len(md.group(1)), "title": md.group(2).strip()})
        elif tex and len(headings) < 160:
            headings.append({"line": number, "title": tex.group(1).strip()})
        if RIGHTS_RE.search(line) and len(rights_evidence) < 20:
            rights_evidence.append({"line": number, "text": line.strip()[:500]})

    references = MD_IMAGE_RE.findall(text) + HTML_IMAGE_RE.findall(text)
    missing = []
    for reference in sorted(set(references)):
        if re.match(r"^[a-z]+://", reference, flags=re.IGNORECASE):
            continue
        if not (path.parent / reference).exists() and len(missing) < 20:
            missing.append(reference)
    return {
        "line_count": len(lines),
        "sha256": _sha256(path),
        "integrity_findings": text_integrity_findings(path),
        "headings": headings,
        "headings_truncated": len(headings) == 160,
        "image_references": len(references),
        "unique_image_references": len(set(references)),
        "missing_referenced_images": missing,
        "rights_evidence": rights_evidence,
    }


def _kb_summary(path: Path) -> dict[str, object]:
    units = 0
    invalid = 0
    stages: dict[str, int] = {}
    headings: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            unit = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        units += 1
        stage = str(unit.get("source_stage", "missing"))
        stages[stage] = stages.get(stage, 0) + 1
        heading = str(unit.get("heading", "")).strip()
        if heading and heading not in headings and len(headings) < 160:
            headings.append(heading)
    return {
        "path": path.relative_to(path.parents[2]).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
        "units": units,
        "invalid_json_lines": invalid,
        "source_stages": stages,
        "headings": headings,
        "headings_truncated": len(headings) == 160,
    }


def write_source_audit_summary(config: ProjectConfig) -> Path:
    """Write a bounded deterministic report for the qualitative source reviewer."""
    sources = []
    for path, source_id in source_entries(config):
        policy = source_policy(config.root, source_id)
        record: dict[str, object] = {
            "source_id": source_id,
            "path": path.relative_to(config.root).as_posix(),
            "kind": path.suffix.lower().lstrip("."),
            "bytes": path.stat().st_size if path.exists() else 0,
            "exists": path.exists(),
            "companion_pdf": is_companion_pdf(config, path),
            "include_in_kb": policy.get("include_in_kb", True),
            "include_for_style": policy.get("include_for_style", False),
            "uses": policy.get("uses", []),
            "instruction": policy.get("instruction", ""),
        }
        if path.exists() and path.suffix.lower() in NATIVE_TEXT_SUFFIXES:
            record["text"] = _text_summary(path)
        kb_path = config.root / "sources" / "kb" / f"{source_id}.units.jsonl"
        if kb_path.exists():
            record["kb"] = _kb_summary(kb_path)
        sources.append(record)

    payload = {
        "version": 1,
        "book": config.title,
        "source_fingerprint": source_fingerprint(config),
        "method": (
            "Deterministic registered-source, canonical-text, KB, heading, rights-keyword, and referenced-image checks. "
            "Companion PDFs and unreferenced image directories are not recursively scanned or hashed."
        ),
        "sources": sources,
    }
    output = config.root / "logs" / "source-audit.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return output
