from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path


RESOURCE_ROOT = Path(__file__).parent / "resources" / "templates"


@dataclass(frozen=True)
class BookTemplate:
    template_id: str
    version: str
    document_class: str
    document_class_line: str
    preamble_input: str
    assets: tuple[str, ...]
    resource_root: Path


def registered_templates() -> dict[str, BookTemplate]:
    templates: dict[str, BookTemplate] = {}
    for manifest in sorted(RESOURCE_ROOT.glob("*/template.json")):
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        template_id = str(payload.get("id", "")).strip()
        assets = tuple(str(value) for value in payload.get("assets", []) if str(value))
        required = {
            "id": template_id,
            "version": str(payload.get("version", "")).strip(),
            "document_class": str(payload.get("document_class", "")).strip(),
            "document_class_line": str(payload.get("document_class_line", "")).strip(),
            "preamble_input": str(payload.get("preamble_input", "")).strip(),
        }
        missing = [name for name, value in required.items() if not value]
        if missing or not assets or template_id != manifest.parent.name:
            detail = ", ".join(missing or ["assets or directory/id match"])
            raise ValueError(f"Invalid template manifest {manifest}: {detail}")
        absent = [name for name in assets if not (manifest.parent / name).is_file()]
        if absent:
            raise ValueError(f"Invalid template manifest {manifest}: missing assets {', '.join(absent)}")
        templates[template_id] = BookTemplate(
            template_id=template_id,
            version=required["version"],
            document_class=required["document_class"],
            document_class_line=required["document_class_line"],
            preamble_input=required["preamble_input"],
            assets=assets,
            resource_root=manifest.parent,
        )
    return templates


def get_template(template_id: str) -> BookTemplate:
    templates = registered_templates()
    if template_id not in templates:
        available = ", ".join(sorted(templates)) or "none"
        raise ValueError(f"Unknown book template {template_id!r}; registered templates: {available}")
    return templates[template_id]


def ensure_book_template(root: Path, template_id: str) -> BookTemplate:
    spec = get_template(template_id)
    root.mkdir(parents=True, exist_ok=True)
    for name in spec.assets:
        destination = root / name
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(spec.resource_root / name, destination)

    book = root / "book.tex"
    if not book.exists():
        return spec
    text = book.read_text(encoding="utf-8")
    pattern = r"\\documentclass\s*(?:\[[^]]*\])?\s*\{[^{}]+\}"
    if re.search(pattern, text):
        text = re.sub(pattern, lambda _: spec.document_class_line, text, count=1)
    else:
        text = spec.document_class_line + "\n" + text
    input_pattern = rf"\\input\s*\{{\s*{re.escape(spec.preamble_input)}(?:\.tex)?\s*\}}"
    if not re.search(input_pattern, text):
        text = text.replace(
            spec.document_class_line,
            spec.document_class_line + f"\n\\input{{{spec.preamble_input}}}",
            1,
        )
    book.write_text(text, encoding="utf-8")
    return spec
