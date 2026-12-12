from __future__ import annotations

import hashlib
import re
from pathlib import Path


FIGURE_INPUT_RE = re.compile(r"\\input\{(figures/[^}]+)\}")
IMAGE_INPUT_RE = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
CANONICAL_CHAPTER_HEADING_RE = re.compile(r"(?m)^###\s+(\d{2})\.\s+(\S.*)$")
LEGACY_CHINESE_CHAPTER_HEADING_RE = re.compile(r"(?m)^###\s+\u7b2c\s*0*(\d+)\s*\u7ae0\s+(\S.*)$")
LEGACY_NUMBERED_CHAPTER_HEADING_RE = re.compile(r"(?m)^###\s+(\d+)\.\s+(\S.*)$")


def find_chapter(root: Path, chapter: str) -> Path | None:
    matches = sorted((root / "chapters").glob(f"{chapter}*.tex"))
    return matches[0] if matches else None


def normalize_blueprint_chapter_headings(root: Path) -> int:
    """Migrate recognized chapter headings to `### NN. Title`."""
    path = root / "blueprint" / "stage1-blueprint.md"
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8")
    changed = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal changed
        changed += 1
        return f"### {int(match.group(1)):02d}. {match.group(2).strip()}"

    normalized = LEGACY_CHINESE_CHAPTER_HEADING_RE.sub(replace, text)
    normalized = LEGACY_NUMBERED_CHAPTER_HEADING_RE.sub(
        lambda match: match.group(0) if len(match.group(1)) == 2 else replace(match),
        normalized,
    )
    if normalized != text:
        path.write_text(normalized, encoding="utf-8")
    return changed


def canonical_blueprint_chapters(root: Path) -> list[tuple[int, str]]:
    path = root / "blueprint" / "stage1-blueprint.md"
    if not path.exists():
        return []
    return [
        (int(number), title.strip())
        for number, title in CANONICAL_CHAPTER_HEADING_RE.findall(path.read_text(encoding="utf-8"))
    ]


def canonical_blueprint_chapter_count(root: Path) -> int | None:
    chapters = canonical_blueprint_chapters(root)
    numbers = [number for number, _ in chapters]
    if not numbers:
        return None
    return numbers[-1] if numbers == list(range(1, numbers[-1] + 1)) else None


def planned_chapter_count(root: Path, configured: int | None = None) -> int | None:
    """Return the explicit chapter count or a contiguous count from the approved blueprint."""
    if configured is not None:
        return configured
    numbers: set[int] = set()
    blueprint = root / "blueprint" / "stage1-blueprint.md"
    if blueprint.exists():
        text = blueprint.read_text(encoding="utf-8")
        numbers.update(number for number, _ in canonical_blueprint_chapters(root))
        for pattern in (
            r"(?m)^#{2,6}\s+\u7b2c\s*0*(\d+)\s*\u7ae0(?:\s|$)",
            r"(?m)^#{2,6}\s+0*(\d+)\s*(?:[.)\u3001:]|\s)",
        ):
            numbers.update(int(value) for value in re.findall(pattern, text))
    if not numbers:
        budget = root / "blueprint" / "page-budget.md"
        if budget.exists():
            numbers.update(
                int(value)
                for value in re.findall(
                    r"(?m)^\|\s*(?:\u7b2c\s*)?0*(\d+)(?:\s*\u7ae0)?(?:\s+[^|]*)?\|",
                    budget.read_text(encoding="utf-8"),
                )
            )
    if not numbers:
        return None
    final = max(numbers)
    return final if numbers == set(range(1, final + 1)) else None


def claim_path(root: Path, chapter: str) -> Path:
    return root / "claims" / f"{chapter}.json"


def chapter_figure_paths(root: Path, chapter_file: Path | None) -> list[Path]:
    if chapter_file is None:
        return []
    paths: list[Path] = []
    for value in FIGURE_INPUT_RE.findall(chapter_file.read_text(encoding="utf-8")):
        path = root / value
        if not path.suffix:
            path = path.with_suffix(".tex")
        if path not in paths:
            paths.append(path)
    text = chapter_file.read_text(encoding="utf-8")
    for value in IMAGE_INPUT_RE.findall(text):
        raw = Path(value)
        bases = [root / raw, root / "images" / raw, root / "figures" / raw]
        candidates: list[Path] = []
        for base in bases:
            candidates.append(base)
            if not base.suffix:
                candidates.extend(base.with_suffix(suffix) for suffix in (".pdf", ".png", ".jpg", ".jpeg"))
        path = next((candidate for candidate in candidates if candidate.exists()), candidates[0])
        if path not in paths:
            paths.append(path)
    return paths


def fingerprint(root: Path, paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(set(paths), key=lambda item: item.as_posix()):
        try:
            relative = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            relative = path.as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes() if path.exists() else b"missing")
        digest.update(b"\0")
    return digest.hexdigest()


def chapter_fingerprint(root: Path, chapter: str) -> str:
    chapter_file = find_chapter(root, chapter)
    paths = [path for path in [chapter_file, claim_path(root, chapter)] if path is not None]
    paths.extend(chapter_figure_paths(root, chapter_file))
    return fingerprint(root, paths)


def outline_fingerprint(root: Path) -> str:
    """Fingerprint the artifacts shown to a reviewer before outline approval."""
    paths = [
        root / "blueprint" / "initialization-prompt.md",
        root / "blueprint" / "source-plan.json",
        root / "blueprint" / "stage1-blueprint.md",
        root / "blueprint" / "shared-contract.md",
        root / "blueprint" / "page-budget.md",
        root / "blueprint" / "bridge-ledger.md",
        root / "blueprint" / "figure-plan.md",
        root / "blueprint" / "reader-experience-plan.md",
    ]
    return fingerprint(root, paths)


def is_placeholder(path: Path | None) -> bool:
    if path is None or not path.exists():
        return True
    text = path.read_text(encoding="utf-8")
    return len(text.strip()) < 400 or "MATHBOOK_PLACEHOLDER" in text
