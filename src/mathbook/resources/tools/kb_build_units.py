#!/usr/bin/env python3
"""Build a lightweight JSONL unit index from repaired/canonical Markdown or native TeX.

The output is intentionally simple and dependency-free. It gives downstream
agents stable source anchors before any embedding/vector layer exists.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


PAGE_RE = re.compile(r"^<!--\s*page\s+(\d+)\s*-->\s*$", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
IMAGE_RE = re.compile(r"<img\s+[^>]*src=[\"']([^\"']+)[\"']", re.IGNORECASE)
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
TEX_HEADING_CMD_RE = re.compile(r"\\(part|chapter|section|subsection|subsubsection)\*?\s*\{")
TEX_IMAGE_RE = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
SOURCE_STAGES = {"repaired", "canonical", "native_md", "native_tex", "raw_ocr"}
TEX_HEADING_LEVELS = {
    "part": 1,
    "chapter": 1,
    "section": 2,
    "subsection": 3,
    "subsubsection": 4,
}


def iter_blocks(path: Path):
    page = None
    headings: list[str] = []
    block: list[tuple[int, str]] = []

    def flush():
        nonlocal block
        if not block:
            return None
        text = "\n".join(line for _, line in block).strip()
        start = block[0][0]
        end = block[-1][0]
        block = []
        if not text:
            return None
        return {
            "page": page,
            "heading": " > ".join(headings),
            "line_start": start,
            "line_end": end,
            "text": text,
        }

    lines = path.read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines, 1):
        page_match = PAGE_RE.match(line)
        heading_match = HEADING_RE.match(line)

        if page_match or heading_match or not line.strip():
            item = flush()
            if item:
                yield item

        if page_match:
            page = int(page_match.group(1))
            continue

        if heading_match:
            level = len(heading_match.group(1))
            title = heading_match.group(2).strip()
            headings = headings[: level - 1] + [title]
            block.append((idx, line))
            continue

        if line.strip():
            block.append((idx, line))

    item = flush()
    if item:
        yield item


def extract_braced(text: str, open_index: int) -> tuple[str, int] | None:
    if open_index >= len(text) or text[open_index] != "{":
        return None
    depth = 0
    start = open_index + 1
    idx = open_index
    while idx < len(text):
        char = text[idx]
        prev = text[idx - 1] if idx > 0 else ""
        if char == "{" and prev != "\\":
            depth += 1
        elif char == "}" and prev != "\\":
            depth -= 1
            if depth == 0:
                return text[start:idx], idx + 1
        idx += 1
    return None


def parse_texorpdfstring(text: str) -> str | None:
    prefix = r"\texorpdfstring"
    stripped = text.strip()
    if not stripped.startswith(prefix):
        return None
    first_open = stripped.find("{", len(prefix))
    first = extract_braced(stripped, first_open)
    if not first:
        return None
    second_open = stripped.find("{", first[1])
    second = extract_braced(stripped, second_open)
    if not second:
        return first[0]
    return second[0]


def clean_tex_title(text: str) -> str:
    text = parse_texorpdfstring(text) or text
    text = re.sub(r"\\textbackslash\s*", r"\\", text)
    text = re.sub(r"\\[a-zA-Z]+\*?(?:\s*\[[^\]]*\])?\s*\{([^{}]*)\}", r"\1", text)
    text = re.sub(r"\\[a-zA-Z]+\*?", "", text)
    text = text.replace(r"\{", "{").replace(r"\}", "}")
    return re.sub(r"\s+", " ", text).strip()


def parse_tex_heading(line: str) -> tuple[int, str] | None:
    match = TEX_HEADING_CMD_RE.search(line)
    if not match:
        return None
    arg = extract_braced(line, match.end() - 1)
    if not arg:
        return None
    level = TEX_HEADING_LEVELS[match.group(1)]
    return level, clean_tex_title(arg[0])


def is_ignorable_tex_line(line: str, in_document: bool) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith("%"):
        return True
    if not in_document:
        return True
    return bool(
        re.fullmatch(
            r"\\(begin|end)\{(?:document|titlepage|center|flushleft|flushright)\}|"
            r"\\(frontmatter|mainmatter|backmatter|tableofcontents|clearpage|newpage|maketitle)\*?",
            stripped,
        )
    )


def iter_tex_blocks(path: Path):
    headings: list[str] = []
    block: list[tuple[int, str]] = []
    in_document = False

    def flush():
        nonlocal block
        if not block:
            return None
        text = "\n".join(line for _, line in block).strip()
        start = block[0][0]
        end = block[-1][0]
        block = []
        if not text:
            return None
        return {
            "page": None,
            "heading": " > ".join(headings),
            "line_start": start,
            "line_end": end,
            "text": text,
        }

    lines = path.read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped == r"\begin{document}":
            in_document = True
            continue

        heading = parse_tex_heading(line)
        if heading or not stripped:
            item = flush()
            if item:
                yield item

        if heading:
            level, title = heading
            headings = headings[: level - 1] + [title]
            block.append((idx, line))
            continue

        if is_ignorable_tex_line(line, in_document):
            continue

        if stripped:
            block.append((idx, line))

    item = flush()
    if item:
        yield item


def iter_source_blocks(path: Path):
    suffix = path.suffix.lower()
    if suffix == ".tex":
        yield from iter_tex_blocks(path)
    else:
        yield from iter_blocks(path)


def classify(text: str) -> str:
    lower = text.lower()
    if re.search(r"\b(theorem|lemma|proposition|corollary)\b", lower) or re.search(
        r"定理|引理|命题|推论", text
    ):
        return "theorem"
    if re.search(r"\bdefinition\b", lower) or "定义" in text:
        return "definition"
    if re.search(r"\bexample\b", lower) or "例如" in text or "例" in text[:20]:
        return "example"
    if "$" in text or "\\[" in text or "\\(" in text:
        return "math"
    return "explanation"


def figures(text: str) -> list[str]:
    return IMAGE_RE.findall(text) + MD_IMAGE_RE.findall(text) + TEX_IMAGE_RE.findall(text)


def stable_id(source_id: str, line_start: int, text: str) -> str:
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
    return f"{source_id}-l{line_start}-{digest}"


def source_id_for(path: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9]+", "-", path.stem).strip("-").lower()
    return stem or "source"


def validate_inputs(paths: list[Path], source_stage: str, allow_raw_ocr: bool) -> None:
    if source_stage not in SOURCE_STAGES:
        allowed = ", ".join(sorted(SOURCE_STAGES))
        raise SystemExit(f"invalid --source-stage {source_stage!r}; expected one of: {allowed}")
    if source_stage == "raw_ocr" and not allow_raw_ocr:
        raise SystemExit(
            "refusing to build KB units from raw OCR. Run OCR repair first, or pass "
            "--allow-raw-ocr-for-test for a non-production/manual test artifact."
        )

    for path in paths:
        if not path.exists():
            raise SystemExit(f"input does not exist: {path}")
        if path.suffix.lower() == ".pdf":
            raise SystemExit(
                f"refusing PDF input: {path}. PDF sources must go through OCR raw -> "
                "OCR repair -> repaired/canonical Markdown before KB unit build."
            )
        suffix = path.suffix.lower()
        if suffix == ".tex" and source_stage != "native_tex":
            raise SystemExit(f"TeX input requires --source-stage native_tex: {path}")
        if suffix in {".md", ".markdown"} and source_stage == "native_tex":
            raise SystemExit(f"Markdown input cannot use --source-stage native_tex: {path}")
        if suffix not in {".md", ".markdown", ".tex"}:
            raise SystemExit(f"expected repaired/canonical Markdown or native TeX input, got: {path}")


def build(paths: list[Path], raw_root: str | None = None, source_stage: str = "repaired") -> list[dict]:
    units: list[dict] = []
    for path in paths:
        source_id = source_id_for(path)
        source_artifact = "tex" if path.suffix.lower() == ".tex" else "markdown"
        for block in iter_source_blocks(path):
            text = block["text"]
            unit = {
                "id": stable_id(source_id, block["line_start"], text),
                "source_file": path.as_posix(),
                "raw_source_file": raw_root or "",
                "source_stage": source_stage,
                "source_artifact": source_artifact,
                "page": block["page"],
                "heading": block["heading"],
                "kind": classify(text),
                "text": text,
                "figures": figures(text),
                "anchors": {
                    "line_start": block["line_start"],
                    "line_end": block["line_end"],
                },
            }
            units.append(unit)
    return units


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="repaired/canonical Markdown or native TeX files")
    parser.add_argument("-o", "--output", required=True, type=Path, help="output JSONL path")
    parser.add_argument("--raw-source-file", default="", help="optional raw source path recorded on each unit")
    parser.add_argument(
        "--source-stage",
        default="repaired",
        choices=sorted(SOURCE_STAGES),
        help="stage of the source; production PDF-derived inputs should be repaired/canonical",
    )
    parser.add_argument(
        "--allow-raw-ocr-for-test",
        action="store_true",
        help="allow raw OCR Markdown for manual tool tests only; do not use for production KB",
    )
    args = parser.parse_args()

    validate_inputs(args.inputs, args.source_stage, args.allow_raw_ocr_for_test)
    units = build(args.inputs, args.raw_source_file, args.source_stage)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as fh:
        for unit in units:
            fh.write(json.dumps(unit, ensure_ascii=False) + "\n")
    print(f"wrote {len(units)} unit(s) to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
