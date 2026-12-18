from __future__ import annotations

"""Persistent terminal workbench for the high-level MathBook workflow."""

import json
import hashlib
import re
import shutil
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from .artifacts import canonical_blueprint_chapter_count, chapter_fingerprint, find_chapter, is_placeholder, normalize_blueprint_chapter_headings, outline_fingerprint, planned_chapter_count
from .biographies import biography_fingerprint, configure_biographies
from .checks import cover_asset, record_chapter_visual_review
from .config import DEFAULT_SKILLS, load_config, write_config
from .engine import _task_prompt, _validate_repair, draft_chapter_once, fix_next, inspect, run_next
from .experience import capture_experiment
from .gates import gate_status, set_gate_status, write_gate
from .ingest import add_reference_source
from .initialization import PROMPT_PATH, configure_source_plan, is_directory_instruction
from .issues import load_issue_registry, parse_problem_inbox
from .models import BiographyConfig, ProjectStatus
from .runner import ensure_generated_workspace_contract, recover_stale_runs, run_agent
from .source_audit import source_fingerprint
from .viewer import run_figure_workflow
from .templates import ensure_book_template, registered_templates


@dataclass
class StudioSession:
    chapter01_approved: bool = False
    review_chapter02: bool = False
    chapter02_approved: bool = False
    last_action: str = ""
    updated_at: str = ""


def _config_for_session(config, session: StudioSession, base_calibration: tuple[str, ...] | None = None):
    calibration = list(base_calibration if base_calibration is not None else config.calibration_chapters)
    if session.review_chapter02 and "02" in config.optional_review_chapters and "02" not in calibration:
        calibration.append("02")
    return replace(config, calibration_chapters=tuple(calibration))


def _session_path(root: Path) -> Path:
    return root / ".mathbook" / "studio.json"


def load_session(root: Path) -> StudioSession:
    path = _session_path(root)
    if not path.exists():
        session = StudioSession()
        first_gate = root / "logs" / "human-gates" / "first-chapter-01.md"
        second_gate = root / "logs" / "human-gates" / "chapter-02.md"
        session.chapter01_approved = gate_status(first_gate, chapter_fingerprint(root, "01")) == "approved"
        session.chapter02_approved = gate_status(second_gate, chapter_fingerprint(root, "02")) == "approved"
        return session
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return StudioSession()
    allowed = {field for field in StudioSession.__dataclass_fields__}
    session = StudioSession(**{key: value for key, value in payload.items() if key in allowed})
    # Human gates are authoritative when a session file predates the studio.
    first_gate = root / "logs" / "human-gates" / "first-chapter-01.md"
    second_gate = root / "logs" / "human-gates" / "chapter-02.md"
    if first_gate.exists():
        session.chapter01_approved = gate_status(first_gate, chapter_fingerprint(root, "01")) == "approved"
    if second_gate.exists():
        session.chapter02_approved = gate_status(second_gate, chapter_fingerprint(root, "02")) == "approved"
    return session


def save_session(root: Path, session: StudioSession) -> None:
    session.updated_at = datetime.now().isoformat(timespec="seconds")
    path = _session_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(session), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _log(root: Path, message: str) -> None:
    path = root / ".mathbook" / "studio.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"[{datetime.now().isoformat(timespec='seconds')}] {message}\n")
    print(message, flush=True)


