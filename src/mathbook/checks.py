from __future__ import annotations

import json
import hashlib
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from .artifacts import chapter_figure_paths, find_chapter, planned_chapter_count
from .models import Check, ProjectConfig
from .templates import get_template
from .initialization import source_policy
from .repair_rules import lint_rule_failures
from .source_routing import is_companion_pdf, native_companion, source_requires_text_processing
from .ocr_quality import PAGE_RE as OCR_PAGE_RE


PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s*-->", re.IGNORECASE)
LABEL_RE = re.compile(r"\\label\{([^{}]+)\}")
REF_RE = re.compile(r"\\(?:ref|eqref|autoref)\{([^{}]+)\}")
INCLUDE_RE = re.compile(r"\\(?:include|input)\s*\{\s*([^{}]+)\s*\}")
GRAPHIC_RE = re.compile(r"\\includegraphics(?:\[[^]]*\])?\{([^{}]+)\}")
ALLOWED_KB_STAGES = {"repaired", "repaired_ocr", "canonical", "native_tex", "native_md"}
NATIVE_TEXT_SUFFIXES = {".md", ".markdown", ".tex"}


def book_template_check(root: Path, template_id: str = "elegantbook") -> Check:
    try:
        spec = get_template(template_id)
    except ValueError as exc:
        return Check("book_template", "block", str(exc))
    book = root / "book.tex"
    if not book.exists():
        return Check("book_template", "block", "book.tex is missing")
    text = book.read_text(encoding="utf-8")
    document_class = re.search(r"\\documentclass\s*(?:\[[^]]*\])?\s*\{([^{}]+)\}", text)
    failures: list[str] = []
    if not document_class or document_class.group(1).strip() != spec.document_class:
        failures.append(f"book.tex must use the {spec.document_class} document class")
    input_pattern = rf"\\input\s*\{{\s*{re.escape(spec.preamble_input)}(?:\.tex)?\s*\}}"
    if not re.search(input_pattern, text):
        failures.append(f"book.tex must load {spec.preamble_input}.tex")
    for name in spec.assets:
        if not (root / name).exists():
            failures.append(f"{name} is missing")
    if failures:
        return Check("book_template", "block", "; ".join(failures))
    return Check("book_template", "pass", f"{spec.template_id} v{spec.version} is installed and wired")


def _source_entries(config: ProjectConfig) -> list[tuple[Path, str]]:
    values = config.source_paths or ((config.source_path,) if config.source_path else ())
    ids = config.source_ids or tuple(Path(value).stem for value in values)
    return [
        (config.root / value, ids[index] if index < len(ids) else Path(value).stem)
        for index, value in enumerate(values)
    ]


def _source_artifact(root: Path, folder: str, source_id: str, suffix: str) -> Path | None:
    base = root / "sources" / folder
    return next((path for path in sorted(base.rglob(f"{source_id}{suffix}")) if path.is_file()), None)


