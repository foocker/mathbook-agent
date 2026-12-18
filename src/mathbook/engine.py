from __future__ import annotations

import json
import hashlib
import re
import subprocess
import sys
import shutil
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .artifacts import chapter_fingerprint, find_chapter, is_placeholder, normalize_blueprint_chapter_headings, outline_fingerprint, planned_chapter_count
from .biographies import biography_fingerprint, biography_prompt_settings, biography_stage
from .checks import book_template_check, cover_asset, kb_integrity_check, repair_integrity_check, style_contract_check, tex_lint_check
from .config import DEFAULT_SKILLS, load_config
from .gates import gate_status, set_gate_status, write_gate
from .experience import relevant_experience
from .issues import annotate_issue_resolution, load_issue_registry, parse_problem_inbox, write_issue_registry
from .kb import build_units, canonical_sources, kb_ready
from .initialization import source_policy
from .repair_rules import apply_repair_rules, matching_repair_rules
from .models import Check, ProjectConfig, ProjectStatus
from .modules import enabled_checks
from .ocr_quality import assess_markdown, write_quality_report
from .runner import run_agent
from .skills import SkillRegistry
from .source_routing import pdf_sources_requiring_ocr
from .source_audit import source_fingerprint, write_source_audit_summary


def _text_files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.rglob("*") if path.is_file() and path.suffix.lower() in {".md", ".markdown", ".tex"})


def _source_paths(config: ProjectConfig) -> list[Path]:
    values = config.source_paths or ((config.source_path,) if config.source_path else ())
    return [config.root / value for value in values]


def _source_entries(config: ProjectConfig) -> list[tuple[Path, str]]:
    paths = _source_paths(config)
    ids = config.source_ids or tuple(path.stem for path in paths)
    return [(path, ids[index] if index < len(ids) else path.stem) for index, path in enumerate(paths)]


def _pdf_sources(config: ProjectConfig) -> list[tuple[Path, str]]:
    return pdf_sources_requiring_ocr(config)


def _artifact_for_source(folder: Path, source_id: str, repaired: bool = False) -> Path | None:
    suffixes = {".md", ".markdown", ".tex"}
    candidates = [path for path in folder.rglob("*") if path.is_file() and path.suffix.lower() in suffixes]
    expected_stems = {source_id, f"{source_id}.repaired"} if repaired else {source_id}
    return next((path for path in sorted(candidates) if path.stem in expected_stems), None)