def _revision_snapshot(root: Path) -> dict[str, str]:
    """Hash user-facing project artifacts, excluding OCR and run/build output."""
    candidates = [root / name for name in ("book.toml", "book.tex", "preamble.tex", "problems.md")]
    for folder in ("blueprint", "chapters", "claims", "figures", "figure-requests", "logs/human-gates"):
        base = root / folder
        if base.exists():
            candidates.extend(path for path in base.rglob("*") if path.is_file())
    snapshot: dict[str, str] = {}
    for path in sorted(set(candidates)):
        if not path.is_file():
            continue
        if path.suffix.lower() in {".aux", ".log", ".out", ".toc"}:
            continue
        snapshot[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def _record_revision(
    config,
    *,
    target: str,
    source: str,
    instruction: str,
    status: str,
    issue_id: str = "",
    details: str = "",
    before: dict[str, str] | None = None,
) -> None:
    after = _revision_snapshot(config.root) if before is not None else {}
    changed = sorted(
        path for path in set(before or {}) | set(after)
        if (before or {}).get(path) != after.get(path)
    )
    path = config.root / "logs" / "revisions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "target": target,
        "source": source,
        "issue_id": issue_id,
        "instruction": instruction,
        "status": status,
        "changed_files": changed,
        "details": details,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _approve_chapter(root: Path, title: str, chapter: str) -> None:
    path = root / "logs" / "human-gates" / ("first-chapter-01.md" if chapter == "01" else f"chapter-{chapter}.md")
    if not path.exists():
        write_gate(path, title, "chapter", chapter_fingerprint(root, chapter))
    set_gate_status(path, "approved", "Accepted in MathBook Studio.", chapter_fingerprint(root, chapter))


def _chapter_acceptance_blockers(config, chapter: str) -> list[str]:
    gate_name = f"chapter_{chapter}_gate"
    blockers = [
        f"{check.name}: {check.message}"
        for check in inspect(config).checks
        if check.status == "block" and check.name != gate_name
    ]
    pdf = config.root / "book.pdf"
    if not pdf.exists():
        blockers.append("compiled_pdf: book.pdf is missing; compile the chapter before accepting it")
        return blockers

    chapter_file = find_chapter(config.root, chapter)
    relevant_inputs = [path for path in [chapter_file] if path and path.exists()]
    if chapter_file:
        from .artifacts import chapter_figure_paths

        relevant_inputs.extend(path for path in chapter_figure_paths(config.root, chapter_file) if path.exists())
    newest_input = max((path.stat().st_mtime for path in relevant_inputs), default=0)
    if pdf.stat().st_mtime < newest_input:
        blockers.append("compiled_pdf: book.pdf is older than the chapter or one of its figures; recompile before accepting it")

    build_root = config.root / ".mathbook" / "builds"
    relevant_builds = sorted(
        build_root.glob(f"*-chapter_{chapter}_*"),
        key=lambda path: path.stat().st_mtime,
    ) if build_root.exists() else []
    if relevant_builds:
        status_path = relevant_builds[-1] / "status.json"
        try:
            build_status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
        except (OSError, json.JSONDecodeError):
            build_status = {}
        if build_status.get("status") == "failed" and status_path.stat().st_mtime >= pdf.stat().st_mtime:
            blockers.append("compiled_pdf: the latest chapter build failed; fix and recompile before accepting it")
    return blockers


def _planned_chapter_count(config) -> int | None:
    return planned_chapter_count(config.root, config.chapter_count)


def _role_for_stage(stage: str, config) -> tuple[str, ...] | None:
    return {
        "source_review": config.source_review_roles,
        "outline_review": config.outline_roles,
        "style_calibration": ("style-editor",),
        "chapter_01_draft": config.chapter_roles,
    }.get(stage)


def _stage_has_run(root: Path, stage: str) -> bool:
    run_root = root / ".mathbook" / "runs"
    if not run_root.exists():
        return False
    for run_dir in run_root.glob(f"*-{stage}*"):
        status_path = run_dir / "status.json"
        if not status_path.exists():
            continue
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("status") == "completed":
            return True
    return False


def _source_review_needs_run(config) -> bool:
    run_root = config.root / ".mathbook" / "runs"
    completed: list[Path] = []
    for run_dir in run_root.glob("*-source_review*") if run_root.exists() else []:
        status_path = run_dir / "status.json"
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("status") == "completed":
            completed.append(status_path)
    if not completed:
        return True

    last_review = max(path.stat().st_mtime_ns for path in completed)
    candidates = [config.root / "blueprint" / "source-plan.json"]
    candidates.extend(config.root / value for value in config.source_paths)
    candidates.extend((config.root / "sources" / "kb").glob("*.units.jsonl"))
    return any(path.exists() and path.stat().st_mtime_ns > last_review for path in candidates)


def advance_to_calibration(config, session: StudioSession) -> str:
    """Advance automatic intake stages until a real user decision is needed."""
    while True:
        status = inspect(config)
        if status.stage == "chapter_01_review":
            return "chapter01_review"
        if status.stage == "chapter_02_review" and session.review_chapter02:
            return "chapter02_review"
        if status.stage in {"source_review", "outline_review"}:
            needs_run = (
                _source_review_needs_run(config)
                if status.stage == "source_review"
                else not _stage_has_run(config.root, status.stage)
            )
            if needs_run:
                _log(config.root, f"studio: preparing {status.stage}")
                run_next(config, roles=_role_for_stage(status.stage, config))
            if status.stage == "source_review":
                if _auto_accept_source_gate(config):
                    continue
                return status.stage
            return status.stage
        if status.stage in {"style_calibration", "chapter_01_draft", "chapter_01_quality"}:
            _log(config.root, f"studio: advancing {status.stage}")
            before = (status.stage, status.current_chapter, status.source)
            refreshed = run_next(config, roles=_role_for_stage(status.stage, config))
            after = (refreshed.stage, refreshed.current_chapter, refreshed.source)
            if after == before:
                return status.stage
            continue
        if status.stage == "serial_ready":
            chapter = status.current_chapter
            chapter_file = find_chapter(config.root, chapter) if chapter else None
            first_chapter = find_chapter(config.root, "01")
            if (
                "01" not in config.calibration_chapters
                and first_chapter is not None
                and not is_placeholder(first_chapter)
            ):
                session.chapter01_approved = True
                save_session(config.root, session)
            if session.chapter01_approved and not session.review_chapter02:
                before = (status.stage, status.current_chapter, status.source)
                build_serial(config, session)
                refreshed = inspect(config)
                after = (refreshed.stage, refreshed.current_chapter, refreshed.source)
                if after == before:
                    return "ready"
                continue
            if chapter and is_placeholder(chapter_file):
                _log(config.root, f"studio: advancing chapter_{chapter}_draft")
                before = (status.stage, status.current_chapter, status.source)
                refreshed = run_next(config, chapter=chapter, roles=_role_for_stage(f"chapter_{chapter}_draft", config))
                after = (refreshed.stage, refreshed.current_chapter, refreshed.source)
                if after == before:
                    return status.stage
                continue
            return "ready"
        if status.stage.startswith("chapter_"):
            return "ready"
        if status.stage in {"complete", "cover_review", "afterword", "qr_review", "consistency_review", "biography_review"}:
            return status.stage
        # Other automatic intake stages are safe to advance with the existing
        # engine action and a bounded loop to avoid an accidental spin.
        _log(config.root, f"studio: advancing {status.stage}")
        before = (status.stage, status.current_chapter, status.source)
        refreshed = run_next(config)
        if (refreshed.stage, refreshed.current_chapter, refreshed.source) == before:
            return status.stage


def _advance_safely(config, session: StudioSession) -> str:
    """Keep Studio interactive when an external OCR or agent action fails."""
    try:
        return advance_to_calibration(config, session)
    except Exception as exc:
        _log(
            config.root,
            f"Automatic step failed: {exc}. Fix the reported dependency or network issue, then choose A to retry.",
        )
        return "error"


def build_serial(config, session: StudioSession) -> None:
    if not session.chapter01_approved and "01" in config.calibration_chapters:
        _log(config.root, "Chapter 01 must be accepted before serial drafting.")
        return
    if "01" not in config.calibration_chapters:
        session.chapter01_approved = True
    normalize_blueprint_chapter_headings(config.root)
    chapter02 = find_chapter(config.root, "02")
    chapter02_exists = chapter02 is not None and not is_placeholder(chapter02)
    if session.review_chapter02:
        start = 3 if session.chapter02_approved else 2
    else:
        start = 3 if chapter02_exists else 2
    final = config.chapter_count if config.chapter_count is not None else canonical_blueprint_chapter_count(config.root)
    if final is None:
        _log(
            config.root,
            "Chapter count is not configured and the approved blueprint does not contain a contiguous canonical "
            "sequence using `### 01. Title`, `### 02. Title`, and so on.",
        )
        return
    if config.chapter_count is None:
        _log(config.root, f"Using the approved blueprint chapter sequence: 01--{final:02d}.")
    for number in range(start, final + 1):
        chapter = f"{number:02d}"
        _log(config.root, f"studio: drafting Chapter {chapter}")
        draft_chapter_once(config, chapter)
        if number == 2 and session.review_chapter02:
            gate = config.root / "logs" / "human-gates" / "chapter-02.md"
            if not gate.exists():
                write_gate(gate, config.title, "chapter", chapter_fingerprint(config.root, "02"))
            _log(config.root, "Chapter 02 is ready for optional review.")
            return
    session.last_action = f"serial:{start:02d}-{final:02d}"


def run_repairs(config, issue_id: str = "") -> None:
    """Repair one selected issue, or visit every active issue exactly once."""
    def repair(selected_id: str) -> None:
        before = _revision_snapshot(config.root)
        _record_revision(
            config,
            target="project",
            source="problems.md",
            issue_id=selected_id,
            instruction=f"Resolve problems.md issue {selected_id}",
            status="requested",
        )
        try:
            _, message = fix_next(config, issue_id=selected_id)
        except Exception as exc:
            _record_revision(
                config,
                target="project",
                source="problems.md",
                issue_id=selected_id,
                instruction=f"Resolve problems.md issue {selected_id}",
                status="failed",
                details=str(exc),
                before=before,
            )
            raise
        _record_revision(
            config,
            target="project",
            source="problems.md",
            issue_id=selected_id,
            instruction=f"Resolve problems.md issue {selected_id}",
            status="completed",
            details=message.replace("\n", " | "),
            before=before,
        )
        _log(config.root, message.replace("\n", " | "))

    if issue_id:
        repair(issue_id)
        return
    attempted: set[str] = set()
    while True:
        parsed = parse_problem_inbox(config.root)
        registry = load_issue_registry(config.root)
        active = [
            issue for issue in parsed
            if str(registry.get(issue.id, {}).get("status", issue.status)) == "open"
            and issue.id not in attempted
        ]
        if not active:
            _log(config.root, "No remaining active problem issues.")
            return
        selected = active[0]
        attempted.add(selected.id)
        repair(selected.id)


def revise_project(config, instruction: str = "") -> None:
    """Apply and record a free-form repair that may span chapters or figures."""
    instruction = instruction.strip() or input("全局修复要求: ").strip()
    if not instruction:
        _log(config.root, "No direct repair instruction was entered.")
        return
    before = _revision_snapshot(config.root)
    _record_revision(
        config,
        target="project",
        source="direct",
        instruction=instruction,
        status="requested",
    )
    repair_status = ProjectStatus(
        "repair",
        "apply a direct project repair",
        inspect(config).checks,
        source=config.source_path,
    )
    try:
        if config.agent.command:
            run_agent(config, _task_prompt(config, repair_status, instruction), "repair-direct")
            _validate_repair(config, "repair-direct")
            result = "agent repair completed; TeX checks passed and book.pdf was rebuilt"
            status = "completed"
        else:
            task_dir = config.root / ".mathbook" / "tasks"
            task_dir.mkdir(parents=True, exist_ok=True)
            task = task_dir / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-repair-direct.md"
            task.write_text(_task_prompt(config, repair_status, instruction), encoding="utf-8")
            result = f"no agent command configured; task written to {task.relative_to(config.root).as_posix()}"
            status = "queued"
    except Exception as exc:
        _record_revision(
            config,
            target="project",
            source="direct",
            instruction=instruction,
            status="failed",
            details=str(exc),
            before=before,
        )
        _log(config.root, f"Direct project repair failed: {exc}")
        return
    _record_revision(
        config,
        target="project",
        source="direct",
        instruction=instruction,
        status=status,
        details=result,
        before=before,
    )
    _log(config.root, f"Direct project repair {status}: {result}.")


def _active_problem_ids(config) -> set[str]:
    registry = load_issue_registry(config.root)
    return {
        issue.id.lower()
        for issue in parse_problem_inbox(config.root)
        if str(registry.get(issue.id, {}).get("status", issue.status)) == "open"
    }


def _chapter_numbers(config) -> list[int]:
    values = []
    for path in (config.root / "chapters").glob("[0-9]*.tex"):
        match = re.match(r"(\d+)", path.stem)
        if match and int(match.group(1)) < 99:
            values.append(int(match.group(1)))
    return sorted(set(values))


def _expand_selector(config, selector: str) -> list[str]:
    value = selector.strip().lower()
    if value in {"all", "*"}:
        numbers = _chapter_numbers(config)
    elif re.fullmatch(r"\d+\s*[-:]\s*\d+", value):
        start, end = (int(part) for part in re.split(r"\s*[-:]\s*", value))
        if start > end:
            raise ValueError("chapter range must be ascending")
        numbers = list(range(start, end + 1))
    elif "," in value:
        numbers = [int(part.strip()) for part in value.split(",") if part.strip().isdigit()]
    elif value.isdigit():
        numbers = [int(value)]
    else:
        raise ValueError("chapter selector must be a number, range, comma list, or all")
    return [f"{number:02d}" for number in sorted(set(numbers)) if number > 0 and number < 99]


def run_expansion(config, selector: str) -> None:
    chapters = _expand_selector(config, selector)
    if not chapters:
        _log(config.root, "No chapter files matched the expansion selector.")
        return
    for chapter in chapters:
        _log(config.root, f"studio: expanding Chapter {chapter}")
        draft_chapter_once(
            config,
            chapter,
            roles=("writer",),
            force=True,
            instruction=(
                "Expand the existing chapter according to the project initialization prompt "
                "and current source plan. Add missing substantive material rather than padding, "
                "preserve local conventions, and do not change unrelated chapters."
            ),
        )


def revise_outline(config, instruction: str = "") -> None:
    """Request and run one focused outline revision."""
    gate = config.root / "logs" / "human-gates" / "outline.md"
    if not gate.exists():
        write_gate(gate, config.title, "outline")
    instruction = instruction.strip() or input("大纲修订要求（可留空，沿用 outline.md 中的意见）: ").strip()
    before = _revision_snapshot(config.root)
    set_gate_status(gate, "revise", instruction or "Revision requested in MathBook Studio.")
    _record_revision(
        config,
        target="outline",
        source="direct",
        instruction=instruction or "Use the revision notes already recorded in outline.md.",
        status="requested",
    )
    _log(config.root, "studio: revising outline")
    try:
        run_next(config, roles=("outline-planner",), instruction=instruction)
    except Exception as exc:
        _record_revision(
            config,
            target="outline",
            source="direct",
            instruction=instruction,
            status="failed",
            details=str(exc),
            before=before,
        )
        _log(config.root, f"Outline revision failed: {exc}")
        return
    _record_revision(
        config,
        target="outline",
        source="direct",
        instruction=instruction,
        status="completed",
        before=before,
    )


def revise_current_chapter(config, chapter: str, instruction: str = "") -> None:
    """Apply one free-form human revision to the chapter under review."""
    instruction = instruction.strip() or input(f"第{chapter}章修订要求: ").strip()
    if not instruction:
        _log(config.root, "No chapter revision instruction was entered.")
        return
    before = _revision_snapshot(config.root)
    _record_revision(
        config,
        target=f"chapter-{chapter}",
        source="direct",
        instruction=instruction,
        status="requested",
    )
    _log(config.root, f"studio: revising Chapter {chapter}")
    try:
        refreshed = draft_chapter_once(
            config,
            chapter,
            roles=("chapter-reviser",),
            force=True,
            instruction=instruction,
        )
    except Exception as exc:
        _record_revision(
            config,
            target=f"chapter-{chapter}",
            source="direct",
            instruction=instruction,
            status="failed",
            details=str(exc),
            before=before,
        )
        _log(config.root, f"Chapter {chapter} revision failed: {exc}")
        return
    _record_revision(
        config,
        target=f"chapter-{chapter}",
        source="direct",
        instruction=instruction,
        status="completed",
        details=f"result_stage={refreshed.stage}",
        before=before,
    )
    if refreshed.stage in {"figure_authoring", "figure_review"}:
        _log(config.root, "Chapter revision created missing figure assets; choose A to generate them, then inspect the recompiled book PDF.")


def run_biography_workflow(config) -> None:
    """Advance the optional plan/insert/review workflow without leaving Studio."""
    for _ in range(4):
        status = inspect(config)
        if status.stage not in {"biography_plan", "biography_insert", "biography_review"}:
            if status.stage == "serial_ready" and status.current_chapter:
                _log(
                    config.root,
                    f"Biography settings saved. Body chapters are incomplete; next is Chapter {status.current_chapter}. "
                    "Choose B to generate the remaining chapters, then choose A to run the biography workflow.",
                )
                return
            _log(config.root, f"Biography workflow is not active at stage {status.stage}.")
            return
        _log(config.root, f"studio: advancing {status.stage}")
        refreshed = run_next(config)
        if refreshed.stage == "biography_review":
            _log(config.root, "Biographies are ready for the configured human review.")
            return
        if refreshed.stage == status.stage:
            _log(config.root, f"Biography workflow remains at {status.stage}; inspect its task/run log.")
            return
    _log(config.root, "Biography workflow stopped after its bounded plan/insert/review pass.")


def run_cover_workflow(config):
    """Run cover authoring/review independently from ordered delivery modules."""
    if not config.modules.get("cover", False):
        config = replace(config, modules={**config.modules, "cover": True})
        write_config(config)
        _log(config.root, "Cover capability enabled for this project.")
    for _ in range(2):
        stage = "cover_authoring" if cover_asset(config.root) is None else "cover_review"
        _log(config.root, f"studio: advancing standalone {stage}")
        run_next(
            config,
            force_stage=stage,
            instruction=(
                "Run only the standalone cover workflow. Do not advance or edit biographies, "
                "afterword, QR, or chapter content. Recompile book.pdf after the cover action."
            ),
        )
        if stage == "cover_review":
            _log(config.root, "Cover review pass completed. Choose V to inspect the recompiled book PDF.")
            return config
        if cover_asset(config.root) is None:
            _log(config.root, "Cover authoring did not produce a wired cover asset; inspect the cover run log.")
            return config
    return config


def run_afterword_workflow(config, qr_instruction: str = ""):
    """Run a scoped afterword and optional explicit QR step outside module order."""
    if not qr_instruction.strip():
        default_resource = Path(__file__).parent / "resources" / "defaults" / "shu-yu-qr.jpg"
        default_destination = config.root / "images" / "shu-yu-qr.jpg"
        if default_resource.exists() and not default_destination.exists():
            default_destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(default_resource, default_destination)
        if default_destination.exists():
            qr_instruction = "images/shu-yu-qr.jpg"
            _log(config.root, "Using bundled default QR: images/shu-yu-qr.jpg")
    modules = {**config.modules, "afterword": True}
    if qr_instruction.strip():
        modules["qr"] = True
    if modules != config.modules:
        config = replace(config, modules=modules)
        write_config(config)
    scope = (
        "Read the complete chapter TeX bodies in the scoped text-only workspace. "
        "Use the bundled algebra-book afterword structure: adapt only its first three paragraphs "
        "to this book and keep paragraphs 4, 5, 6, and 7 unchanged. Do not enumerate or read "
        "sources, KB units, OCR outputs, or image directories."
    )
    _log(config.root, "studio: advancing standalone afterword")
    run_next(config, force_stage="afterword", instruction=scope)
    if not qr_instruction.strip():
        _log(config.root, "Afterword completed without a QR step because no QR path or destination was supplied.")
        return config
    _log(config.root, "studio: advancing standalone qr_review")
    run_next(
        config,
        force_stage="qr_review",
        instruction=f"{scope} Use only this explicit QR path or destination: `{qr_instruction.strip()}`",
    )
    _log(config.root, "Afterword/QR workflow completed. Choose V to inspect the recompiled book PDF.")
    return config


def _read_biography_settings() -> BiographyConfig:
    """Use project-neutral defaults and let the model choose who merits a biography."""
    return BiographyConfig()


def _read_project_template(current: str) -> str:
    templates = registered_templates()
    ids = sorted(templates)
    if not ids:
        raise ValueError("No registered book templates are available")
    print("可用模板")
    for index, template_id in enumerate(ids, start=1):
        spec = templates[template_id]
        marker = "（当前）" if template_id == current else ""
        print(f"  {index}. {template_id} v{spec.version}{marker}")
    default = current if current in templates else ids[0]
    while True:
        answer = input(f"选择模板编号或名称，回车保留 {default}: ").strip()
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(ids):
            return ids[int(answer) - 1]
        if answer in templates:
            return answer
        print("模板选项无效，请输入上面列出的编号或名称。")


def _read_project_features() -> set[str]:
    choices = {
        "s": ("stories", "故事和历史轶事", True),
        "q": ("quotations", "有可靠出处的名言", True),
        "w": ("web_artwork_search", "网络艺术品搜图", True),
        "m": ("math_figures", "OpenTikZ 数学图示", True),
        "g": ("decorative_images", "AI 装饰插图", False),
        "b": ("biography", "结构化人物小传", False),
        "c": ("cover", "封面设计", False),
        "a": ("afterword", "末章与读者二维码", False),
    }
    print("可选制作项，输入字母或名称，逗号分隔。回车采用标注的默认值，输入 none 关闭全部。")
    defaults: set[str] = set()
    for key, (_, label, enabled_by_default) in choices.items():
        state = "默认开启" if enabled_by_default else "默认关闭"
        print(f"  [{key}] {label}（{state}）")
        if enabled_by_default:
            defaults.add(key)
    valid = {key: key for key in choices}
    valid.update({name.lower(): key for key, (name, _, _) in choices.items()})
    while True:
        answer = input("选择制作项 [sqwm]: ").strip().lower()
        if not answer:
            return defaults
        if answer in {"none", "0", "无"}:
            return set()
        if answer in {"all", "全部"}:
            return set(choices)
        tokens = [token for token in re.split(r"[,，、\s]+", answer) if token]
        selected: set[str] = set()
        invalid: list[str] = []
        for token in tokens:
            if token in valid:
                selected.add(valid[token])
            elif len(token) > 1 and all(character in choices for character in token):
                selected.update(token)
            else:
                invalid.append(token)
        if not invalid:
            return selected
        print("无法识别的选项: " + ", ".join(invalid))


def _read_project_yes_no(label: str, default: bool) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        answer = input(f"{label} {suffix}: ").strip().lower()
        if not answer:
            return default
        if answer in {"y", "yes", "是", "要"}:
            return True
        if answer in {"n", "no", "否", "不要"}:
            return False
        print("请输入 y 或 n。")


def _configure_project_startup(config):
    print("\n项目开工设置")
    template = _read_project_template(config.template)
    selected = _read_project_features()
    first_review = _read_project_yes_no("第一章完成后暂停并人工确认？", True)
    second_review = _read_project_yes_no("第二章完成后再暂停人工确认？", False)

    modules = dict(config.modules)
    modules.update({
        "figures": "m" in selected,
        "biography": "b" in selected,
        "cover": "c" in selected,
        "afterword": "a" in selected,
        "qr": "a" in selected,
    })
    skills = dict(config.skills)
    for capability, enabled in (
        ("artwork_search", "w" in selected),
        ("math_figures", "m" in selected),
        ("decorative_images", "g" in selected),
    ):
        spec = skills.get(capability, DEFAULT_SKILLS[capability])
        skills[capability] = replace(spec, enabled=enabled)
    config = replace(
        config,
        template=template,
        project_setup_complete=True,
        editorial_features={
            "stories": "s" in selected,
            "quotations": "q" in selected,
            "web_artwork_search": "w" in selected,
        },
        modules=modules,
        skills=skills,
        calibration_chapters=("01",) if first_review else (),
        optional_review_chapters=("02",) if second_review else (),
    )
    write_config(config)
    ensure_book_template(config.root, template)
    print("\n开工设置已保存")
    print(f"  模板：{template}")
    print("  功能：" + (", ".join(key for key in ("s", "q", "w", "m", "g", "b", "c", "a") if key in selected) or "无额外功能"))
    print(f"  第一章人工确认：{'开启' if first_review else '关闭'}")
    print(f"  第二章人工确认：{'开启' if second_review else '关闭'}")
    return config

def _print_dashboard(config, session: StudioSession) -> None:
    status = inspect(config)
    blockers = [check for check in status.checks if check.status == "block"]
    print("\n============================================================")
    print(" MathBook Studio")
    print("============================================================")
    print(f"Stage: {status.stage} | 第01章: {'已接受' if session.chapter01_approved else '待复核'}")
    chapter02_state = "不单独复核" if not session.review_chapter02 else "已接受" if session.chapter02_approved else "待复核"
    print(f"第02章人工复核: {chapter02_state}")
    if blockers:
        print("Blockers:")
        for check in blockers[:5]:
            print(f"  - {check.name}: {check.message}")
    else:
        print("Checks: no current blockers")
    if status.stage == "outline_review":
        print("Review files (read these before G):")
        for relative in (
            "blueprint/stage1-blueprint.md",
            "blueprint/page-budget.md",
            "blueprint/shared-contract.md",
            "blueprint/bridge-ledger.md",
            "blueprint/figure-plan.md",
            "blueprint/reader-experience-plan.md",
            "logs/human-gates/outline.md",
        ):
            if (config.root / relative).exists():
                print(f"  - {relative}")


def _print_menu(status: ProjectStatus, session: StudioSession, allow_chapter02_review: bool = True) -> None:
    """Show only actions that make progress from the current decision point."""
    if status.stage == "chapter_01_review":
        print("\n[V] 查看第01章编译PDF   [R] 修订第01章")
        print("[1] 第01章满意：接受并自动写完后续章节")
        if allow_chapter02_review:
            print("[2] 第01章满意：接受并先审第02章")
        print("[Q] 保存并退出")
        return
    elif status.stage == "chapter_02_review":
        print("\n[V] 查看第02章编译PDF   [R] 修订第02章")
        print("[1] 第02章满意：接受并自动写完后续章节")
        print("[Q] 保存并退出")
        return
    else:
        gate_stage = status.stage in {"source_review", "outline_review", "biography_review", "cover_review"}
        if gate_stage:
            print()
            print("[G] 接受当前人工复核")
        else:
            print("\n[A] 自动继续到下一个需要确认的位置")
        if status.stage == "outline_review":
            repair_label = "[R] 修订大纲"
        else:
            repair_label = "[R] 全局修复/problems.md"
        serial_label = ""
        if status.stage == "serial_ready" and session.chapter01_approved:
            serial_label = "   [B] 继续生成尚未完成的章节"
        print(f"{repair_label}   [E] 扩展章节{serial_label}")
        print("[V] 查看编译PDF")
    print("[P] 人物小传模型规划   [N] 新增参考资料   [I] 初始化/调整来源计划")
    print("[C] 封面流程   [W] 末章/二维码   [X] 沉淀实验经验   [S] 刷新   [Q] 退出")


def _approve_current_gate(config) -> bool:
    stage = inspect(config).stage
    if stage == "cover_review":
        asset = cover_asset(config.root)
        if asset is None:
            _log(config.root, "No resolvable cover asset is wired into book.tex.")
            return False
        preview_value = input("封面预览文件路径（相对实验目录）: ").strip().strip('"')
        if not preview_value:
            _log(config.root, "Cover review needs the preview file that you inspected.")
            return False
        preview = Path(preview_value)
        preview = (preview if preview.is_absolute() else config.root / preview).resolve()
        if not preview.exists():
            _log(config.root, f"Cover preview does not exist: {preview}")
            return False
        try:
            preview_relative = preview.relative_to(config.root).as_posix()
        except ValueError:
            _log(config.root, "Cover preview must live inside the experiment directory.")
            return False
        path = config.root / "logs" / "cover-review.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "status": "passed",
            "sha256": hashlib.sha256(asset.read_bytes()).hexdigest(),
            "asset": asset.relative_to(config.root).as_posix(),
            "preview": preview_relative,
            "preview_sha256": hashlib.sha256(preview.read_bytes()).hexdigest(),
            "notes": "Accepted in MathBook Studio after human visual inspection.",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _log(config.root, "Cover visual review accepted.")
        return True
    if stage not in {"source_review", "outline_review", "biography_review"}:
        _log(config.root, "There is no source, outline, biography, or cover decision waiting.")
        return False
    target = {"source_review": "source", "outline_review": "outline", "biography_review": "biography"}[stage]
    path = config.root / "logs" / "human-gates" / f"{target}.md"
    if target == "outline":
        normalize_blueprint_chapter_headings(config.root)
    expected = (
        biography_fingerprint(config.root)
        if target == "biography"
        else source_fingerprint(config)
        if target == "source"
        else outline_fingerprint(config.root)
        if target == "outline"
        else ""
    )
    if not path.exists():
        write_gate(path, config.title, target, expected)
    set_gate_status(path, "approved", "Accepted in MathBook Studio.", expected)
    _log(config.root, f"{target.capitalize()} gate accepted.")
    return True


def _auto_accept_source_gate(config) -> bool:
    """Auto-accept only a clean audit; preserve explicit revision decisions."""
    if inspect(config).stage != "source_review":
        return False
    path = config.root / "logs" / "human-gates" / "source.md"
    if not path.exists():
        write_gate(path, config.title, "source", source_fingerprint(config))
    fingerprint = source_fingerprint(config)
    status = gate_status(path)
    if status == "approved" and re.search(
        r"^Artifact-Fingerprint:\s*[0-9a-f]{64}",
        path.read_text(encoding="utf-8"),
        flags=re.IGNORECASE | re.MULTILINE,
    ):
        status = gate_status(path, fingerprint)
    if status == "approved":
        return True
    if status != "pending":
        return False
    set_gate_status(
        path,
        "approved",
        "Automatically accepted by Studio because deterministic source-integrity and KB checks passed "
        "and the source reviewer reported no revision blocker. Human review begins with outline.md.",
        fingerprint,
    )
    _log(config.root, "Clean source audit accepted automatically; outline review is next.")
    return True


def studio_loop(config, *, once: bool = False) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if reconfigure is not None and encoding != "utf8":
            reconfigure(encoding="utf-8", errors="backslashreplace")
    ensure_generated_workspace_contract(config.root)
    stale_window = max(3600, config.agent.timeout_seconds + 300)
    recovered = recover_stale_runs(config.root, stale_window)
    if recovered:
        _log(config.root, f"Recovered {recovered} stale agent run record(s) as abandoned.")
    session = load_session(config.root)
    prompt_path = config.root / PROMPT_PATH
    initialization_instruction = ""
    if not prompt_path.exists() and not once:
        print("No project initialization prompt exists yet.")
        print("请描述这本书：主题、读者、参考资料及其角色、风格、章节目标和其他约束。")
        print("不要输入实验目录路径；Studio 已经自动选择当前实验。也可以输入 @path/to/instruction.md。")
        while True:
            instruction = input("书籍初始化说明（或 @说明文件路径）: ").strip()
            if is_directory_instruction(config, instruction):
                print("这看起来是一个目录路径，不是书籍说明。请重新输入书籍要求。")
                continue
            instruction = instruction.strip('"').strip("'").strip()
            if instruction.startswith("@"):
                instruction = Path(instruction[1:]).expanduser().read_text(encoding="utf-8")
            if instruction:
                initialization_instruction = instruction
                break
            print("请提供书籍说明，或输入 @path/to/instruction.md。")
    if not config.project_setup_complete:
        if once:
            print("Project setup is incomplete. Run interactive `mathbook studio` before advancing the book.")
            return 1
        config = _configure_project_startup(config)
        session.review_chapter02 = "02" in config.optional_review_chapters
        if initialization_instruction:
            configure_source_plan(config, initialization_instruction)
        elif prompt_path.exists() and not (config.root / "blueprint" / "source-plan.json").exists():
            prompt_text = prompt_path.read_text(encoding="utf-8")
            _, marker, saved_instruction = prompt_text.partition("## User Instruction\n\n")
            if marker and saved_instruction.strip():
                configure_source_plan(config, saved_instruction.strip())
    elif initialization_instruction:
        configure_source_plan(config, initialization_instruction)
    base_calibration = config.calibration_chapters
    config = _config_for_session(config, session, base_calibration)
    save_session(config.root, session)
    if once:
        _advance_safely(config, session)
        save_session(config.root, session)
        _print_dashboard(config, session)
        return 1 if inspect(config).blocked else 0

    while True:
        status = inspect(config)
        _print_dashboard(config, session)
        _print_menu(status, session, "02" in config.optional_review_chapters)
        choice = input("选择: ").strip().lower()
        chapter01_route = None
        if status.stage == "chapter_01_review" and choice in {"1", "2"} and (
            choice == "1" or "02" in config.optional_review_chapters
        ):
            chapter01_route = choice == "2"
            choice = "1"
        if choice in {"q", "quit", "exit"}:
            session.last_action = "quit"
            save_session(config.root, session)
            return 0
        if choice in {"a", ""}:
            _advance_safely(config, session)
        elif choice == "s":
            session.last_action = "refresh"
        elif choice == "g":
            if _approve_current_gate(config):
                _advance_safely(config, session)
        elif choice == "1":
            current = inspect(config)
            target = current.current_chapter if re.fullmatch(r"chapter_\d+_review", current.stage) else ""
            if target not in {"01", "02"}:
                _log(config.root, "There is no calibration chapter waiting for acceptance.")
                continue
            if target == "01":
                session.review_chapter02 = bool(chapter01_route)
                session.chapter02_approved = False
                config = _config_for_session(config, session, base_calibration)
            blockers = _chapter_acceptance_blockers(config, target)
            non_visual_blockers = [blocker for blocker in blockers if not blocker.startswith("figures:")]
            if non_visual_blockers:
                _log(config.root, "Chapter cannot be accepted while quality checks are blocked: " + " | ".join(non_visual_blockers))
                continue
            try:
                review_path = record_chapter_visual_review(config.root, target)
            except (FileNotFoundError, ValueError) as exc:
                _log(config.root, f"Chapter visual review could not be recorded: {exc}")
                continue
            blockers = _chapter_acceptance_blockers(config, target)
            if blockers:
                _log(config.root, "Chapter cannot be accepted while quality checks are blocked: " + " | ".join(blockers))
                continue
            _log(config.root, f"Chapter visual review recorded: {review_path}")
            _approve_chapter(config.root, config.title, target)
            if target == "02":
                session.chapter02_approved = True
                session.last_action = "approve:02"
                _log(config.root, "Chapter 02 accepted; Chapters 03 and later can continue automatically.")
                save_session(config.root, session)
                build_serial(config, session)
            else:
                session.chapter01_approved = True
                session.last_action = "approve:01"
                if session.review_chapter02:
                    _log(config.root, "Chapter 01 accepted; drafting Chapter 02 for one optional review.")
                else:
                    _log(config.root, "Chapter 01 accepted; drafting all remaining chapters automatically.")
                save_session(config.root, session)
                build_serial(config, session)
        elif choice == "2":
            _log(config.root, "第02章复核请在第01章页面直接选择 [2]，不需要预先切换开关。")
        elif choice == "b":
            build_serial(config, session)
        elif choice == "r":
            if status.stage == "outline_review" or re.fullmatch(r"chapter_\d+_review", status.stage):
                mode = input(
                    "修改来源：[D] 直接指出  [P] problems.md（也可直接粘贴修改要求）[D]: "
                ).strip()
                if mode.lower() in {"p", "problems", "problems.md"}:
                    issue_id = input("问题 ID（留空则按顺序修复全部）: ").strip()
                    run_repairs(config, issue_id=issue_id)
                else:
                    instruction = "" if mode.lower() in {"", "d", "direct"} else mode
                    if status.stage == "outline_review":
                        revise_outline(config, instruction=instruction)
                    else:
                        revise_current_chapter(config, status.current_chapter, instruction=instruction)
            else:
                repair_input = input(
                    "直接输入修复要求，或输入 problems.md 问题 ID（留空修复全部活动问题）: "
                ).strip()
                if not repair_input:
                    run_repairs(config)
                elif repair_input.lower() in _active_problem_ids(config) or re.fullmatch(r"P-\d+", repair_input, re.IGNORECASE):
                    run_repairs(config, issue_id=repair_input)
                else:
                    revise_project(config, repair_input)
        elif choice == "e":
            selector = input("扩展哪些章节（编号、范围如 03-06，或 all）: ").strip()
            if selector:
                run_expansion(config, selector)
        elif choice == "v":
            try:
                viewer = run_figure_workflow(config)
            except FileNotFoundError as exc:
                _log(config.root, str(exc))
            else:
                _log(config.root, f"已打开编译 PDF：{viewer}")
        elif choice == "p":
            try:
                settings = _read_biography_settings()
                config = configure_biographies(config.root, settings)
            except ValueError as exc:
                _log(config.root, f"人物小传设置无效: {exc}")
                continue
            _log(config.root, "Biography capability enabled with project-specific settings.")
            run_biography_workflow(config)
        elif choice == "n":
            source = input("新增 PDF/TeX/Markdown 路径: ").strip().strip('"')
            source_id = input("来源 ID（留空自动生成）: ").strip()
            usage_instruction = input("这份资料如何使用（内容/风格/校验/其他，自由描述）: ").strip()
            if source:
                result = add_reference_source(config.root, Path(source), requested_id=source_id, usage_instruction=usage_instruction)
                _log(config.root, "Reference source: " + json.dumps(result, ensure_ascii=False))
        elif choice == "i":
            instruction = input("Initialization instruction (or @path/to/file): ").strip()
            if instruction.startswith("@"):
                instruction = Path(instruction[1:]).read_text(encoding="utf-8")
            if instruction:
                configure_source_plan(config, instruction)
        elif choice == "c":
            config = run_cover_workflow(config)
        elif choice == "w":
            qr_instruction = input(
                "二维码已有图片路径或目标说明（留空使用默认数语二维码）: "
            ).strip()
            config = run_afterword_workflow(config, qr_instruction)
        elif choice == "x":
            _log(config.root, "studio: capturing completed repair experience")
            summary, store, markdown = capture_experiment(config)
            _log(config.root, f"Experiment summary: {summary}")
            _log(config.root, f"Repair experience: {store} | grouped view: {markdown}")
        save_session(config.root, session)


def command_studio(repo: Path, once: bool = False) -> int:
    try:
        return studio_loop(load_config(repo), once=once)
    except KeyboardInterrupt:
        print("\nMathBook Studio exited after cancelling the active agent.", flush=True)
        return 130
