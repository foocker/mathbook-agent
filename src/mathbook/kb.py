from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .models import ProjectConfig
from .initialization import source_policy
from .source_routing import is_companion_pdf


TEX_HEADING = re.compile(r"\\(part|chapter|section|subsection|subsubsection)\*?\s*\{([^{}]+)\}")
MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _unit_id(source: Path, start: int, heading: str) -> str:
    seed = f"{source.as_posix()}:{start}:{heading}".encode("utf-8")
    return "unit-" + hashlib.sha256(seed).hexdigest()[:16]


def source_paths(config: ProjectConfig) -> list[Path]:
    values = config.source_paths or ((config.source_path,) if config.source_path else ())
    return [config.root / value for value in values]


def source_entries(config: ProjectConfig) -> list[tuple[Path, str]]:
    paths = source_paths(config)
    source_ids = config.source_ids or tuple(path.stem for path in paths)
    return [(path, source_ids[index] if index < len(source_ids) else path.stem) for index, path in enumerate(paths)]


def canonical_sources(config: ProjectConfig) -> list[tuple[Path, str, Path, str]]:
    resolved: list[tuple[Path, str, Path, str]] = []
    for original, source_id in source_entries(config):
        if is_companion_pdf(config, original):
            continue
        if original.suffix.lower() != ".pdf":
            stage = "native_tex" if original.suffix.lower() == ".tex" else "native_md"
            resolved.append((original, stage, original, source_id))
            continue
        candidates: list[tuple[Path, str]] = []
        for folder, stage in [("canonical", "canonical"), ("repaired", "repaired_ocr")]:
            for path in sorted((config.root / "sources" / folder).rglob("*")):
                if path.is_file() and path.suffix.lower() in {".md", ".markdown", ".tex"}:
                    if path.stem in {source_id, f"{source_id}.repaired"}:
                        candidates.append((path, stage))
        if candidates:
            resolved.append((candidates[0][0], candidates[0][1], original, source_id))
    return resolved


def canonical_source(config: ProjectConfig) -> tuple[Path, str]:
    sources = canonical_sources(config)
    if not sources:
        return config.root / config.source_path, config.source_kind
    return sources[0][0], sources[0][1]


def _relative_or_absolute(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _build_source_units(config: ProjectConfig, source: Path, source_stage: str, original: Path, source_id: str) -> Path:
    if not source.exists():
        raise FileNotFoundError(source)
    lines = source.read_text(encoding="utf-8").splitlines()
    boundaries: list[tuple[int, str]] = []
    for index, line in enumerate(lines, 1):
        tex = TEX_HEADING.search(line)
        md = MD_HEADING.match(line)
        if tex:
            boundaries.append((index, tex.group(2).strip()))
        elif md:
            boundaries.append((index, md.group(2).strip()))
    if not boundaries or boundaries[0][0] != 1:
        boundaries.insert(0, (1, source.stem))
    units: list[dict] = []
    for idx, (start, heading) in enumerate(boundaries):
        end = boundaries[idx + 1][0] - 1 if idx + 1 < len(boundaries) else len(lines)
        text = "\n".join(lines[start - 1 : end]).strip()
        if not text:
            continue
        units.append(
            {
                "id": _unit_id(source, start, heading),
                "source_id": source_id,
                "source_file": _relative_or_absolute(source, config.root),
                "raw_source_file": _relative_or_absolute(original, config.root),
                "source_stage": source_stage,
                "heading": heading,
                "anchors": {"line_start": start, "line_end": end},
                "text": text,
            }
        )
    output = config.root / "sources" / "kb" / f"{source_id}.units.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(json.dumps(unit, ensure_ascii=False) + "\n" for unit in units), encoding="utf-8")
    return output


def build_units(config: ProjectConfig) -> Path:
    sources = [entry for entry in canonical_sources(config) if source_policy(config.root, entry[3]).get("include_in_kb", True)]
    if not sources:
        raise FileNotFoundError("No repaired/canonical/native source is ready for KB construction")
    outputs = [_build_source_units(config, source, stage, original, source_id) for source, stage, original, source_id in sources]
    return outputs[0]


def build_source_units(config: ProjectConfig, source_id: str) -> Path:
    """Build exactly one source index without touching existing KB files."""
    source = next((entry for entry in canonical_sources(config) if entry[3] == source_id), None)
    if source is None:
        raise FileNotFoundError(f"No repaired/canonical/native source is ready for {source_id}")
    canonical, stage, original, resolved_id = source
    return _build_source_units(config, canonical, stage, original, resolved_id)


def kb_ready(config: ProjectConfig) -> bool:
    sources = [entry for entry in canonical_sources(config) if source_policy(config.root, entry[3]).get("include_in_kb", True)]
    if not sources:
        return False
    return all((config.root / "sources" / "kb" / f"{source_id}.units.jsonl").exists() for _, _, _, source_id in sources)