def _repair_artifact_complete(config: ProjectConfig, source_id: str) -> bool:
    """Only accept repaired OCR with valid pages, images, and no FIXME markers."""
    repaired = _artifact_for_source(config.root / "sources" / "repaired", source_id, repaired=True)
    reports = sorted((config.root / "sources" / "repaired").rglob(f"{source_id}.repair-report.json"))
    if repaired is None:
        return False
    # Keep the existing lifecycle for a missing report: source_integrity
    # should surface that incomplete artifact instead of silently routing it
    # back through OCR repair. A present report is the evidence we can use to
    # decide whether the artifact needs a repair retry.
    if not reports:
        return True
    try:
        report = json.loads(reports[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    try:
        text = repaired.read_text(encoding="utf-8")
    except OSError:
        return False
    return (
        report.get("page_sequence_ok") is True
        and not (report.get("missing_images") or [])
        and "FIXME-OCR" not in text
    )


def _raw_ocr_artifact(config: ProjectConfig, source_id: str) -> Path | None:
    for folder in ("ocr-raw", "raw-ocr"):
        artifact = _artifact_for_source(config.root / "sources" / folder, source_id)
        if artifact:
            return artifact
    return None


def _ocr_images_dir(config: ProjectConfig, source_id: str) -> Path:
    multi = len(pdf_sources_requiring_ocr(config)) > 1
    return config.root / "sources" / "ocr-images" / source_id if multi else config.root / "sources" / "ocr-images"


def _quality_report_for(config: ProjectConfig, source_id: str) -> Path | None:
    candidates = [
        config.root / "sources" / "canonical" / source_id / f"{source_id}.ocr-quality.json",
        config.root / "sources" / "canonical" / f"{source_id}.ocr-quality.json",
    ]
    return next((path for path in candidates if path.exists()), None)


def _promote_quality_ocr(config: ProjectConfig, source_id: str) -> bool:
    raw = _raw_ocr_artifact(config, source_id)
    if raw is None:
        return False
    quality = assess_markdown(raw.read_text(encoding="utf-8"), _ocr_images_dir(config, source_id))
    if not quality.passed:
        write_quality_report(config.root / "logs" / "ocr-quality" / f"{source_id}.json", quality)
        return False
    multi = len(pdf_sources_requiring_ocr(config)) > 1
    output_dir = config.root / "sources" / "canonical" / source_id if multi else config.root / "sources" / "canonical"
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"{source_id}.md"
    shutil.copy2(raw, output)
    images = _ocr_images_dir(config, source_id)
    if images.exists():
        shutil.copytree(images, output_dir / "images", dirs_exist_ok=True)
    write_quality_report(output_dir / f"{source_id}.ocr-quality.json", quality)
    return True


def _pending_pdf(config: ProjectConfig, stage: str) -> Path | None:
    for pdf, source_id in _pdf_sources(config):
        raw = _raw_ocr_artifact(config, source_id)
        canonical = _artifact_for_source(config.root / "sources" / "canonical", source_id, repaired=True)
        if stage == "ocr_extract" and not raw:
            return pdf
        if stage == "ocr_repair" and raw and not (canonical or _repair_artifact_complete(config, source_id)):
            return pdf
    return None


def _pdf_stage(config: ProjectConfig) -> str:
    pdfs = _pdf_sources(config)
    if not pdfs:
        return "ready"
    for _, source_id in pdfs:
        if not _raw_ocr_artifact(config, source_id):
            repaired = _artifact_for_source(config.root / "sources" / "repaired", source_id, repaired=True)
            canonical = _artifact_for_source(config.root / "sources" / "canonical", source_id, repaired=True)
            if not (repaired or canonical):
                return "ocr_extract"
    for _, source_id in pdfs:
        canonical = _artifact_for_source(config.root / "sources" / "canonical", source_id, repaired=True)
        if canonical or _repair_artifact_complete(config, source_id):
            continue
        return "ocr_repair"
    return "ready"


def _skill_checks(config: ProjectConfig) -> list[Check]:
    return SkillRegistry(config).checks(config)


def _required_skill_checks(config: ProjectConfig, capability: str) -> list[Check]:
    availability = SkillRegistry(config).availability(config, capability)
    if availability.available:
        return []
    return [Check(f"required_skill_{capability}", "block", availability.message)]


def _style_references(config: ProjectConfig) -> list[Path]:
    folder = config.root / "sources" / "style-reference"
    references = sorted(path for path in folder.glob("*") if path.is_file())
    for canonical, _, _, source_id in canonical_sources(config):
        if source_policy(config.root, source_id).get("include_for_style", False) and canonical not in references:
            references.append(canonical)
    return references


def _next_serial_chapter(config: ProjectConfig) -> str:
    final = planned_chapter_count(config.root, config.chapter_count)
    if final is None:
        return ""
    calibration = {int(value) for value in config.calibration_chapters}
    for number in range(1, final + 1):
        if number in calibration:
            continue
        chapter = f"{number:02d}"
        if is_placeholder(find_chapter(config.root, chapter)):
            return chapter
    return ""


def _pending_image_requests(config: ProjectConfig) -> list[Path]:
    requests = sorted((config.root / ".mathbook" / "image-requests").glob("*.md"))
    review_path = config.root / "logs" / "image-reviews.json"
    try:
        reviews = json.loads(review_path.read_text(encoding="utf-8")).get("reviews", {}) if review_path.exists() else {}
    except json.JSONDecodeError:
        reviews = {}
    pending: list[Path] = []
    for request in requests:
        output = config.root / "images" / f"{request.stem}.png"
        if not output.exists():
            pending.append(request)
            continue
        key = output.relative_to(config.root).as_posix()
        review = reviews.get(key, {})
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        prompt = config.root / str(review.get("prompt", "")) if review.get("prompt") else None
        if (
            review.get("status") not in {"passed", "waived"}
            or review.get("sha256") != digest
            or not prompt
            or not prompt.exists()
        ):
            pending.append(request)
    return pending


def _figure_request_metadata(request: Path) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for line in request.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*-\s*(Mode|Output|Source asset)\s*:\s*`?([^`]+?)`?\s*$", line, re.IGNORECASE)
        if match:
            metadata[match.group(1).lower().replace(" ", "_")] = match.group(2).strip()
    return metadata


def _figure_request_mode(request: Path) -> str:
    return _figure_request_metadata(request).get("mode", "redraw").lower().replace("_", "-")


def _figure_request_output(config: ProjectConfig, request: Path) -> Path:
    relative = _figure_request_metadata(request).get("output", f"figures/{request.stem}.tex")
    output = (config.root / relative).resolve()
    try:
        output.relative_to(config.root.resolve())
    except ValueError as exc:
        raise ValueError(f"figure request output escapes the book repository: {relative}") from exc
    return output


def _figure_request_stage(config: ProjectConfig) -> tuple[str, list[Path]]:
    requests = sorted((config.root / ".mathbook" / "figure-requests").glob("*.md"))
    if not requests:
        return "", []
    authoring: list[Path] = []
    for request in requests:
        figure = _figure_request_output(config, request)
        if not figure.exists():
            authoring.append(request)
    if authoring:
        return "figure_authoring", authoring
    return "", []


def inspect(config: ProjectConfig) -> ProjectStatus:
    root = config.root
    checks: list[Check] = _skill_checks(config)
    if not config.project_setup_complete:
        checks.append(Check("project_setup", "block", "confirm the project features in interactive Studio before running any content stage"))
        return ProjectStatus(
            "project_setup",
            "review the template, creative features, and chapter review gates in Studio",
            tuple(checks),
            source=config.source_path,
        )
    if config.modules.get("book_template", True):
        template_check = book_template_check(root, config.template)
        checks.append(template_check)
        if template_check.status == "block":
            return ProjectStatus(
                "template_setup",
                f"install and wire the registered {config.template} book template",
                tuple(checks),
                source=config.source_path,
            )
    pdf_stage = _pdf_stage(config)
    if pdf_stage == "ocr_extract":
        pending = _pending_pdf(config, "ocr_extract")
        checks.extend(_required_skill_checks(config, "ocr_extract"))
        checks.append(Check("ingestion", "block", "PDF has no raw OCR Markdown under sources/ocr-raw/ (legacy sources/raw-ocr/ is also accepted)"))
        return ProjectStatus("ocr_extract", "produce raw OCR Markdown and extracted images", tuple(checks), source=str(pending or config.source_path))
    if pdf_stage == "ocr_repair":
        pending = _pending_pdf(config, "ocr_repair")
        checks.extend(_required_skill_checks(config, "ocr_repair"))
        checks.append(Check("ingestion", "block", "raw OCR exists but repaired/canonical text is missing"))
        return ProjectStatus("ocr_repair", "repair OCR Markdown into canonical text", tuple(checks), source=str(pending or config.source_path))

    if config.modules.get("source_integrity", True):
        repair_check = repair_integrity_check(config)
        checks.append(repair_check)
        if repair_check.status == "block":
            return ProjectStatus("source_integrity", "repair or validate OCR artifacts before indexing", tuple(checks), source=config.source_path)

    if not kb_ready(config):
        checks.extend(_required_skill_checks(config, "kb"))
        checks.append(Check("kb", "block", "local KB units are missing"))
        return ProjectStatus("kb_build", "build local KB units", tuple(checks), source=config.source_path)

    kb_check = kb_integrity_check(config)
    checks.append(kb_check)
    if kb_check.status == "block":
        return ProjectStatus("kb_integrity", "repair or rebuild invalid KB indexes", tuple(checks), source=config.source_path)

    source_gate = root / "logs" / "human-gates" / "source.md"
    # Legacy gates may predate source fingerprints. They remain readable for
    # compatibility; any KB rebuild below invalidates their approval.
    source_status = gate_status(source_gate)
    if source_status == "approved" and source_gate.exists() and re.search(
        r"^Artifact-Fingerprint:\s*[0-9a-f]{64}",
        source_gate.read_text(encoding="utf-8"),
        flags=re.IGNORECASE | re.MULTILINE,
    ):
        source_status = gate_status(source_gate, source_fingerprint(config))
    checks.append(Check("source_gate", "pass" if source_status == "approved" else "block", source_status))
    if source_status != "approved":
        return ProjectStatus("source_review", "review and approve source gate", tuple(checks), source=config.source_path)

    if _style_references(config):
        style_check = style_contract_check(config)
        checks.append(style_check)
    else:
        style_check = None
    if style_check and style_check.status == "block":
        checks.extend(_required_skill_checks(config, "style"))
        return ProjectStatus("style_calibration", "extract and calibrate the style constitution", tuple(checks), source=config.source_path)

    outline_gate = root / "logs" / "human-gates" / "outline.md"
    outline_status = gate_status(outline_gate, outline_fingerprint(root))
    checks.append(Check("outline_gate", "pass" if outline_status == "approved" else "block", outline_status))
    if outline_status != "approved":
        return ProjectStatus("outline_review", "prepare/review outline", tuple(checks), source=config.source_path)

    figure_stage, pending_figures = _figure_request_stage(config) if config.modules.get("figures", True) else ("", [])
    if pending_figures:
        if _figure_request_mode(pending_figures[0]) == "redraw":
            checks.extend(_required_skill_checks(config, "math_figures"))
        checks.append(Check("figure_requests", "block", f"{len(pending_figures)} A-track figure request(s) are pending at {figure_stage}"))
        return ProjectStatus(figure_stage, "prepare the next A-track figure asset", tuple(checks), source=config.source_path)

    image_spec = (config.skills or {}).get("decorative_images")
    pending_images = _pending_image_requests(config)
    if pending_images and image_spec and image_spec.enabled:
        checks.extend(_required_skill_checks(config, "decorative_images"))
        checks.append(Check("image_requests", "block", f"{len(pending_images)} enabled B-track image request(s) are pending"))
        return ProjectStatus("decorative_image", "generate the next decorative raster image", tuple(checks), source=config.source_path)

    if "01" not in config.calibration_chapters:
        chapter01 = find_chapter(root, "01")
        if chapter01 and not is_placeholder(chapter01):
            chapter_checks = enabled_checks(config, "01")
            checks.extend(chapter_checks)
            if any(check.status == "block" for check in chapter_checks):
                return ProjectStatus(
                    "chapter_01_quality",
                    "resolve Chapter 01 quality blockers without a human approval gate",
                    tuple(checks),
                    current_chapter="01",
                    source=config.source_path,
                )

    calibration = {int(value) for value in config.calibration_chapters}
    if calibration:
        for number in range(1, max(calibration) + 1):
            chapter = f"{number:02d}"
            chapter_file = find_chapter(root, chapter)
            if number not in calibration:
                if is_placeholder(chapter_file):
                    return ProjectStatus("serial_ready", f"draft Chapter {chapter}", tuple(checks), current_chapter=chapter, source=config.source_path)
                continue
            if is_placeholder(chapter_file):
                checks.extend(enabled_checks(config, chapter))
                return ProjectStatus(f"chapter_{chapter}_draft", f"draft Chapter {chapter}", tuple(checks), current_chapter=chapter, source=config.source_path)
            phase = "first-chapter" if chapter == "01" else "chapter"
            gate = root / "logs" / "human-gates" / f"{phase}-{chapter}.md"
            status = gate_status(gate, chapter_fingerprint(root, chapter))
            chapter_checks = enabled_checks(config, chapter)
            checks.extend(chapter_checks)
            checks.append(Check(f"chapter_{chapter}_gate", "pass" if status == "approved" else "block", status))
            if status != "approved" or any(check.status == "block" for check in chapter_checks):
                return ProjectStatus(f"chapter_{chapter}_review", f"review Chapter {chapter}", tuple(checks), current_chapter=chapter, source=config.source_path)

    next_chapter = _next_serial_chapter(config)
    final_chapter_count = planned_chapter_count(root, config.chapter_count)
    if final_chapter_count is not None and not next_chapter:
        book_checks = enabled_checks(config)
        checks.extend(book_checks)
        by_name = {check.name: check for check in book_checks}
        stage_order = [
            ("biography", "biography_review", "plan, insert, and review biography material"),
            ("consistency", "consistency_review", "run a whole-book consistency pass"),
            ("afterword", "afterword", "draft or refine the backmatter afterword"),
            ("qr", "qr_review", "add and verify the configured reader follow-up graphic"),
            ("cover", "cover_authoring" if cover_asset(root) is None else "cover_review", "author or visually review the cover"),
        ]
        for module, stage, action in stage_order:
            check = by_name.get(module)
            if config.modules.get(module, module == "consistency") and check and check.status == "block":
                if module == "biography":
                    stage, _ = biography_stage(config)
                return ProjectStatus(stage, action, tuple(checks), source=config.source_path)
        if any(check.status == "block" for check in book_checks):
            return ProjectStatus("publication_review", "resolve remaining publication checks", tuple(checks), source=config.source_path)
        return ProjectStatus("complete", "all configured chapters and publication modules are complete", tuple(checks), source=config.source_path)
    if not next_chapter:
        checks.extend(enabled_checks(config))
    action = f"draft Chapter {next_chapter}" if next_chapter else "draft the next requested/planned chapter"
    return ProjectStatus("serial_ready", action, tuple(checks), current_chapter=next_chapter, source=config.source_path)


def _write_blueprint_scaffold(root: Path) -> None:
    values = {
        "stage1-blueprint.md": (
            "# Stage 1 Blueprint\n\n"
            "<!-- Chapter headings MUST use exactly: ### NN. Title (for example, ### 01. Foundations). "
            "Use two-digit contiguous numbering starting at 01. -->\n\n"
            "- Main spine:\n- Reader contract:\n- Chapter sequence:\n"
        ),
        "shared-contract.md": "# Shared Contract\n\n- Terminology:\n- Notation:\n- Analogy boundaries:\n",
        "bridge-ledger.md": "# Bridge Ledger\n\n| Chapter | Opens with | Hands to next |\n|---|---|---|\n",
        "page-budget.md": "# Page Budget\n\n| Chapter | Target pages | Core concept |\n|---|---:|---|\n",
        "reader-experience-plan.md": (
            "# Reader Experience Plan\n\n"
            "Choose expressive and pedagogical devices where they serve the reader and the chapter. "
            "There is no quota and no requirement to use every device. The model owns these editorial decisions.\n\n"
            "| Chapter | Device and placement | Reader purpose | Source or validation need |\n"
            "|---|---|---|---|\n"
        ),
    }
    for name, text in values.items():
        path = root / "blueprint" / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")


def _write_chapter_workspace(root: Path, chapter: str) -> Path:
    path = root / "chapters" / f"{chapter}-draft.tex"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"\\chapter{{Chapter {int(chapter)}}}\n\n% MATHBOOK_PLACEHOLDER: replace through mathbook run.\n",
            encoding="utf-8",
        )
    claims = root / "claims" / f"{chapter}.json"
    if not claims.exists():
        claims.parent.mkdir(parents=True, exist_ok=True)
        claims.write_text(json.dumps({"chapter": chapter, "claims": []}, indent=2) + "\n", encoding="utf-8")
    book = root / "book.tex"
    if book.exists():
        relative = path.relative_to(root).with_suffix("").as_posix()
        text = book.read_text(encoding="utf-8")
        if not re.search(rf"\\(?:include|input)\s*\{{\s*{re.escape(relative)}\s*\}}", text):
            insertion = f"\\include{{{relative}}}\n\n"
            marker = "\\backmatter"
            text = text.replace(marker, insertion + marker, 1) if marker in text else text.replace("\\end{document}", insertion + "\\end{document}", 1)
            book.write_text(text, encoding="utf-8")
    return path


def _query_terms(text: str) -> set[str]:
    english_stopwords = {
        "about", "also", "and", "are", "chapter", "from", "into", "its", "more",
        "section", "some", "that", "the", "their", "there", "these", "this", "those",
        "through", "with", "begin", "displaystyle", "end", "eqref", "frac", "hspace",
        "label", "left", "mathbb", "mathcal", "mathbf", "mathrm", "operatorname", "quad",
        "ref", "right", "text", "vspace",
    }
    chinese_stopwords = {
        "本章", "本书", "本节", "一个", "一些", "以及", "介绍", "可以", "其中",
        "内容", "因此", "对于", "如果", "我们", "相关", "这个", "这些", "通过",
        "进行", "需要", "问题",
    }
    function_chars = set("的了和与及在是有把被而或且")
    terms = {
        token.lstrip("\\").lower()
        for token in re.findall(r"\\[A-Za-z]+|[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)*", text)
        if len(token.lstrip("\\")) >= 3 and token.lstrip("\\").lower() not in english_stopwords
    }
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        if 2 <= len(run) <= 10 and run not in chinese_stopwords and not function_chars.intersection(run):
            terms.add(run)
        for size in (2, 3):
            terms.update(
                gram
                for index in range(len(run) - size + 1)
                if (gram := run[index : index + size]) not in chinese_stopwords
                and not function_chars.intersection(gram)
            )
    return terms


def _chapter_blueprint_section(root: Path, chapter: str) -> str:
    path = root / "blueprint" / "stage1-blueprint.md"
    if not path.exists():
        return ""
    number = str(int(chapter)) if chapter.isdigit() else chapter
    text = path.read_text(encoding="utf-8")
    match = re.search(
        rf"(?ms)^###\s+0*{re.escape(number)}(?:\.|\s).*?(?=^###\s+\d|\Z)",
        text,
    )
    return match.group(0).strip() if match else ""


def _chapter_source_unit_ids(root: Path, chapter: str) -> set[str]:
    texts = [_chapter_blueprint_section(root, chapter)]
    for path in (root / "claims" / f"{chapter}.json", find_chapter(root, chapter)):
        if path and path.exists():
            texts.append(path.read_text(encoding="utf-8")[:32000])
    unit_ids = re.findall(
        r"\b(?:unit-[0-9a-f]+|[a-z0-9][a-z0-9_-]*-l\d+-[0-9a-f]{10})\b",
        "\n".join(texts),
        flags=re.IGNORECASE,
    )
    return set(unit_ids)


def _iter_kb_units(root: Path):
    for index in sorted((root / "sources" / "kb").glob("*.units.jsonl")):
        try:
            handle = index.open("r", encoding="utf-8")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    unit = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(unit, dict):
                    yield index.name, unit


def _unit_term_score(unit: dict, terms: set[str]) -> int:
    heading = str(unit.get("heading", "")).lower()
    body = str(unit.get("text", "")).lower()
    heading_words = set(re.findall(r"[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*", heading))
    body_words = set(re.findall(r"[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*", body))
    score = 0
    for term in terms:
        if term.isascii():
            in_heading = term in heading_words
            in_body = term in body_words
        else:
            in_heading = term in heading
            in_body = term in body
        weight = min(5, len(term))
        if in_heading:
            score += 4 * weight
        elif in_body:
            score += weight
    return score


def _chapter_kb_context(root: Path, chapter: str, limit: int = 10) -> str:
    limit = max(0, limit)
    if limit == 0:
        return ""
    explicit_ids = _chapter_source_unit_ids(root, chapter)
    exact: list[tuple[str, dict]] = []
    scored: list[tuple[int, str, dict]] = []
    matched_ids: set[str] = set()
    query_parts = [_chapter_blueprint_section(root, chapter)]
    chapter_file = find_chapter(root, chapter)
    if chapter_file:
        try:
            with chapter_file.open("r", encoding="utf-8") as handle:
                query_parts.append(handle.read(4000))
        except OSError:
            pass
    chapter_number = str(int(chapter)) if chapter.isdigit() else chapter
    for name in ("source-map.md", "narrative-arc.md", "page-budget.md"):
        path = root / "blueprint" / name
        if not path.exists():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        matching = [
            line for line in lines
            if re.search(rf"(?:^|\|)\s*0*{re.escape(chapter_number)}(?:\s|--|\|)", line)
        ]
        query_parts.extend(matching)
    terms = _query_terms("\n".join(part for part in query_parts if part))

    for index_name, unit in _iter_kb_units(root):
        unit_id = str(unit.get("id", ""))
        if unit_id in explicit_ids:
            exact.append((index_name, unit))
            matched_ids.add(unit_id)
        elif terms:
            score = _unit_term_score(unit, terms)
            if score:
                scored.append((score, index_name, unit))

    warning = ""
    missing_ids = explicit_ids - matched_ids
    if missing_ids:
        requested = ", ".join(sorted(missing_ids)[:8])
        warning = f"来源索引警告：未找到明确引用的单元 ID：{requested}。不要引用缺失的 ID。"

    if not terms:
        exact.sort(key=lambda item: (item[0], str(item[1].get("id", ""))))
        context = _format_kb_units(exact[:limit])
        return f"{warning}\n\n{context}" if warning and context else context or warning

    selected = sorted(scored, key=lambda item: (-item[0], item[1], str(item[2].get("id", ""))))[:limit]
    exact.sort(key=lambda item: (item[0], str(item[1].get("id", ""))))
    if explicit_ids:
        selected_units = exact[:limit]
        if missing_ids:
            selected_units.extend(
                (index_name, unit)
                for _, index_name, unit in selected[: max(0, limit - len(selected_units))]
            )
    else:
        selected_units = [(index_name, unit) for _, index_name, unit in selected]
    context = _format_kb_units(selected_units)
    if warning and context:
        return f"{warning}\n以下包含已命中的明确引用及当前章节的相关候选，请逐条核实后使用。\n\n{context}"
    return context or warning


def _format_kb_units(selected: list[tuple[str, dict]]) -> str:
    blocks: list[str] = []
    for index_name, unit in selected:
        text = str(unit.get("text", "")).strip()
        if len(text) > 1800:
            text = text[:1750].rstrip() + "\n[... clipped ...]"
        anchors = unit.get("anchors") if isinstance(unit.get("anchors"), dict) else {}
        line_start = anchors.get("line_start", unit.get("line_start"))
        line_end = anchors.get("line_end", unit.get("line_end"))
        location = []
        if unit.get("page") is not None:
            location.append(f"page {unit['page']}")
        if line_start is not None:
            line_range = str(line_start) if line_end in (None, line_start) else f"{line_start}-{line_end}"
            location.append(f"lines {line_range}")
        details = [str(unit.get("source_stage", "")).strip(), ", ".join(location)]
        details = [item for item in details if item]
        source_detail = f" ({' | '.join(details)})" if details else ""
        blocks.append(
            f"### {unit.get('id', '')} ({index_name})\n"
            f"Heading: {unit.get('heading', '')}\n"
            f"Source: {unit.get('source_file', '')}{source_detail}\n\n{text}"
        )
    return "\n\n".join(blocks)


def _compile_book(config: ProjectConfig, stage: str) -> None:
    book = config.root / "book.tex"
    if not book.exists():
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run_dir = config.root / ".mathbook" / "builds" / f"{stamp}-{stage}"
    run_dir.mkdir(parents=True, exist_ok=False)
    command = "latexmk -xelatex -interaction=nonstopmode -halt-on-error book.tex"
    completed = subprocess.run(command, cwd=config.root, shell=True, text=True, encoding="utf-8", errors="replace", capture_output=True)
    (run_dir / "stdout.log").write_text(completed.stdout, encoding="utf-8")
    (run_dir / "stderr.log").write_text(completed.stderr, encoding="utf-8")
    (run_dir / "status.json").write_text(json.dumps({
        "status": "completed" if completed.returncode == 0 else "failed",
        "command": command,
        "returncode": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if completed.returncode:
        raise subprocess.CalledProcessError(completed.returncode, command)


def _afterword_template() -> Path:
    return Path(__file__).parent / "resources" / "defaults" / "afterword-template.tex"


def _prepare_afterword_workspace(config: ProjectConfig) -> Path:
    """Expose chapter prose to the afterword writer without exposing assets."""
    workspace = Path(tempfile.mkdtemp(prefix="mathbook-afterword-"))
    chapters = workspace / "chapters"
    chapters.mkdir()
    source_chapters = config.root / "chapters"
    if source_chapters.exists():
        for path in sorted(source_chapters.glob("*.tex")):
            if path.name != "99-afterword.tex":
                shutil.copy2(path, chapters / path.name)
    template = _afterword_template()
    if template.exists():
        shutil.copy2(template, chapters / "99-afterword.tex")
    blueprint = workspace / "blueprint"
    blueprint.mkdir()
    # These are text-only planning inputs.  In particular, do not copy the
    # source plan, KB, OCR output, images, or the real book root.
    for name in ("shared-contract.md", "page-budget.md"):
        path = config.root / "blueprint" / name
        if path.exists():
            shutil.copy2(path, blueprint / name)
    (workspace / "chapter-map.md").write_text(_book_chapter_map(config.root), encoding="utf-8")
    (workspace / "AGENTS.md").write_text(
        "# Scoped afterword workspace\n\n"
        "Read only the TeX files under chapters/ and the text planning files here.\n"
        "Write only chapters/99-afterword.tex. Do not inspect parent directories, "
        "source books, OCR, KB, images, or run Git.\n",
        encoding="utf-8",
    )
    return workspace


def run_afterword_scoped(config: ProjectConfig, instruction: str = "", agent_command: str = "") -> None:
    """Write the afterword in a text-only workspace and copy back one file."""
    workspace = _prepare_afterword_workspace(config)
    try:
        prompt = (
            "# Standalone MathBook afterword\n\n"
            f"Book title: {config.title}\n\n"
            "Read the complete chapter TeX files under `chapters/` to understand the book's route. "
            "Use `chapter-map.md`, the shared contract, and the provided `chapters/99-afterword.tex` "
            "template as the required structure. Adapt only the first three paragraphs inside "
            "`MATHBOOK-ADAPT-START/END`: the production note, the book's mathematical route, "
            "and the reader's next step. Keep paragraphs 4, 5, 6, and 7 plus the QR block "
            "unchanged.\n\n"
            "You may edit exactly `chapters/99-afterword.tex`; do not edit any other file. "
            "Do not enumerate or read parent directories, source books, OCR/KB files, or any "
            "image directory. Do not create figures or inspect images. Keep the protected QR "
            "block if present; the host program will verify and wire it. Do not run Git.\n"
        )
        if instruction:
            prompt += f"\nHuman instruction:\n{instruction}\n"
        run_agent(config, prompt, "afterword-scoped", agent_command, workdir=workspace)
        produced = workspace / "chapters" / "99-afterword.tex"
        if not produced.exists() or "\\chapter" not in produced.read_text(encoding="utf-8"):
            raise FileNotFoundError("scoped afterword agent did not produce chapters/99-afterword.tex")
        template = _afterword_template().read_text(encoding="utf-8")
        produced_text = produced.read_text(encoding="utf-8")
        protected = re.compile(
            r"% MATHBOOK-FOLLOW-UP-START.*?% MATHBOOK-FOLLOW-UP-END",
            flags=re.DOTALL,
        )
        template_block = protected.search(template)
        if template_block:
            if protected.search(produced_text):
                produced_text = protected.sub(lambda _match: template_block.group(0), produced_text, count=1)
            else:
                produced_text = produced_text.rstrip() + "\n\n" + template_block.group(0) + "\n"
            produced.write_text(produced_text, encoding="utf-8")
        target = config.root / "chapters" / "99-afterword.tex"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(produced, target)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def ensure_afterword_wiring(config: ProjectConfig, qr_path: str = "images/shu-yu-qr.jpg") -> None:
    """Wire the standalone afterword and insert the explicit follow-up image."""
    afterword = config.root / "chapters" / "99-afterword.tex"
    if not afterword.exists():
        raise FileNotFoundError(afterword)
    text = afterword.read_text(encoding="utf-8")
    if "MATHBOOK-FOLLOW-UP-START" in text and qr_path:
        protected = re.compile(
            r"(% MATHBOOK-FOLLOW-UP-START.*?\\includegraphics(?:\[[^]]*\])?\{)([^{}]+)(\}.*?% MATHBOOK-FOLLOW-UP-END)",
            flags=re.DOTALL,
        )
        text = protected.sub(lambda match: match.group(1) + qr_path + match.group(3), text, count=1)
        afterword.write_text(text, encoding="utf-8")
    elif qr_path:
        text += (
            "\n\n% MATHBOOK-FOLLOW-UP-START\n"
            "\\begin{center}\n\\vspace{1.2em}\n"
            f"\\includegraphics[width=0.38\\textwidth]{{{qr_path}}}\n\n"
            "\\vspace{0.6em}\n\\small 微信扫码关注：\\textbf{数语 ShuYu}\n"
            "\\end{center}\n% MATHBOOK-FOLLOW-UP-END\n"
        )
        afterword.write_text(text, encoding="utf-8")
    book = config.root / "book.tex"
    if book.exists():
        book_text = book.read_text(encoding="utf-8")
        include = r"\include{chapters/99-afterword}"
        if include not in book_text:
            if r"\backmatter" not in book_text:
                book_text = book_text.replace(r"\end{document}", "\\backmatter\n" + include + "\n\\end{document}", 1)
            else:
                book_text = book_text.replace(r"\backmatter", "\\backmatter\n" + include, 1)
            book.write_text(book_text, encoding="utf-8")


def _book_chapter_map(root: Path) -> str:
    rows: list[str] = []
    for path in sorted((root / "chapters").glob("[0-9]*.tex")):
        text = path.read_text(encoding="utf-8")
        title = re.search(r"\\chapter\*?\{([^{}]+)\}", text)
        sections = re.findall(r"\\section\*?\{([^{}]+)\}", text)
        row = f"- {path.name}: {title.group(1) if title else '(untitled)'}"
        if sections:
            row += " | " + " / ".join(sections[:8])
        rows.append(row)
    return "\n".join(rows) or "- No chapters found."


def _chapter_blueprint_context(root: Path, chapter: str) -> list[Path | tuple[str, str]]:
    context: list[Path | tuple[str, str]] = []
    section = _chapter_blueprint_section(root, chapter)
    if section:
        context.append(("blueprint/stage1-blueprint.md (current chapter only)", section))
    for name in ("page-budget.md", "bridge-ledger.md", "figure-plan.md", "reader-experience-plan.md"):
        path = root / "blueprint" / name
        if not path.exists():
            continue
        number = str(int(chapter)) if chapter.isdigit() else chapter
        lines = path.read_text(encoding="utf-8").splitlines()
        matched = [line for line in lines if re.search(rf"(?:^|\|)\s*(?:A\d+\s*\|\s*)?0*{re.escape(number)}(?:\.|\s|\|)", line)]
        if matched:
            context.append((f"blueprint/{name} (current chapter rows)", "\n".join(matched)))
    shared = root / "blueprint" / "shared-contract.md"
    if shared.exists():
        context.append(shared)
    style = root / "blueprint" / "style-reference.md"
    if style.exists():
        context.append(style)
    return context


def _task_prompt(config: ProjectConfig, status: ProjectStatus, instruction: str = "") -> str:
    root = config.root
    chapter = status.current_chapter
    editorial = config.editorial_features
    stories_enabled = editorial.get("stories", True)
    quotations_enabled = editorial.get("quotations", True)
    artwork_search_enabled = editorial.get("web_artwork_search", True)
    figures_enabled = config.modules.get("figures", True)
    art_spec = (config.skills or {}).get("decorative_images", DEFAULT_SKILLS["decorative_images"])
    generated_images_enabled = art_spec.enabled
    artwork_spec = (config.skills or {}).get("artwork_search", DEFAULT_SKILLS["artwork_search"])
    artwork_available = SkillRegistry(config).availability(config, "artwork_search")
    if not artwork_spec.enabled:
        artwork_search_enabled = False
    if artwork_search_enabled and artwork_available.available:
        artwork_policy = "Search permitted web image-search tools for suitable artwork before using generated decorative imagery."
    elif artwork_search_enabled:
        artwork_policy = f"Web artwork search was selected but is currently unavailable ({artwork_available.message}). Do not claim that a search was completed."
    else:
        artwork_policy = "Web artwork search is disabled. Use only provided source assets for artistic images."
    parts = [
        "# MathBook Task",
        "",
        f"Book: {config.title}",
        f"Stage: {status.stage}",
        f"Action: {status.next_action}",
        "",
        "Rules:",
        f"- Keep the root TeX product on the registered {config.template} template; do not replace its class or preamble wiring.",
        "- Do not invent unsupported mathematical or historical claims.",
        "- Update claims/NN.json for factual and mathematical claims.",
        ("- For each A-track figure, choose source-reuse, annotated-source, or redraw. Use editable OpenTikZ diagrams for precise mathematical structure when appropriate."
         if figures_enabled else "- Mathematical figure production is disabled for this project. Do not create new figure requests or diagram assets."),
        f"- {artwork_policy} Prefer visually strong, high-resolution artworks or archival images from reliable institutions with clear reuse rights. Generated imagery is a fallback only when enabled and no suitable reusable artwork exists.",
        "- For every externally sourced image, record its creator, title, date when available, institution or collection, direct source URL, license evidence, access date, and exact local asset. Do not reproduce images with unclear rights.",
        ("- Keep every figure asset hash-reviewed and record provenance. TikZ fragments additionally require standalone compilation."
         if figures_enabled else "- Do not create new figure assets while mathematical figure production is disabled."),
        "- Preserve serial continuity and the product's own blueprint.",
        "- Follow source roles and constraints from the project initialization prompt; do not invent a universal source policy.",
        "- Treat the active project's problems.md and current deterministic checks as authoritative. Historical repair experience is advisory and may only be applied after the same symptom is verified in the current artifact.",
        "- When a page budget is configured, meet it through substantive material appropriate to the project's reader contract (for example explanations, examples, proofs, exercises, or figures where requested), never through blank space, repeated prose, or typography changes.",
        "- Write chapter prose directly in TeX, keep one chapter per file, and wire it into book.tex.",
        "- Do not introduce topic-specific structure that is absent from the product repository.",
    ]
    feature_lines = [
        f"- Stories and sourced historical anecdotes {'enabled' if stories_enabled else 'disabled'}.",
        f"- Exact, attributed quotations {'enabled' if quotations_enabled else 'disabled'}.",
        f"- Web artwork search {'enabled' if artwork_search_enabled else 'disabled'}.",
        f"- Mathematical figures and OpenTikZ {'enabled' if figures_enabled else 'disabled'}.",
        f"- AI-generated decorative images {'enabled' if generated_images_enabled else 'disabled'}.",
        f"- Structured biography inserts {'enabled' if config.modules.get('biography', False) else 'disabled'}.",
        f"- Book cover workflow {'enabled' if config.modules.get('cover', False) else 'disabled'}.",
        f"- Afterword and reader QR workflow {'enabled' if config.modules.get('afterword', False) and config.modules.get('qr', False) else 'disabled'}.",
        f"- Chapter 01 human review {'required' if '01' in config.calibration_chapters else 'skipped by user choice'}.",
        f"- Chapter 02 human review {'available' if '02' in config.optional_review_chapters else 'not selected'}.",
    ]
    parts.extend(["", "## Project-start choices", f"Book template: {config.template}.", *feature_lines])
    parts.append("Use these choices consistently. Do not add a disabled feature. Enabled expressive devices should receive a meaningful place in the reader-experience plan when the sources and subject support them. Never fabricate material to satisfy a selection.")
    stage_contracts = {
        "source_integrity": "Repair only the deterministic corruption markers reported for canonical/native text. For a native source with a companion PDF, recover missing notation from targeted PDF passages. Preserve anchors and image references; do not advance while unresolved question-mark runs, replacement characters, FIXME-OCR markers, or missing images remain.",
        "kb_integrity": "Rebuild or repair indexes for exactly the sources whose source plan sets include_in_kb=true. Use repaired/canonical text, never raw OCR; style routing is independent.",
        "source_review": "Use logs/source-audit.json as the authoritative deterministic evidence. Rewrite only logs/human-gates/source.md as a concise review of text integrity, KB provenance, source roles, missing material, and rights/attribution boundaries. Leave Status pending when no blocker is found, or revise/rejected when action is required.",
        "outline_review": "Build or revise the complete Stage 1 route and review packet. In blueprint/stage1-blueprint.md every chapter heading must use exactly `### NN. Title`, with two-digit contiguous numbering starting at `01` (for example `### 01. From arrows`). Do not use `### Chapter 1`, `### \u7b2c 1 \u7ae0`, tables, or any other chapter-heading syntax. The `Status:` line in logs/human-gates/outline.md is immutable agent input: never add, remove, or change it. In particular, preserve an `approved` value that appears while the role is running because it is a concurrent human decision.",
        "chapter_01_quality": "Repair only the reported deterministic Chapter 01 blockers. Preserve supported content, claims, and figures. This is an automated quality repair stage and does not require human approval.",
        "consistency_review": "Audit the complete book for notation, terminology, cross-references, chapter continuity, duplicated labels, and structural wiring. Make focused corrections without changing the book's scope.",
        "biography_plan": "Read the bundled biography skill and create only blueprint/biography-plan.json. Plan the complete unique person set across the whole book before editing any chapter. Reconcile existing biography blocks, choose only chapter-relevant people, and cite factual sources.",
        "biography_insert": "Read the bundled biography skill and apply the already-valid whole-book plan. Insert each person exactly once using the project's configured format, add stable markers, and write a current plan-hash-bound logs/biography-ledger.json. Do not change the selected people while inserting.",
        "biography_review": "Audit the completed biography blocks, factual sources, relevance, length, formatting, and no-repeat ledger. Leave logs/human-gates/biography.md pending for human approval.",
        "afterword": "Draft chapters/99-afterword.tex in the scoped text-only workspace. You may read complete chapter TeX bodies for the summary, but do not enumerate or read source books, KB/OCR outputs, or image directories.",
        "qr_review": "Add or repair only the explicitly supplied reader follow-up/QR block in chapters/99-afterword.tex. Use only the exact path or destination in the human instruction. Do not search source/OCR/image directories, invent a destination, or generate an unverified code.",
        "cover_authoring": "Create an editable cover asset according to the project cover brief, wire it through the registered template, and produce a PNG preview. Keep mathematical diagrams verifiable and avoid fake formulas.",
        "cover_review": "Render the current cover, inspect its PNG, and report defects. Do not mark the human visual review passed yourself.",
    }
    if status.stage in stage_contracts:
        parts.extend(["", "Stage contract:", stage_contracts[status.stage]])
    if status.stage == "outline_review":
        parts.extend([
            "",
            "## Reader experience decisions",
            "",
            "Complete `blueprint/reader-experience-plan.md` for every planned chapter. For each enabled feature, name at least one appropriate chapter and record its reader purpose, placement, and sourcing needs. If none of the chapters can use an enabled feature responsibly, write `none` and explain why. Mark disabled features as disabled. Do not fabricate material, impose per-chapter quotas, or repeat one device mechanically.",
            "",
            "Use the plan to give each chapter a purposeful reader experience while preserving the book's argument, source boundaries, and evolving narrative arc.",
        ])
    if status.stage == "outline_review" or status.stage.endswith("_draft") or status.stage == "serial_ready" or status.stage in {"consistency_review", "afterword"}:
        parts.extend([
            "",
            "## Editorial craft and voice",
            "",
            "Use editorial judgment for placement and style within the user's project-start feature choices. Preserve the reader contract and chapter purpose, and avoid repetitive devices.",
            "Keep every selected quotation exact and verifiable, with reliable attribution and a source. If its wording or attribution cannot be verified, paraphrase with a citation or omit it. Keep factual and historical details traceable.",
            "Give every illustration or activity a clear reader purpose. Separate artistic imagery from precise mathematical diagrams. Make puzzles and games solvable, state their rules, and provide an answer or explanation in an appropriate location. Keep knowledge cards concise and connected to the chapter argument.",
            "Preserve a distinctive authorial voice. Apply the project style constitution and representative samples where present, while varying chapter openings and expressive devices to fit the actual content.",
        ])
    if status.stage.startswith("biography_"):
        parts.extend(["", "## Project biography settings", "", biography_prompt_settings(config)])
    actionable_checks = [check for check in status.checks if check.status in {"block", "warn"}]
    if actionable_checks:
        parts.extend(["", "## Current deterministic checks", ""])
        parts.extend(f"- {check.status.upper()} {check.name}: {check.message}" for check in actionable_checks)
    if instruction:
        parts.extend(["", "Human instruction:", instruction])
    capability_by_stage = {
        "ocr_extract": "ocr_extract",
        "ocr_repair": "ocr_repair",
        "kb_build": "kb",
        "style_calibration": "style",
        "decorative_image": "decorative_images",
        "biography_plan": "biographies",
        "biography_insert": "biographies",
        "biography_review": "biographies",
    }
    capability = capability_by_stage.get(status.stage)
    if status.stage in {"figure_authoring", "figure_review"}:
        _, figure_requests = _figure_request_stage(config)
        if figure_requests and _figure_request_mode(figure_requests[0]) == "redraw":
            capability = "math_figures"
    if capability:
        registry = SkillRegistry(config)
        availability = registry.availability(config, capability)
        if availability.available:
            action = registry.action(config, capability, status.stage)
            adapter_instructions = action.instructions
            adapter_resource = action.resource
        else:
            # Keep a useful task prompt available when a local runtime
            # is absent. The status and deterministic checks still expose the
            # blocker, and the prompt must not imply that the tool can run.
            adapter_instructions = (
                f"{capability} adapter is unavailable: {availability.message}. "
                "Do not claim to have executed, rendered, or validated this capability. "
                "Prepare only work that can be completed safely without the missing runtime."
            )
            adapter_resource = availability.resource
        parts.extend(["", "## Capability adapter", "", adapter_instructions])
        if adapter_resource:
            parts.append(f"Read and follow: {adapter_resource.as_posix()}")
    if status.stage in {"figure_authoring", "figure_review"}:
        _, requests = _figure_request_stage(config)
        if requests:
            request = requests[0]
            parts.extend(["", f"## {request.relative_to(root).as_posix()}", "", request.read_text(encoding="utf-8")])
            figure_mode = _figure_request_mode(request)
            figure_output = _figure_request_output(config, request).relative_to(root).as_posix()
        else:
            figure_mode = "redraw"
            figure_output = "figures/<request-stem>.tex"
        if status.stage == "figure_authoring":
            if figure_mode == "redraw":
                parts.extend([
                    "",
                    "Authoring contract:",
                    f"- Author exactly `{figure_output}` and its standalone wrapper.",
                    "- Plan the visual hierarchy, layout, labels, and color roles before drawing. Keep the mathematical meaning exact.",
                    "- Compile the standalone wrapper, render a preview, inspect it visually, and fix clipping, collisions, unreadable labels, weak contrast, or unbalanced spacing before stopping.",
                    "- Do not stop at a successful compile. Re-render after corrections until the preview is ready. Use a temporary preview path and do not write logs/figure-reviews.json or update claims in this stage.",
                    "- Do not inspect or author any other pending figure request. Stop after this figure is visually checked.",
                ])
            else:
                parts.extend([
                    "",
                    "Source-asset contract:",
                    f"- This request uses `{figure_mode}`. Prepare exactly `{figure_output}` from the declared source asset; do not invoke OpenTikZ or invent a replacement composition.",
                    "- Preserve the mathematical content and labels. Crop or annotate only when the request explicitly uses annotated-source mode.",
                    "- Append a provenance record to logs/figure-provenance.json with source id, source page/figure, original extracted path, output path, and mode.",
                    "- Do not inspect any other pending request; stop after this asset and provenance record exist.",
                ])
        if status.stage == "figure_review":
            parts.extend([
                "",
                "Review contract:",
                f"- Review exactly `{figure_output}`. Compile/render it first only when it is a TeX fragment; a raster source asset is already its own preview.",
                "- Inspect the preview with the host image-viewing tool before marking it passed.",
                f"- Record logs/figure-reviews.json using the `{figure_output}` key, current SHA-256, status passed/waived, and preview path.",
                "- Any source edit makes the old review stale.",
            ])
    if status.stage == "decorative_image":
        requests = _pending_image_requests(config)
        if requests:
            request = requests[0]
            parts.extend(["", f"## {request.relative_to(root).as_posix()}", "", request.read_text(encoding="utf-8")])
            parts.extend([
                "",
                "Decorative image contract:",
                f"- Save the final prompt under logs/image-prompts/{request.stem}.md.",
                f"- Save the actual PNG as images/{request.stem}.png; a prompt without a PNG does not complete the request.",
                "- Inspect the PNG and record logs/image-reviews.json with the images/<id>.png key, current SHA-256, status passed/waived, and prompt path.",
                "- Do not place formulas, proof steps, precise diagrams, or factual data in this image.",
            ])
    chapter_revision = "Role: chapter-reviser" in instruction
    if status.stage in {"figure_authoring", "figure_review"}:
        compact_context = [root / "blueprint" / "shared-contract.md", root / "preamble.tex"]
        for path in compact_context:
            if path.exists():
                parts.extend(["", f"## {path.relative_to(root).as_posix()}", "", path.read_text(encoding="utf-8")[:6000]])
    elif status.stage == "source_review":
        parts.extend([
            "",
            "## Strict source-review scope",
            "",
            "`logs/source-audit.json` contains the complete deterministic inventory for this review. Do not recursively enumerate the project, source trees, `.mathbook/`, PDFs, KB files, or image directories. Do not recompute hashes, run status/lint commands, or perform full-PDF extraction. Read another source passage only when the audit summary identifies a specific inconsistency that requires one targeted check. Write only `logs/human-gates/source.md`.",
        ])
        for relative in (
            "blueprint/initialization-prompt.md",
            "blueprint/source-plan.json",
            "logs/source-audit.json",
            "logs/human-gates/source.md",
        ):
            path = root / relative
            if path.exists():
                parts.extend(["", f"## {relative}", "", path.read_text(encoding="utf-8")[:30000]])
    elif status.stage == "outline_review":
        parts.extend([
            "",
            "## Human-gate concurrency contract",
            "",
            "You may update the review findings in `logs/human-gates/outline.md`, but the existing `Status:` line is immutable. Never set it to approved, and never revert an approved value to pending/revise/rejected. A status change observed during this run is a concurrent human decision and must be preserved exactly.",
        ])
        for path in sorted((root / "blueprint").glob("*.md")):
            if path.exists():
                parts.extend(["", f"## {path.relative_to(root).as_posix()}", "", path.read_text(encoding="utf-8")[:12000]])
    elif status.stage == "source_integrity":
        parts.extend([
            "",
            "## Strict source-integrity scope",
            "",
            "Use the sample lines to identify the exact registered source, then scan only that file for every occurrence of the reported marker types and repair them in one pass. Do not recursively enumerate source or image directories, do not run whole-project audits, and do not edit gates or outlines. When a companion PDF is available, extract only the pages/passages needed to recover the reported notation.",
        ])
        for relative in ("blueprint/initialization-prompt.md", "blueprint/source-plan.json"):
            path = root / relative
            if path.exists():
                parts.extend(["", f"## {relative}", "", path.read_text(encoding="utf-8")[:16000]])
    elif status.stage in {"afterword", "qr_review"}:
        parts.extend([
            "",
            "## Strict workspace scope",
            "",
            "The compact chapter map below is the complete whole-book summary input. Do not open chapter bodies, source books, KB units, OCR outputs, or enumerate images.",
        ])
        for relative in (
            "blueprint/initialization-prompt.md",
            "blueprint/stage1-blueprint.md",
            "blueprint/shared-contract.md",
            "chapters/99-afterword.tex",
        ):
            path = root / relative
            if path.exists():
                parts.extend(["", f"## {relative}", "", path.read_text(encoding="utf-8")[:12000]])
    elif chapter_revision and chapter:
        parts.extend([
            "",
            "## Strict workspace scope",
            "",
            "The relevant chapter artifacts and source units are embedded below. Do not recursively enumerate the project root, `sources/`, or `.mathbook/`; do not list OCR images. Read another file only when its exact relative path is already named by the current chapter, claim ledger, or a source-reuse figure request.",
        ])
        for item in _chapter_blueprint_context(root, chapter):
            if isinstance(item, tuple):
                label, text = item
                parts.extend(["", f"## {label}", "", text[:12000]])
            elif item.exists():
                parts.extend(["", f"## {item.relative_to(root).as_posix()}", "", item.read_text(encoding="utf-8")[:12000]])
    elif chapter and (status.stage.endswith("_draft") or status.stage == "serial_ready"):
        parts.extend(["", "## Scoped chapter context", ""])
        initialization = root / "blueprint" / "initialization-prompt.md"
        if initialization.exists():
            parts.extend(["", "## blueprint/initialization-prompt.md", "", initialization.read_text(encoding="utf-8")[:8000]])
        for item in _chapter_blueprint_context(root, chapter):
            if isinstance(item, tuple):
                label, text = item
                parts.extend(["", f"## {label}", "", text[:12000]])
            elif item.exists():
                parts.extend(["", f"## {item.relative_to(root).as_posix()}", "", item.read_text(encoding="utf-8")[:12000]])
    else:
        for path in sorted((root / "blueprint").glob("*.md")):
            if path.exists():
                parts.extend(["", f"## {path.relative_to(root).as_posix()}", "", path.read_text(encoding="utf-8")[:12000]])
    if status.stage in {"consistency_review", "biography_plan", "biography_insert", "biography_review", "afterword", "qr_review", "cover_authoring", "cover_review"}:
        parts.extend(["", "## Book chapter map", "", _book_chapter_map(root)])
    if chapter:
        previous_number = int(chapter) - 1 if chapter.isdigit() else 0
        previous = find_chapter(root, f"{previous_number:02d}") if previous_number > 0 else None
        if previous:
            previous_text = previous.read_text(encoding="utf-8")
            if len(previous_text) > 7000:
                previous_text = previous_text[:1200].rstrip() + "\n\n[... middle omitted ...]\n\n" + previous_text[-4800:].lstrip()
            parts.extend(["", f"## Previous chapter: {previous.relative_to(root).as_posix()}", "", previous_text])
        current = find_chapter(root, chapter)
        if current:
            parts.extend(["", f"## {current.relative_to(root).as_posix()}", "", current.read_text(encoding="utf-8")[:24000]])
        claims = root / "claims" / f"{chapter}.json"
        if claims.exists():
            parts.extend(["", f"## {claims.relative_to(root).as_posix()}", "", claims.read_text(encoding="utf-8")[:16000]])
        kb_context = _chapter_kb_context(root, chapter)
        if kb_context:
            parts.extend(["", "## Relevant source-anchored KB units", "", kb_context])
    experience_query = "\n".join([
        status.stage,
        status.next_action,
        instruction,
        *[check.message for check in status.checks],
        find_chapter(root, chapter).read_text(encoding="utf-8")[:4000]
        if chapter and find_chapter(root, chapter) else "",
    ])
    try:
        experience = relevant_experience(config, experience_query)
    except (OSError, ValueError):
        experience = ""
    if experience:
        parts.extend(["", "## Historical repair experience", "", experience])
    if status.stage == "repair" and instruction:
        parts.extend([
            "",
            "## Current case priority",
            "",
            instruction,
            "",
            "Resolve this current problems.md issue. Use historical experience only after verifying that it matches the current artifact.",
        ])
    return "\n".join(parts).rstrip() + "\n"


