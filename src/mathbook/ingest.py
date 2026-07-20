from __future__ import annotations

import hashlib
import json
import re
import shutil
import unicodedata
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .config import load_config, write_config
from .engine import inspect, run_next
from .kb import build_source_units
from .initialization import configure_source_plan, source_policy
from .source_assets import copy_source_sidecars


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source_id(path: Path, requested: str = "") -> str:
    if requested:
        value = requested.strip().lower().replace("_", "-")
    else:
        value = unicodedata.normalize("NFKD", path.stem).encode("ascii", "ignore").decode("ascii").lower()
        value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
        if not value:
            value = "source-" + _digest(path)[:10]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", value):
        raise ValueError("source id must contain only lowercase letters, digits, and hyphens")
    return value


def _kind(path: Path) -> tuple[str, str]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf", "raw-pdf"
    if suffix == ".tex":
        return "native_tex", "native-tex"
    if suffix in {".md", ".markdown"}:
        return "native_md", "native-md"
    raise ValueError(f"unsupported reference source type: {suffix}")


def _kb_hashes(root: Path) -> dict[str, str]:
    folder = root / "sources" / "kb"
    return {path.name: _digest(path) for path in folder.glob("*.units.jsonl")} if folder.exists() else {}


def _write_impact_report(root: Path, source_id: str, source_path: str, kb_path: Path | None, status: str, usage_instruction: str) -> Path:
    report = root / "blueprint" / "source-additions" / f"{source_id}-impact.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    headings: list[str] = []
    if kb_path and kb_path.exists():
        for line in kb_path.read_text(encoding="utf-8").splitlines():
            try:
                unit = json.loads(line)
            except json.JSONDecodeError:
                continue
            heading = str(unit.get("heading", "")).strip()
            if heading and heading not in headings:
                headings.append(heading)
    heading_rows = "\n".join(f"- {heading}" for heading in headings[:30]) or "- KB is not ready yet."
    report.write_text(
        f"# Reference Source Impact: {source_id}\n\n"
        f"- Source: `{source_path}`\n"
        f"- Status: `{status}`\n"
        f"- KB: `{kb_path.relative_to(root).as_posix() if kb_path and kb_path.exists() else 'pending'}`\n"
        f"- User usage instruction: {usage_instruction.strip() or 'not specified'}\n"
        "- Source role: defined by `blueprint/source-plan.json`; the engine does not impose a ratio or role.\n"
        "- Preservation contract: existing KB indexes, approved outline, and chapters were not rewritten.\n\n"
        "## New Source Headings\n\n"
        f"{heading_rows}\n\n"
        "## Local Adjustment Review\n\n"
        "- [ ] Identify chapters whose existing learning goals materially benefit from this source.\n"
        "- [ ] Record source-unit citations before changing mathematical claims.\n"
        "- [ ] Use Studio repair or expand for selected chapters only.\n"
        "- [ ] Preserve unrelated project-specific source constraints unless the user explicitly changes them.\n",
        encoding="utf-8",
    )
    return report


def add_reference_source(root: Path, source: Path, requested_id: str = "", usage_instruction: str = "") -> dict:
    """Append one reference and let the project source plan decide its use."""
    root = root.resolve()
    source = source.resolve()
    if not source.exists():
        raise FileNotFoundError(source)
    _, folder = _kind(source)
    config = load_config(root)
    source_id = _source_id(source, requested_id)
    if source_id in config.source_ids:
        raise ValueError(f"source id already exists: {source_id}")
    digest = _digest(source)
    for relative in config.source_paths:
        existing = root / relative
        if existing.exists() and _digest(existing) == digest:
            raise ValueError(f"the same source content is already registered: {relative}")

    before = _kb_hashes(root)
    destination = root / "sources" / folder / source.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and _digest(destination) != digest:
        destination = destination.with_name(f"{destination.stem}-{source_id}{destination.suffix}")
    if source != destination.resolve():
        shutil.copy2(source, destination)
    copy_source_sidecars(source, destination)
    relative = destination.relative_to(root).as_posix()
    existing_paths = config.source_paths or ((config.source_path,) if config.source_path else ())
    existing_ids = config.source_ids or tuple(Path(value).stem for value in existing_paths)
    updated = replace(
        config,
        source_kind="mixed" if config.source_kind != _kind(source)[0] else config.source_kind,
        source_paths=(*existing_paths, relative),
        source_ids=(*existing_ids, source_id),
        added_source_ids=(*config.added_source_ids, source_id),
    )
    write_config(updated)
    configure_source_plan(updated, usage_instruction or "Use this new source as an additional content reference.", added_source_id=source_id)
    policy = source_policy(root, source_id)

    kb_path: Path | None = None
    status = "pending_processing"
    processing_error = ""
    if source.suffix.lower() != ".pdf" and policy.get("include_in_kb", True):
        kb_path = build_source_units(updated, source_id)
        status = "ready"
    elif source.suffix.lower() != ".pdf":
        status = "ready_without_content_kb"
    else:
        # The global state machine selects the first incomplete PDF, which is
        # this new source because all previously registered PDFs remain intact.
        try:
            for _ in range(4):
                current = inspect(updated)
                if current.stage not in {"ocr_extract", "ocr_repair"}:
                    break
                before_stage = current.stage
                refreshed = run_next(updated)
                if refreshed.stage == before_stage:
                    break
        except Exception as exc:
            processing_error = str(exc)
        if policy.get("include_in_kb", True):
            try:
                kb_path = build_source_units(updated, source_id)
                status = "ready"
            except FileNotFoundError:
                status = "pending_ocr_or_repair"
        else:
            status = "ready_without_content_kb" if not processing_error else "pending_ocr_or_repair"

    after = _kb_hashes(root)
    changed_existing = [name for name, old_digest in before.items() if after.get(name) != old_digest]
    if changed_existing:
        raise RuntimeError("incremental source import modified existing KB indexes: " + ", ".join(changed_existing))

    report = _write_impact_report(root, source_id, relative, kb_path, status, usage_instruction)
    ledger = root / "sources" / "additions" / f"{source_id}.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({
        "source_id": source_id,
        "path": relative,
        "sha256": digest,
        "usage_instruction": usage_instruction,
        "source_policy": policy,
        "status": status,
        "kb": kb_path.relative_to(root).as_posix() if kb_path and kb_path.exists() else "",
        "impact_report": report.relative_to(root).as_posix(),
        "added_at": datetime.now().isoformat(timespec="seconds"),
        "processing_error": processing_error,
        "preserved_kb": sorted(before),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "source_id": source_id,
        "status": status,
        "kb": str(kb_path or ""),
        "impact_report": str(report),
        "processing_error": processing_error,
    }
