from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from .models import ProjectConfig


NATIVE_SUFFIXES = {".md", ".markdown", ".tex"}


def source_entries(config: ProjectConfig) -> list[tuple[Path, str]]:
    values = config.source_paths or ((config.source_path,) if config.source_path else ())
    ids = config.source_ids or tuple(Path(value).stem for value in values)
    return [
        (config.root / value, ids[index] if index < len(ids) else Path(value).stem)
        for index, value in enumerate(values)
    ]


def source_stem_key(path: Path) -> str:
    value = unicodedata.normalize("NFKC", path.stem).casefold().strip()
    return re.sub(r"[^\w]+", "", value, flags=re.UNICODE)


def native_companion(config: ProjectConfig, pdf: Path) -> tuple[Path, str] | None:
    key = source_stem_key(pdf)
    candidates = [
        (path, source_id)
        for path, source_id in source_entries(config)
        if path.suffix.lower() in NATIVE_SUFFIXES and source_stem_key(path) == key
    ]
    if not candidates:
        return None
    # Prefer authored TeX when both TeX and Markdown are present.
    return sorted(candidates, key=lambda item: (item[0].suffix.lower() != ".tex", item[0].as_posix()))[0]


def pdf_sources_requiring_ocr(config: ProjectConfig) -> list[tuple[Path, str]]:
    return [
        (path, source_id)
        for path, source_id in source_entries(config)
        if path.suffix.lower() == ".pdf" and native_companion(config, path) is None
    ]


def is_companion_pdf(config: ProjectConfig, path: Path) -> bool:
    return path.suffix.lower() == ".pdf" and native_companion(config, path) is not None