def _role_prompt(config: ProjectConfig, status: ProjectStatus, role: str, instruction: str = "") -> str:
    contracts = {
        "outline-planner": "Build or revise the complete Stage 1 route from all repaired KB sources and the reader contract.",
        "writer": "Draft or revise the chapter as publication TeX and update its claim ledger.",
        "chapter-reviser": (
            "Apply the human review instruction to the current chapter, updating its prose, claims, and figure requests without changing unrelated chapters. "
            "If the human explicitly identifies a book-wide recurring problem, record that project-specific constraint in the appropriate existing blueprint contract or figure plan so later chapters inherit it; do not convert local feedback into universal MathBook policy. "
            "For missing figures, request or create pedagogically necessary A-track geometry figures and wire only assets that satisfy the existing provenance and review contract. "
            "Treat the decision already recorded in blueprint/figure-plan.md as authoritative: when it is redraw, create an original diagram without browsing OCR/source image directories; only locate a specific source image for source-reuse or annotated-source. "
            "Work from the current chapter, its claim ledger, its explicit blueprint section, its existing chapter figures, and the source units embedded in this prompt. Do not recursively enumerate the workspace, sources/, or .mathbook/, and do not list OCR image assets."
        ),
        "claim-reviewer": "Audit every mathematical/factual claim against local KB units; repair traceability without polishing style.",
        "pedagogy-critic": "Repair the reader path, motivation, examples, formal detail, practice material, and chapter bridge wherever the project reader contract calls for them.",
        "style-editor": "Apply only style rules whose scope fits the current passage. Audit applicable rules point by point, correct specific mismatches without flattening the author's voice, and preserve mathematical content and source meaning. Keep style feedback separate from correctness and pedagogy. Do not copy distinctive exemplar wording or import facts from style samples.",
        "figure-planner": "Identify useful figures under the project's selected figure and artwork-search settings. Choose source-reuse, annotated-source, or redraw only when figure production is enabled. Record rights, provenance, and the exact local asset for external images. Do not use uncertain-rights images. Use editable redraws for precise mathematical structure.",
        "source-reviewer": "Review the bounded deterministic source-audit summary, source roles, gaps, and rights boundaries; do not repeat inventory work or scan source/media trees.",
        "afterword-writer": "Write or revise the optional afterword from complete chapter TeX bodies in the scoped workspace. Do not enumerate or read source books, KB/OCR outputs, or image directories; preserve explicitly protected follow-up copy.",
        "cover-designer": "Design and implement an editable cover according to the project cover brief and registered template, with no fake mathematics.",
        "book-editor": "Run a focused whole-book consistency and delivery pass without expanding scope.",
        "historian": "Prepare sourced mathematician/history material and mark unresolved facts instead of inventing them.",
    }
    role_instruction = contracts.get(role, f"Execute the {role} responsibility for this stage.")
    combined = f"Role: {role}\nRole contract: {role_instruction}"
    if role == "figure-planner":
        editorial = config.editorial_features
        search_enabled = editorial.get("web_artwork_search", True)
        artwork_search = SkillRegistry(config).availability(config, "artwork_search")
        if search_enabled and artwork_search.available:
            action = SkillRegistry(config).action(config, "artwork_search", "figure planning")
            combined += (
                "\n\nArtwork search is enabled. Search the provided source assets and this adapter before selecting decorative art.\n"
                f"{action.instructions}\n"
                f"Read and follow: {action.resource.as_posix() if action.resource else '(unavailable)'}\n"
                "Search with `& $env:MATHBOOK_PYTHON -m mathbook.artwork_search --query \"<focused topic and visual subject>\" --limit 12 --min-width 1400 --save-results .mathbook/artwork-search/<descriptive-name>.json --json`. Compare titles, creators, dates, descriptions, dimensions, collection credits, and license status before choosing a result. "
                "Download only a selected high-resolution result marked reusable with `& $env:MATHBOOK_PYTHON -m mathbook.artwork_search --results-file .mathbook/artwork-search/<descriptive-name>.json --download-result <one-based result number> --output images/artwork/<descriptive-name>.jpg --json`. This uses the exact saved result set and writes a sidecar attribution record. "
                "Save the query, selected record, rights evidence, and local asset with the figure provenance."
            )
        elif search_enabled:
            combined += f"\n\nWeb artwork search was selected but is unavailable: {artwork_search.message}. Do not claim it was performed."
        else:
            combined += "\n\nWeb artwork search is disabled. Use only provided source assets for artistic imagery. Do not invoke the search tool."
    if instruction:
        combined += f"\n\nAdditional human instruction:\n{instruction}"
    return _task_prompt(config, status, combined)


