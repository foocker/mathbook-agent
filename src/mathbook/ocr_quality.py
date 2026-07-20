from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s*-->", re.IGNORECASE)
IMAGE_RE = re.compile(r"!\[[^]]*\]\(([^)]+)\)|\\includegraphics(?:\[[^]]*\])?\{([^{}]+)\}")
SPACED_LETTER_RE = re.compile(r"(?<![A-Za-z])(?:[A-Za-z]\s+){2,}[A-Za-z](?![A-Za-z])")


@dataclass(frozen=True)
class OCRQuality:
    passed: bool
    page_count: int
    page_lengths: tuple[int, ...]
    missing_images: tuple[str, ...]
    spaced_letter_candidates: int
    suspicious_characters: int
    reasons: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "status": "passed" if self.passed else "repair_required",
            "page_count": self.page_count,
            "page_lengths": list(self.page_lengths),
            "missing_images": list(self.missing_images),
            "spaced_letter_candidates": self.spaced_letter_candidates,
            "suspicious_characters": self.suspicious_characters,
            "reasons": list(self.reasons),
        }


def assess_markdown(text: str, images_dir: Path) -> OCRQuality:
    anchors = [int(value) for value in PAGE_RE.findall(text)]
    reasons: list[str] = []
    if not anchors:
        reasons.append("page anchors are missing")
    elif anchors != list(range(1, len(anchors) + 1)):
        reasons.append("page anchors are not sequential")
    matches = list(PAGE_RE.finditer(text))
    segments = [
        text[match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(text)]
        for index, match in enumerate(matches)
    ]
    page_lengths = tuple(len(re.sub(r"\s+", "", segment)) for segment in segments)
    if page_lengths and min(page_lengths) < 20:
        reasons.append("at least one page has too little recognized text")
    suspicious = text.count("\ufffd") + sum(1 for char in text if ord(char) < 9 or 13 < ord(char) < 32)
    if suspicious:
        reasons.append("replacement or control characters are present")
    spaced = SPACED_LETTER_RE.findall(text)
    if len(spaced) >= 3:
        reasons.append("split-letter OCR candidates are present")
    missing: list[str] = []
    for first, second in IMAGE_RE.findall(text):
        reference = (first or second).split("#", 1)[0].split("?", 1)[0].strip()
        if not reference or reference.startswith(("http://", "https://", "data:")):
            continue
        relative = Path(reference)
        candidates = [images_dir / relative]
        if relative.parts and relative.parts[0].lower() in {"images", "imgs"}:
            candidates.append(images_dir / Path(*relative.parts[1:]))
        if not any(candidate.exists() for candidate in candidates):
            missing.append(reference)
    if missing:
        reasons.append(f"{len(missing)} referenced OCR image(s) are missing")
    return OCRQuality(
        passed=not reasons,
        page_count=len(anchors),
        page_lengths=page_lengths,
        missing_images=tuple(sorted(set(missing))),
        spaced_letter_candidates=len(spaced),
        suspicious_characters=suspicious,
        reasons=tuple(reasons),
    )


def write_quality_report(path: Path, quality: OCRQuality) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(quality.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