def text_integrity_findings(path: Path) -> dict[str, dict[str, object]]:
    """Return high-confidence corruption markers without interpreting prose."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return {"invalid_utf8": {"count": 1, "lines": []}}
    patterns = {
        "unresolved_question_marks": re.compile(r"\?{2,}"),
        "replacement_characters": re.compile("\ufffd"),
        "ocr_fixme_markers": re.compile(r"FIXME-OCR", re.IGNORECASE),
    }
    findings: dict[str, dict[str, object]] = {}
    for name, pattern in patterns.items():
        count = 0
        affected: list[int] = []
        for number, line in enumerate(lines, 1):
            matches = pattern.findall(line)
            if not matches:
                continue
            count += (
                sum(max(1, len(match) // 2) for match in matches)
                if name == "unresolved_question_marks"
                else len(matches)
            )
            if len(affected) < 8:
                affected.append(number)
        if count:
            findings[name] = {"count": count, "lines": affected}
    return findings


def _format_text_findings(source_id: str, findings: dict[str, dict[str, object]]) -> str:
    details = []
    for name, value in findings.items():
        line_numbers = ",".join(str(number) for number in value.get("lines", []))
        suffix = f" (sample lines {line_numbers})" if line_numbers else ""
        details.append(f"{name}={value.get('count', 0)}{suffix}")
    return f"{source_id}: " + ", ".join(details)


def repair_integrity_check(config: ProjectConfig) -> Check:
    failures: list[str] = []
    summaries: list[str] = []
    for source, source_id in _source_entries(config):
        if source.suffix.lower() in NATIVE_TEXT_SUFFIXES:
            if not source_requires_text_processing(config, source_id):
                summaries.append(f"{source_id}=unused native source (integrity skipped)")
                continue
            findings = text_integrity_findings(source)
            if findings:
                failures.append(_format_text_findings(source_id, findings))
            else:
                summaries.append(f"{source_id}=clean native source")
            continue
        if source.suffix.lower() != ".pdf":
            continue
        companion = native_companion(config, source)
        if companion:
            summaries.append(f"{source_id}=native companion {companion[1]}")
            continue
        if not source_requires_text_processing(config, source_id):
            summaries.append(f"{source_id}=verification-only PDF (OCR skipped)")
            continue
        canonical = next(
            (path for path in (config.root / "sources" / "canonical").rglob(f"{source_id}.md") if path.is_file()),
            None,
        )
        quality_report = next(
            (path for path in (config.root / "sources" / "canonical").rglob(f"{source_id}.ocr-quality.json") if path.is_file()),
            None,
        )
        if canonical and quality_report:
            try:
                quality = json.loads(quality_report.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                quality = {}
            if quality.get("status") == "passed" and quality.get("page_count") == len(OCR_PAGE_RE.findall(canonical.read_text(encoding="utf-8"))):
                summaries.append(f"{source_id}=high-quality OCR ({quality.get('page_count', 0)} pages; no repair)")
                continue
            failures.append(f"{source_id}: invalid high-quality OCR report")
            continue
        repaired = _source_artifact(config.root, "repaired", source_id, ".repaired.md")
        notes = _source_artifact(config.root, "repaired", source_id, ".repair-notes.md")
        report_path = _source_artifact(config.root, "repaired", source_id, ".repair-report.json")
        missing = [name for name, path in (("Markdown", repaired), ("notes", notes), ("report", report_path)) if path is None]
        if missing:
            failures.append(f"{source_id}: missing {', '.join(missing)}")
            continue
        assert repaired and report_path
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            failures.append(f"{source_id}: invalid repair report JSON")
            continue
        text = repaired.read_text(encoding="utf-8")
        anchors = [int(value) for value in PAGE_RE.findall(text)]
        expected = int(report.get("page_count_after") or report.get("page_count_before") or 0)
        sequential = bool(expected) and anchors == list(range(1, expected + 1))
        missing_images = report.get("missing_images") or []
        fixmes = text.count("FIXME-OCR")
        report_ok = report.get("page_sequence_ok") is True
        if not sequential or not report_ok or missing_images or fixmes:
            failures.append(
                f"{source_id}: anchors={len(anchors)}/{expected}, sequential={sequential}, "
                f"FIXME-OCR={fixmes}, missing_images={len(missing_images)}"
            )
        else:
            summaries.append(f"{source_id}={len(anchors)} pages")
    if failures:
        return Check("source_integrity", "block", "; ".join(failures))
    return Check("source_integrity", "pass", ", ".join(summaries) if summaries else "native sources require no OCR repair")


def kb_integrity_check(config: ProjectConfig) -> Check:
    failures: list[str] = []
    summaries: list[str] = []
    from .kb import canonical_sources

    canonical_by_id = {source_id: source for source, _, _, source_id in canonical_sources(config)}
    for source, source_id in _source_entries(config):
        if is_companion_pdf(config, source):
            continue
        if source_policy(config.root, source_id).get("include_in_kb", True) is False:
            continue
        path = config.root / "sources" / "kb" / f"{source_id}.units.jsonl"
        if not path.exists():
            failures.append(f"{source_id}: missing index")
            continue
        units = 0
        invalid = 0
        wrong_source = 0
        wrong_stage = 0
        bad_anchors = 0
        stale_text = 0
        canonical = canonical_by_id.get(source_id)
        try:
            canonical_lines = canonical.read_text(encoding="utf-8").splitlines() if canonical else []
        except (OSError, UnicodeError):
            canonical_lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                unit = json.loads(line)
            except json.JSONDecodeError:
                invalid += 1
                continue
            units += 1
            if unit.get("source_id") not in {None, "", source_id}:
                wrong_source += 1
            if unit.get("source_stage") not in ALLOWED_KB_STAGES:
                wrong_stage += 1
            if not unit.get("id") or not unit.get("anchors"):
                invalid += 1
                continue
            anchors = unit.get("anchors", {})
            try:
                start = int(anchors.get("line_start"))
                end = int(anchors.get("line_end"))
            except (TypeError, ValueError):
                bad_anchors += 1
                continue
            if not canonical_lines or start < 1 or end < start or end > len(canonical_lines):
                bad_anchors += 1
                continue
            expected = "\n".join(canonical_lines[start - 1 : end]).strip()
            if str(unit.get("text", "")).strip() != expected:
                stale_text += 1
        if not units or invalid or wrong_source or wrong_stage or bad_anchors or stale_text:
            failures.append(
                f"{source_id}: units={units}, invalid={invalid}, wrong_source={wrong_source}, "
                f"wrong_stage={wrong_stage}, bad_anchors={bad_anchors}, stale_text={stale_text}"
            )
        else:
            summaries.append(f"{source_id}={units} units")
    if failures:
        return Check("kb_integrity", "block", "; ".join(failures))
    return Check("kb_integrity", "pass", ", ".join(summaries))


def style_contract_check(config: ProjectConfig) -> Check:
    candidates = [
        config.root / "blueprint" / "style-reference.md",
        config.root / "sources" / "blueprint" / "style-reference.md",
    ]
    path = next((candidate for candidate in candidates if candidate.exists()), None)
    if path is None:
        return Check("style_contract", "block", "style constitution is missing")
    text = path.read_text(encoding="utf-8")
    rules = re.findall(r"(?m)^\s*[-*]\s+\*\*[^\n]+\*\*", text)

    def section_body(title: str) -> str:
        match = re.search(rf"(?ims)^##\s+{re.escape(title)}\s*\n(.*?)(?=^##\s+|\Z)", text)
        return match.group(1).strip() if match else ""

    source_section = section_body("Sources and coverage")
    exemplar_section = section_body("Short exemplars")
    calibration_section = section_body("Probe and calibration")
    has_sources = bool(source_section)
    has_evidence = bool(re.search(r"(?im)^\s*Evidence:\s*.+", text))
    has_confidence = bool(re.search(r"(?im)^\s*(Evidence level|Confidence):\s*(broad|moderate|limited)\b", text))
    has_exemplars_or_reason = bool(exemplar_section) or bool(re.search(r"(?i)no (?:high-confidence )?exemplar|structural description instead", text))
    has_rule_critic = bool(re.search(r"(?im)^\s*(?:[-*]\s*)?Rule-compliance critic:\s*.+", calibration_section))
    has_fidelity_critic = bool(re.search(r"(?im)^\s*(?:[-*]\s*)?Independent sample-fidelity critic:\s*.+", calibration_section))
    has_probe = bool(re.search(r"(?im)^\s*(?:[-*]\s*)?Probe task and new subject matter:\s*.+", calibration_section))
    has_calibration = bool(calibration_section) and has_probe
    status_match = re.search(r"(?im)^\s*Status:\s*(provisional|calibrated-candidate)\s*$", text)
    status = status_match.group(1).lower() if status_match else ""
    missing = [
        label
        for label, present in (
            ("source scope and coverage", has_sources),
            ("evidence and confidence", has_evidence and has_confidence),
            ("at least one operational rule", bool(rules)),
            ("short exemplars or a structural example", has_exemplars_or_reason),
            ("probe task", has_probe),
            ("rule-compliance review", has_rule_critic),
            ("independent sample-fidelity review", has_fidelity_critic),
            ("probe calibration", has_calibration),
            ("provisional or calibrated-candidate status", bool(status)),
        )
        if not present
    ]
    if missing:
        return Check("style_contract", "block", "incomplete style constitution: " + ", ".join(missing))
    if status == "provisional":
        return Check("style_contract", "warn", f"validated provisional style guide {path.relative_to(config.root).as_posix()} ({len(rules)} rules); preserve its stated scope and limitations")
    return Check("style_contract", "pass", f"validated calibrated candidate {path.relative_to(config.root).as_posix()} ({len(rules)} rules)")


def chapter_wiring_check(root: Path, chapter: str) -> Check:
    chapter_file = find_chapter(root, chapter)
    book = root / "book.tex"
    if chapter_file is None:
        return Check("chapter_wiring", "block", f"Chapter {chapter} file is missing")
    if not book.exists():
        return Check("chapter_wiring", "block", "book.tex is missing")
    relative = chapter_file.relative_to(root).with_suffix("").as_posix()
    text = book.read_text(encoding="utf-8")
    wired = bool(re.search(rf"\\(?:include|input)\s*\{{\s*{re.escape(relative)}\s*\}}", text))
    status = "pass" if wired else "block"
    message = f"{relative} is wired into book.tex" if wired else f"add \\include{{{relative}}} or \\input{{{relative}}} to book.tex"
    return Check("chapter_wiring", status, message)


def claim_check(root: Path, chapter: str = "", publication: bool = False) -> Check:
    files = [root / "claims" / f"{chapter}.json"] if chapter else sorted((root / "claims").glob("*.json"))
    missing = 0
    invalid = 0
    needs_external = 0
    missing_source_units = 0
    unit_ids: set[str] = set()
    for index in (root / "sources" / "kb").glob("*.units.jsonl"):
        for line in index.read_text(encoding="utf-8").splitlines():
            try:
                unit_ids.add(str(json.loads(line).get("id", "")))
            except json.JSONDecodeError:
                continue
    for path in files:
        if not path.exists():
            missing += 1
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            invalid += 1
            continue
        for claim in payload.get("claims", []):
            if claim.get("status") == "needs_external_source":
                needs_external += 1
                continue
            if claim.get("status") == "author_analysis":
                continue
            references = claim.get("sources") or claim.get("source_refs") or []
            if isinstance(references, dict):
                references = [references]
            direct = claim.get("source_unit")
            cited = {str(ref.get("source_unit", "")) for ref in references if isinstance(ref, dict)}
            if direct:
                cited.add(str(direct))
            if not cited or any(unit not in unit_ids for unit in cited):
                missing_source_units += 1
    if missing or invalid or missing_source_units:
        return Check("claims", "block", f"missing={missing}, invalid={invalid}, missing_source_units={missing_source_units}, needs_external={needs_external}")
    status = "block" if publication and needs_external else "warn" if needs_external else "pass"
    return Check("claims", status, f"missing_source_units=0, needs_external={needs_external}")


def figure_check(root: Path, chapter: str = "") -> Check:
    chapter_files = [find_chapter(root, chapter)] if chapter else sorted((root / "chapters").glob("[0-9]*.tex"))
    chapter_files = [path for path in chapter_files if path and not path.stem.startswith("99")]
    review_path = root / "logs" / "figure-reviews.json"
    reviews = {}
    chapter_reviews = {}
    if review_path.exists():
        try:
            payload = json.loads(review_path.read_text(encoding="utf-8"))
            reviews = payload.get("reviews", {})
            chapter_reviews = payload.get("chapter_reviews", {})
        except json.JSONDecodeError:
            reviews = {}
            chapter_reviews = {}
    total = 0
    available = 0
    passed = 0
    inline = 0
    inline_reviewed = 0
    review_required = 0
    missing = 0
    for chapter_file in chapter_files:
        text = chapter_file.read_text(encoding="utf-8")
        chapter_inline = text.count(r"\begin{tikzpicture}")
        inline += chapter_inline
        chapter_number = chapter_file.stem[:2]
        chapter_review = chapter_reviews.get(chapter_number, {})
        chapter_digest = hashlib.sha256(chapter_file.read_bytes()).hexdigest()
        if (
            chapter_inline
            and chapter_review.get("status") in {"passed", "waived"}
            and chapter_review.get("chapter_sha256") == chapter_digest
            and chapter_review.get("inline_count") == chapter_inline
        ):
            inline_reviewed += chapter_inline
        for source in chapter_figure_paths(root, chapter_file):
            total += 1
            key = source.relative_to(root).as_posix()
            review = reviews.get(key, {})
            if not source.exists():
                missing += 1
                continue
            available += 1
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            if source.suffix.lower() == ".tex":
                review_required += 1
                if review.get("status") in {"passed", "waived"} and review.get("sha256") == digest:
                    passed += 1
    message = (
        f"assets={available}/{total}, individually_reviewed={passed}/{review_required}, "
        f"inline_reviewed={inline_reviewed}/{inline}"
    )
    if passed < review_required or inline_reviewed < inline or missing:
        return Check("figures", "block", message + f", missing={missing}")
    return Check("figures", "pass", message)


def record_chapter_visual_review(root: Path, chapter: str, notes: str = "Accepted with chapter review in MathBook Studio.") -> Path:
    chapter_file = find_chapter(root, chapter)
    pdf = root / "book.pdf"
    if chapter_file is None or not chapter_file.exists():
        raise FileNotFoundError(f"Chapter {chapter} is missing")
    if not pdf.exists():
        raise FileNotFoundError("book.pdf is missing")

    path = root / "logs" / "figure-reviews.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except json.JSONDecodeError as exc:
        raise ValueError("invalid logs/figure-reviews.json") from exc
    reviews = payload.setdefault("reviews", {})
    preview_sha256 = hashlib.sha256(pdf.read_bytes()).hexdigest()
    for asset in chapter_figure_paths(root, chapter_file):
        if not asset.exists() or asset.suffix.lower() != ".tex":
            continue
        key = asset.relative_to(root).as_posix()
        reviews[key] = {
            "status": "passed",
            "sha256": hashlib.sha256(asset.read_bytes()).hexdigest(),
            "preview": "book.pdf",
            "preview_sha256": preview_sha256,
            "notes": notes,
            "reviewed_at": datetime.now().isoformat(timespec="seconds"),
        }

    text = chapter_file.read_text(encoding="utf-8")
    payload.setdefault("chapter_reviews", {})[chapter] = {
        "status": "passed",
        "chapter_sha256": hashlib.sha256(chapter_file.read_bytes()).hexdigest(),
        "inline_count": text.count(r"\begin{tikzpicture}"),
        "preview": "book.pdf",
        "preview_sha256": preview_sha256,
        "notes": notes,
        "reviewed_at": datetime.now().isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def consistency_check(config: ProjectConfig, chapter: str = "") -> Check:
    root = config.root
    book = root / "book.tex"
    if not book.exists():
        return Check("consistency", "block", "book.tex is missing")
    tex_files = [book, *sorted((root / "chapters").glob("*.tex")), *sorted((root / "figures").rglob("*.tex"))]
    labels: dict[str, list[str]] = {}
    refs: set[str] = set()
    for path in tex_files:
        text = path.read_text(encoding="utf-8")
        for label in LABEL_RE.findall(text):
            labels.setdefault(label, []).append(path.relative_to(root).as_posix())
        refs.update(REF_RE.findall(text))
    duplicates = sorted(label for label, paths in labels.items() if len(paths) > 1)
    missing_refs = sorted(refs - set(labels))
    book_text = book.read_text(encoding="utf-8")
    missing_inputs = []
    for value in INCLUDE_RE.findall(book_text):
        candidate = root / value
        if not candidate.suffix:
            candidate = candidate.with_suffix(".tex")
        if not candidate.exists():
            missing_inputs.append(value)
    missing_chapters = []
    chapter_count = planned_chapter_count(root, config.chapter_count)
    if chapter_count:
        for number in range(1, chapter_count + 1):
            chapter_id = f"{number:02d}"
            chapter_file = find_chapter(root, chapter_id)
            if chapter_file is None or chapter_wiring_check(root, chapter_id).status == "block":
                missing_chapters.append(chapter_id)
    problems = []
    if duplicates:
        problems.append(f"duplicate_labels={','.join(duplicates[:8])}")
    if missing_refs:
        problems.append(f"missing_refs={','.join(missing_refs[:8])}")
    if missing_inputs:
        problems.append(f"missing_inputs={','.join(missing_inputs[:8])}")
    if missing_chapters:
        problems.append(f"missing_or_unwired_chapters={','.join(missing_chapters)}")
    return Check("consistency", "block" if problems else "pass", "; ".join(problems) if problems else "labels, references, inputs, and configured chapters are consistent")


def tex_lint_check(config: ProjectConfig, chapter: str = "") -> Check:
    if chapter:
        # Rule files can constrain their globs to a chapter; the generic
        # checker intentionally does not invent TeX control-word rules.
        failures = [failure for failure in lint_rule_failures(config.root) if f"chapters/{chapter}" in failure]
    else:
        failures = lint_rule_failures(config.root)
    if failures:
        shown = "; ".join(failures[:8])
        suffix = f"; +{len(failures) - 8} more" if len(failures) > 8 else ""
        return Check("tex_lint", "block", shown + suffix)
    return Check("tex_lint", "pass", "no configured TeX repair-rule violations")


def page_budget_check(config: ProjectConfig, chapter: str = "") -> Check:
    if chapter:
        return Check("page_budget", "pass", "book-level page budget is checked after serial drafting")
    budget = config.page_budget
    if not any((budget.minimum, budget.target_min, budget.target_max, budget.soft_max)):
        return Check("page_budget", "pass", "page budget is not configured for this project")
    root = config.root
    pages = 0
    pdf = root / "book.pdf"
    if pdf.exists() and shutil.which("pdfinfo"):
        completed = subprocess.run(
            ["pdfinfo", str(pdf)], cwd=root, text=True, encoding="utf-8",
            errors="replace", capture_output=True, check=False,
        )
        match = re.search(r"^Pages:\s*(\d+)\s*$", completed.stdout, flags=re.MULTILINE)
        if match:
            pages = int(match.group(1))
    if not pages:
        aux = root / "book.aux"
        text = aux.read_text(encoding="utf-8", errors="replace") if aux.exists() else ""
        match = re.search(r"\\gdef\s*\\@abspage@last\{(\d+)\}", text)
        if match:
            pages = int(match.group(1))
    if not pages:
        return Check("page_budget", "block", "compiled book page count is unavailable; compile book.pdf before delivery")
    if pages < budget.minimum:
        return Check("page_budget", "block", f"compiled_pages={pages}, minimum={budget.minimum}, target={budget.target_min}--{budget.target_max}; expand teaching content without padding")
    if pages > budget.soft_max:
        return Check("page_budget", "warn", f"compiled_pages={pages}, target={budget.target_min}--{budget.target_max}, editorial_ceiling={budget.soft_max}; review for avoidable repetition")
    if pages > budget.target_max:
        return Check("page_budget", "warn", f"compiled_pages={pages}, target={budget.target_min}--{budget.target_max}; complexity may justify up to {budget.soft_max}")
    return Check("page_budget", "pass", f"compiled_pages={pages}, target={budget.target_min}--{budget.target_max}")


def afterword_check(config: ProjectConfig, chapter: str = "") -> Check:
    path = config.root / "chapters" / "99-afterword.tex"
    book = config.root / "book.tex"
    if not path.exists():
        return Check("afterword", "block", "chapters/99-afterword.tex is missing or still a scaffold")
    text = path.read_text(encoding="utf-8")
    if len(text.strip()) < 200:
        return Check("afterword", "block", "chapters/99-afterword.tex is missing or still a scaffold")
    placeholders = ("MATHBOOK_PLACEHOLDER", "《书名》", "这里应结合全书各章")
    found = [value for value in placeholders if value in text]
    if found:
        return Check("afterword", "block", "afterword still contains placeholder text: " + ", ".join(found))
    book_text = book.read_text(encoding="utf-8") if book.exists() else ""
    include = re.search(r"\\(?:include|input)\{chapters/99-afterword\}", book_text)
    backmatter = book_text.find(r"\backmatter")
    if not include or backmatter < 0 or include.start() < backmatter:
        return Check("afterword", "block", "wire chapters/99-afterword after \\backmatter")
    return Check("afterword", "pass", "afterword exists and is wired as backmatter")


def _resolve_graphic(root: Path, value: str) -> Path | None:
    raw = Path(value)
    candidates = [root / raw, root / "images" / raw, root / "figures" / raw]
    suffixes = ("", ".png", ".jpg", ".jpeg", ".pdf") if not raw.suffix else ("",)
    for candidate in candidates:
        for suffix in suffixes:
            path = candidate if not suffix else candidate.with_suffix(suffix)
            if path.exists():
                return path
    return None


def qr_check(config: ProjectConfig, chapter: str = "") -> Check:
    path = config.root / "chapters" / "99-afterword.tex"
    if not path.exists():
        return Check("qr", "block", "afterword is missing")
    text = path.read_text(encoding="utf-8")
    protected = re.search(r"% MATHBOOK-FOLLOW-UP-START.*?% MATHBOOK-FOLLOW-UP-END", text, flags=re.DOTALL)
    graphics = GRAPHIC_RE.findall(protected.group(0) if protected else text)
    resolved = [value for value in graphics if _resolve_graphic(config.root, value)]
    return Check("qr", "pass" if resolved else "block", f"resolved QR/follow-up graphic: {resolved[0]}" if resolved else "afterword has no resolvable QR/follow-up graphic")


def cover_asset(root: Path) -> Path | None:
    book = root / "book.tex"
    if not book.exists():
        return None
    match = re.search(r"\\cover\{([^{}]+)\}", book.read_text(encoding="utf-8"))
    return _resolve_graphic(root, match.group(1)) if match else None


def cover_check(config: ProjectConfig, chapter: str = "") -> Check:
    asset = cover_asset(config.root)
    if asset is None:
        return Check("cover", "block", "book.tex has no resolvable \\cover asset")
    review_path = config.root / "logs" / "cover-review.json"
    try:
        review = json.loads(review_path.read_text(encoding="utf-8")) if review_path.exists() else {}
    except json.JSONDecodeError:
        return Check("cover", "block", "invalid logs/cover-review.json")
    digest = __import__("hashlib").sha256(asset.read_bytes()).hexdigest()
    preview = config.root / str(review.get("preview", "")) if review.get("preview") else None
    preview_ok = bool(preview and preview.exists())
    if preview_ok and review.get("preview_sha256"):
        preview_ok = hashlib.sha256(preview.read_bytes()).hexdigest() == review.get("preview_sha256")
    passed = review.get("status") in {"passed", "waived"} and review.get("sha256") == digest and preview_ok
    return Check("cover", "pass" if passed else "block", f"reviewed cover: {asset.relative_to(config.root).as_posix()}" if passed else "cover exists but needs a current hash-bound visual review")


def biography_check(config: ProjectConfig, chapter: str = "") -> Check:
    from .biographies import biography_stage

    stage, message = biography_stage(config)
    return Check("biography", "pass" if stage == "complete" else "block", f"{stage}: {message}")