def _run_role_chain(
    config: ProjectConfig,
    status: ProjectStatus,
    roles: tuple[str, ...],
    agent_command: str,
    instruction: str = "",
) -> None:
    for role in roles:
        if role == "figure-planner" and not config.modules.get("figures", True):
            continue
        run_agent(config, _role_prompt(config, status, role, instruction), f"{status.stage}-{role}", agent_command)


def _invalidate_source_gate(config: ProjectConfig, reason: str) -> None:
    gate = config.root / "logs" / "human-gates" / "source.md"
    if not gate.exists():
        return
    set_gate_status(gate, "pending", reason)


def run_next(
    config: ProjectConfig,
    agent_command: str = "",
    chapter: str = "",
    instruction: str = "",
    roles: tuple[str, ...] | None = None,
    force_stage: str = "",
) -> ProjectStatus:
    status = inspect(config)
    root = config.root
    if status.stage == "project_setup":
        return status
    if force_stage:
        actions = {
            "cover_authoring": "author the standalone cover",
            "cover_review": "review the standalone cover",
            "afterword": "write the standalone afterword",
            "qr_review": "add or verify the explicitly configured QR block",
        }
        if force_stage not in actions:
            raise ValueError(f"unsupported forced workflow stage: {force_stage}")
        status = ProjectStatus(force_stage, actions[force_stage], status.checks, source=config.source_path)
    if status.stage == "ocr_extract":
        if SkillRegistry(config).availability(config, "ocr_extract").available:
            _run_ocr_extract(config)
        else:
            _write_skill_task(config, status, instruction)
        return inspect(config)
    if status.stage == "template_setup":
        from .templates import ensure_book_template

        ensure_book_template(config.root, config.template)
        return inspect(config)
    if status.stage == "ocr_repair":
        effective_command = agent_command or config.agent.command
        if not effective_command:
            _write_skill_task(config, status, instruction)
            return inspect(config)
        _run_agent_ocr_repair(config, effective_command)
        return inspect(config)
    if status.stage == "afterword":
        effective_command = agent_command or config.agent.command
        if not effective_command:
            _write_skill_task(config, status, instruction)
            return inspect(config)
        run_afterword_scoped(config, instruction, effective_command)
        return inspect(config)
    if status.stage == "qr_review":
        qr_path = "images/shu-yu-qr.jpg"
        match = re.search(r"(?:path|destination)\s*:\s*`([^`]+)`", instruction, flags=re.IGNORECASE)
        if match:
            qr_path = match.group(1).strip()
        ensure_afterword_wiring(config, qr_path)
        _compile_book(config, status.stage)
        return inspect(config)
    if status.stage == "kb_build":
        SkillRegistry(config).action(config, "kb", "kb_build")
        build_units(config)
        _invalidate_source_gate(config, "KB rebuilt; source review must be repeated.")
        return inspect(config)
    if status.stage == "kb_integrity":
        SkillRegistry(config).action(config, "kb", "kb_integrity")
        build_units(config)
        _invalidate_source_gate(config, "KB rebuilt; source review must be repeated.")
        return inspect(config)
    if status.stage == "source_integrity":
        effective_command = agent_command or config.agent.command
        if not effective_command:
            _write_skill_task(config, status, instruction)
            return inspect(config)
        run_agent(config, _task_prompt(config, status, instruction), status.stage, effective_command)
        return inspect(config)
    if status.stage == "source_review":
        gate = root / "logs" / "human-gates" / "source.md"
        if not gate.exists():
            write_gate(gate, config.title, "source", source_fingerprint(config))
        else:
            # A source gate without the current input fingerprint is stale.
            # This keeps repaired/rebuilt sources from inheriting an old approval.
            current_fingerprint = source_fingerprint(config)
            if gate_status(gate, current_fingerprint) == "stale":
                set_gate_status(gate, "pending", "Source or KB inputs changed; source review is required again.")
        write_source_audit_summary(config)
        effective_command = agent_command or config.agent.command
        if effective_command:
            _run_role_chain(config, status, roles or config.source_review_roles, effective_command, instruction)
        return inspect(config)
    if status.stage == "outline_review":
        _write_blueprint_scaffold(root)
        gate = root / "logs" / "human-gates" / "outline.md"
        current_fingerprint = outline_fingerprint(root)
        if not gate.exists():
            write_gate(gate, config.title, "outline", current_fingerprint)
        elif gate_status(gate, current_fingerprint) == "stale":
            set_gate_status(gate, "pending", "Reviewed outline artifacts changed; review the current version again.")
        effective_command = agent_command or config.agent.command
        if effective_command:
            _run_role_chain(config, status, roles or config.outline_roles, effective_command, instruction)
        normalize_blueprint_chapter_headings(root)
        return inspect(config)
    if status.stage in {"consistency_review", "biography_plan", "biography_insert", "biography_review", "afterword", "qr_review", "cover_authoring", "cover_review"}:
        if status.stage == "biography_review":
            gate = root / "logs" / "human-gates" / "biography.md"
            if not gate.exists():
                write_gate(gate, config.title, "biography", biography_fingerprint(root))
        effective_command = agent_command or config.agent.command
        if not effective_command:
            _write_skill_task(config, status, instruction)
            return inspect(config)
        defaults = {
            "consistency_review": config.consistency_roles,
            "biography_review": config.biography_roles,
            "biography_plan": ("historian",),
            "biography_insert": config.biography_roles,
            "afterword": config.afterword_roles,
            "qr_review": ("afterword-writer",),
            "cover_authoring": config.cover_roles,
            "cover_review": ("cover-designer",),
        }
        _run_role_chain(config, status, roles or defaults[status.stage], effective_command, instruction)
        if status.stage in {"consistency_review", "biography_insert", "afterword", "qr_review", "cover_authoring", "cover_review"}:
            _compile_book(config, status.stage)
        return inspect(config)
    if status.stage == "chapter_01_quality":
        effective_command = agent_command or config.agent.command
        if not effective_command:
            _write_skill_task(config, status, instruction)
            return inspect(config)
        _run_role_chain(config, status, roles or config.chapter_roles, effective_command, instruction)
        _compile_book(config, status.stage)
        return inspect(config)
    if status.stage in {"style_calibration", "figure_authoring", "figure_review", "decorative_image"}:
        if not (agent_command or config.agent.command):
            _write_skill_task(config, status, instruction)
            return inspect(config)
        prompt = _task_prompt(config, status, instruction)
        run_agent(config, prompt, status.stage, agent_command)
        return inspect(config)
    if status.stage.endswith("_draft"):
        _write_chapter_workspace(root, status.current_chapter)
    elif status.stage == "serial_ready" and (chapter or status.current_chapter):
        target = (chapter or status.current_chapter).zfill(2)
        _write_chapter_workspace(root, target)
        status = ProjectStatus(f"chapter_{target}_draft", f"draft Chapter {target}", status.checks, current_chapter=target, source=status.source)
    elif status.stage == "serial_ready":
        return status

    effective_command = agent_command or config.agent.command
    if not effective_command:
        task_dir = root / ".mathbook" / "tasks"
        task_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (task_dir / f"{stamp}-{status.stage}.md").write_text(_task_prompt(config, status, instruction), encoding="utf-8")
        return inspect(config)

    if status.stage.endswith("_draft"):
        _run_role_chain(config, status, roles or config.chapter_roles, effective_command, instruction)
        _compile_book(config, status.stage)
    else:
        prompt = _task_prompt(config, status, instruction)
        run_agent(config, prompt, status.stage, agent_command)
    refreshed = inspect(config)
    if status.current_chapter in config.calibration_chapters and not is_placeholder(find_chapter(root, status.current_chapter)):
        quality_blocks = [
            check for check in refreshed.checks
            if check.status == "block" and check.name != f"chapter_{status.current_chapter}_gate"
        ]
        if not quality_blocks:
            phase = "first-chapter" if status.current_chapter == "01" else "chapter"
            gate = root / "logs" / "human-gates" / f"{phase}-{status.current_chapter}.md"
            write_gate(gate, config.title, "chapter", chapter_fingerprint(root, status.current_chapter))
            refreshed = inspect(config)
    return refreshed


def draft_chapter_once(
    config: ProjectConfig,
    chapter: str,
    agent_command: str = "",
    instruction: str = "",
    roles: tuple[str, ...] | None = None,
    force: bool = False,
) -> ProjectStatus:
    """Draft one explicit chapter without treating earlier pending chapter gates as approval."""
    target = chapter.zfill(2)
    baseline = inspect(config)
    if baseline.stage == "project_setup":
        raise ValueError("Complete interactive project setup in Studio before drafting chapters")
    required_gates = {check.name: check.status for check in baseline.checks}
    if required_gates.get("source_gate") != "pass" or required_gates.get("outline_gate") != "pass":
        raise ValueError("source and outline gates must be approved before batch chapter drafting")

    existing = find_chapter(config.root, target)
    if existing and not is_placeholder(existing) and not force:
        if target in config.calibration_chapters:
            gate = config.root / "logs" / "human-gates" / f"{'first-chapter' if target == '01' else 'chapter'}-{target}.md"
            if not gate.exists():
                write_gate(gate, config.title, "chapter", chapter_fingerprint(config.root, target))
        return inspect(config)

    _write_chapter_workspace(config.root, target)
    status = ProjectStatus(
        f"chapter_{target}_draft",
        f"draft Chapter {target}",
        baseline.checks,
        current_chapter=target,
        source=baseline.source or config.source_path,
    )
    effective_command = agent_command or config.agent.command
    if not effective_command:
        task_dir = config.root / ".mathbook" / "tasks"
        task_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (task_dir / f"{stamp}-{status.stage}.md").write_text(_task_prompt(config, status, instruction), encoding="utf-8")
        return inspect(config)

    _run_role_chain(config, status, roles or config.chapter_roles, effective_command, instruction)
    _compile_book(config, status.stage)
    chapter_file = find_chapter(config.root, target)
    if chapter_file and not is_placeholder(chapter_file) and target in config.calibration_chapters:
        phase = "first-chapter" if target == "01" else "chapter"
        gate = config.root / "logs" / "human-gates" / f"{phase}-{target}.md"
        if not gate.exists():
            write_gate(gate, config.title, "chapter", chapter_fingerprint(config.root, target))
    return inspect(config)


def _run_ocr_extract(config: ProjectConfig) -> None:
    spec = config.skills.get("ocr_extract")
    command = spec.command if spec else ""
    pdf = _pending_pdf(config, "ocr_extract")
    if pdf is None:
        return
    source_id = next((item_id for item_pdf, item_id in _pdf_sources(config) if item_pdf == pdf), pdf.stem)
    multi = len(_pdf_sources(config)) > 1
    raw_dir = config.root / "sources" / "ocr-raw" / source_id if multi else config.root / "sources" / "ocr-raw"
    images_dir = config.root / "sources" / "ocr-images" / source_id if multi else config.root / "sources" / "ocr-images"
    raw_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    env = __import__("os").environ.copy()
    env.update({
        "MATHBOOK_PDF": str(pdf),
        "MATHBOOK_OCR_RAW_DIR": str(raw_dir),
        "MATHBOOK_OCR_IMAGES_DIR": str(images_dir),
        "MATHBOOK_OCR_NAME": source_id,
    })
    if command:
        subprocess.run(command, cwd=config.root, shell=True, env=env, check=True)
    else:
        action = SkillRegistry(config).action(config, "ocr_extract", "ocr_extract")
        if action.resource is None:
            raise ValueError("OCR extraction tool is unavailable.")
        staging = config.root / ".mathbook" / "ocr-staging"
        subprocess.run(
            [sys.executable, str(action.resource), str(pdf), "--out", str(staging), "--name", source_id],
            cwd=action.resource.parents[1], env=env, check=True,
        )
        produced = staging / source_id
        markdown = produced / f"{source_id}.md"
        if markdown.exists():
            __import__("shutil").copy2(markdown, raw_dir / markdown.name)
        # Preserve the asset root used by Markdown (`imgs/` in current
        # PaddleOCR output, `images/` in older output).
        for asset_name in ("imgs", "images", "figures"):
            produced_images = produced / asset_name
            if not produced_images.exists():
                continue
            for source in produced_images.rglob("*"):
                if source.is_file():
                    target = images_dir / asset_name / source.relative_to(produced_images)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    __import__("shutil").copy2(source, target)
    if not _text_files(raw_dir):
        raise FileNotFoundError(f"OCR command completed but produced no Markdown under {raw_dir}")
    _promote_quality_ocr(config, source_id)


def _write_skill_task(config: ProjectConfig, status: ProjectStatus, instruction: str = "") -> Path:
    task_dir = config.root / ".mathbook" / "tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / f"skill-{status.stage}.md"
    path.write_text(_task_prompt(config, status, instruction), encoding="utf-8")
    return path


def _run_agent_ocr_repair(config: ProjectConfig, agent_command: str) -> None:
    registry = SkillRegistry(config)
    action = registry.action(config, "ocr_repair", "ocr_repair")
    if action.resource is None:
        raise FileNotFoundError("OCR repair tool is unavailable")
    pdf = _pending_pdf(config, "ocr_repair")
    if pdf is None:
        return
    source_id = next((item_id for item_pdf, item_id in _pdf_sources(config) if item_pdf == pdf), pdf.stem)
    raw = _raw_ocr_artifact(config, source_id)
    if raw is None:
        raise FileNotFoundError(f"No raw OCR Markdown for {pdf.name}")
    images_root = _ocr_images_dir(config, source_id)
    images_root.mkdir(parents=True, exist_ok=True)
    # Recover assets left by an OCR run made before MathBook preserved the
    # PaddleOCR `imgs/` root.
    staging = config.root / ".mathbook" / "ocr-staging" / source_id
    for asset_name in ("imgs", "images", "figures"):
        staged = staging / asset_name
        target = images_root / asset_name
        if staged.exists() and not target.exists():
            shutil.copytree(staged, target, dirs_exist_ok=True)
    images = next(
        (images_root / name for name in ("imgs", "images", "figures") if (images_root / name).exists()),
        images_root,
    )
    resource_root = action.resource.parents[1]
    guide = resource_root / "contracts" / "ocr-repair-guide.md"
    if not guide.exists():
        raise FileNotFoundError("OCR repair guide is unavailable")
    out_dir = config.root / "sources" / "repaired" / source_id if len(_pdf_sources(config)) > 1 else config.root / "sources" / "repaired"
    command = [
        sys.executable,
        str(action.resource),
        "--pdf", str(pdf),
        "--raw-md", str(raw),
        "--images-dir", str(images),
        "--guide", str(guide),
        "--out-dir", str(out_dir),
        "--name", source_id,
        "--mode", "local-then-agent",
        "--agent-command", agent_command,
    ]
    subprocess.run(command, cwd=config.root, check=True)


def _validate_repair(config: ProjectConfig, stage: str) -> None:
    lint = tex_lint_check(config)
    if lint.status == "block":
        raise RuntimeError(f"repair postcondition failed: {lint.message}")
    _compile_book(config, stage)


def fix_next(config: ProjectConfig, agent_command: str = "", issue_id: str = "") -> tuple[ProjectStatus, str]:
    parsed = parse_problem_inbox(config.root)
    previous = load_issue_registry(config.root)
    issues = [replace(issue, status=str(previous.get(issue.id, {}).get("status", issue.status))) for issue in parsed]
    active = [issue for issue in issues if issue.status == "open"]
    registry = write_issue_registry(config.root, issues)
    selected = next((issue for issue in active if issue.id == issue_id), None) if issue_id else (active[0] if active else None)
    if selected is None:
        available = ", ".join(issue.id for issue in active)
        message = f"Unknown or inactive issue id: {issue_id}. Active: {available}" if issue_id else "No active problem issues."
        return inspect(config), message
    message = f"Repair {selected.id}"
    if selected.chapter:
        message += f" in Chapter {selected.chapter}"
    message += f": {selected.text}"
    repair_status = ProjectStatus(
        "repair",
        message,
        inspect(config).checks,
        current_chapter=selected.chapter,
        source=config.source_path,
    )
    deterministic_rules = matching_repair_rules(config.root, selected.text)
    if deterministic_rules:
        originals = {
            path: path.read_bytes()
            for path in [config.root / "book.tex", *sorted((config.root / "chapters").glob("*.tex")), *sorted((config.root / "figures").rglob("*.tex"))]
            if path.exists()
        }
        try:
            changed, replacements = apply_repair_rules(config.root, deterministic_rules)
            _validate_repair(config, "repair-validation")
        except Exception:
            for path, content in originals.items():
                path.write_bytes(content)
            raise
        issues = [replace(issue, status="resolved") if issue.id == selected.id else issue for issue in issues]
        registry = write_issue_registry(config.root, issues)
        files = ", ".join(path.relative_to(config.root).as_posix() for path in changed) or "none"
        registry = annotate_issue_resolution(
            config.root,
            selected.id,
            f"Applied project repair rules {', '.join(str(rule.get('id', '')) for rule in deterministic_rules)}; replacements={replacements}; files={files}.",
            "Configured TeX lint passed and the book build completed.",
        )
        return inspect(config), f"{message}\nDeterministic TeX repair: replacements={replacements}, files={files}\nRegistry: {registry}"
    if agent_command or config.agent.command:
        run_agent(config, _task_prompt(config, repair_status, message), "repair", agent_command)
        _validate_repair(config, "repair-validation")
        issues = [replace(issue, status="resolved") if issue.id == selected.id else issue for issue in issues]
        registry = write_issue_registry(config.root, issues)
        registry = annotate_issue_resolution(
            config.root,
            selected.id,
            "Applied a focused repair with the configured agent.",
            "Configured TeX lint passed and the book build completed.",
        )
    else:
        task_dir = config.root / ".mathbook" / "tasks"
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / f"repair-{selected.id}.md").write_text(
            _task_prompt(config, repair_status, message),
            encoding="utf-8",
        )
    return inspect(config), f"{message}\nRegistry: {registry}"
