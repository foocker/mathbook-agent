from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import hashlib
import re
import unicodedata
from datetime import date
from dataclasses import replace
from pathlib import Path

from dotenv import load_dotenv

from .config import DEFAULT_EDITORIAL_FEATURES, DEFAULT_SKILLS, load_config, write_config
from .engine import draft_chapter_once, fix_next, inspect, run_next
from .experience import capture_experiment, ingest_experiment_summary, load_experience_store, render_experience_store
from .issues import load_issue_registry, parse_problem_inbox, write_issue_registry
from .gates import set_gate_status, write_gate
from .artifacts import chapter_fingerprint, find_chapter, is_placeholder
from .models import AgentConfig, ExperienceConfig, PageBudgetConfig, ProjectConfig, ProjectStatus, SkillConfig
from .checks import claim_check, cover_asset, figure_check, kb_integrity_check, repair_integrity_check, tex_lint_check, page_budget_check
from .modules import enabled_checks
from .skills import SkillRegistry
from .templates import ensure_book_template, get_template, registered_templates
from .studio import command_studio
from .source_assets import copy_source_sidecars


def load_local_environment() -> Path | None:
    """Load a local, ignored .env without overriding an existing environment."""
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[2] / ".env",
    ]
    for path in candidates:
        if path.exists():
            load_dotenv(path, override=False)
            return path
    return None


def _workspace_root() -> Path:
    """Resolve the sibling workspace used by the default workstation layout."""
    cwd = Path.cwd().resolve()
    if cwd.name.lower() == "mathbook-agent":
        return cwd.parent
    package_repo = Path(__file__).resolve().parents[2]
    if package_repo.name.lower() == "mathbook-agent":
        return package_repo.parent
    return cwd


def _resolve_source(value: Path, workspace: Path) -> Path:
    raw = value.expanduser()
    candidates = [raw] if raw.is_absolute() else [Path.cwd() / raw]
    relative = raw
    if relative.parts and relative.parts[0].lower() == "book-resources":
        relative = Path(*relative.parts[1:])
    candidates.extend([workspace / "book-resources" / relative, workspace / relative])
    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    expected = workspace / "book-resources" / relative
    raise SystemExit(f"Source not found: {value}. Expected it under {expected}")


def _expand_source_inputs(values: list[Path], workspace: Path) -> list[Path]:
    supported = {".pdf", ".tex", ".md", ".markdown"}
    expanded: list[Path] = []
    seen: set[Path] = set()
    for value in values:
        resolved = _resolve_source(value, workspace)
        candidates = (
            sorted(path for path in resolved.rglob("*") if path.is_file() and path.suffix.lower() in supported)
            if resolved.is_dir()
            else [resolved]
        )
        if not candidates:
            raise SystemExit(f"No PDF, TeX, or Markdown sources found under: {resolved}")
        for candidate in candidates:
            canonical = candidate.resolve()
            if canonical not in seen:
                seen.add(canonical)
                expanded.append(canonical)
    return expanded


def _unique_source_ids(destinations: list[Path], kinds: list[str]) -> tuple[str, ...]:
    values: list[str] = []
    used: set[str] = set()
    for destination, kind in zip(destinations, kinds, strict=True):
        base = destination.stem.strip() or "source"
        candidate = base
        if candidate in used:
            candidate = f"{base}-{kind.replace('_', '-')}"
        serial = 2
        while candidate in used:
            candidate = f"{base}-{kind.replace('_', '-')}-{serial}"
            serial += 1
        used.add(candidate)
        values.append(candidate)
    return tuple(values)


def _book_slug(title: str, source: Path) -> str:
    value = unicodedata.normalize("NFKC", title.strip() or source.stem)
    value = re.sub(r"[<>:\"/\\|?*]", "-", value)
    value = re.sub(r"\s+", "-", value).strip(" .-")[:80]
    return value or "book"


def _default_agent_command() -> str:
    configured = os.environ.get("MATHBOOK_AGENT_COMMAND", "").strip()
    if configured:
        return configured
    if shutil.which("codex.cmd"):
        return "codex.cmd exec --skip-git-repo-check --sandbox workspace-write -"
    if shutil.which("codex"):
        return "codex exec --skip-git-repo-check --sandbox workspace-write -"
    return ""


def _default_experiment_repo(workspace: Path, title: str, source: Path) -> Path:
    return workspace / "mathbook-experiments" / _book_slug(title, source)


def _resolve_experiment_repo(repo: Path | None) -> Path:
    if repo:
        return repo.resolve()
    experiments = _workspace_root() / "mathbook-experiments"
    books = [path for path in experiments.iterdir() if path.is_dir() and (path / "book.toml").exists()] if experiments.exists() else []
    if not books:
        raise SystemExit("No experiment book found. Run `uv run mathbook init <source> --title <title>` first.")
    def activity(path: Path) -> float:
        candidates = [path / "book.toml", path / ".mathbook" / "studio.json", path / ".mathbook" / "studio.log"]
        return max(item.stat().st_mtime for item in candidates if item.exists())

    return max(books, key=activity)


def source_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".tex":
        return "native_tex"
    if suffix in {".md", ".markdown"}:
        return "native_md"
    raise SystemExit(f"Unsupported source type: {path.suffix}")


def print_status(status: ProjectStatus, as_json: bool = False) -> None:
    payload = {
        "stage": status.stage,
        "next_action": status.next_action,
        "current_chapter": status.current_chapter,
        "source": status.source,
        "blocked": status.blocked,
        "checks": [check.__dict__ for check in status.checks],
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(f"Stage: {status.stage}")
    if status.current_chapter:
        print(f"Chapter: {status.current_chapter}")
    print(f"Next: {status.next_action}")
    for check in status.checks:
        print(f"- {check.status.upper():5} {check.name}: {check.message}")


def command_init(args: argparse.Namespace) -> int:
    workspace = _workspace_root()
    (workspace / "book-resources").mkdir(parents=True, exist_ok=True)
    (workspace / "mathbook-experiments").mkdir(parents=True, exist_ok=True)
    sources = _expand_source_inputs([args.source, *getattr(args, "additional_source", [])], workspace)
    missing = [source for source in sources if not source.exists()]
    if missing:
        raise SystemExit("Source not found: " + ", ".join(map(str, missing)))
    root = (args.repo or _default_experiment_repo(workspace, getattr(args, "title", ""), sources[0])).resolve()
    if root.exists() and any(root.iterdir()) and not args.adopt:
        raise SystemExit(f"Target is not empty: {root}; use --adopt to add book.toml without replacing product files")
    root.mkdir(parents=True, exist_ok=True)
    destinations: list[Path] = []
    kinds: list[str] = []
    for source in sources:
        item_kind = source_kind(source)
        kinds.append(item_kind)
        folder = {"pdf": "raw-pdf", "native_tex": "native-tex", "native_md": "native-md"}[item_kind]
        destination = root / "sources" / folder / source.name
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source != destination.resolve():
                shutil.copy2(source, destination)
        copy_source_sidecars(source, destination)
        destinations.append(destination)
    for name in [
        "chapters", "claims", "figures", "images", "blueprint", "logs/human-gates",
        "sources/ocr-raw", "sources/ocr-images", "sources/style-reference",
        ".mathbook/figure-requests", ".mathbook/image-requests",
    ]:
        (root / name).mkdir(parents=True, exist_ok=True)
    book = root / "book.tex"
    template_id = getattr(args, "template", "elegantbook")
    template = get_template(template_id)
    requested_agent = getattr(args, "agent_command", "")
    agent_command = _default_agent_command() if requested_agent is None else requested_agent
    if not book.exists():
        book.write_text(
            f"{template.document_class_line}\n"
            f"\\input{{{template.preamble_input}}}\n\n"
            f"\\title{{{args.title or sources[0].stem}}}\n"
            "\\author{}\n"
            "\\date{\\today}\n"
            "\\begin{document}\n"
            "\\maketitle\n"
            "\\tableofcontents\n"
            "\\mainmatter\n\n"
            "\\backmatter\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
    ensure_book_template(root, template_id)
    config = ProjectConfig(
        root=root,
        title=args.title or sources[0].stem,
        source_path=destinations[0].relative_to(root).as_posix(),
        source_kind=kinds[0] if len(set(kinds)) == 1 else "mixed",
        template=template_id,
        project_setup_complete=not getattr(args, "require_project_setup", False),
        editorial_features=dict(DEFAULT_EDITORIAL_FEATURES),
        source_paths=tuple(destination.relative_to(root).as_posix() for destination in destinations),
        source_ids=_unique_source_ids(destinations, kinds),
        chapter_count=args.chapter_count,
        modules={
            "book_template": True,
            "source_integrity": True,
            "chapter_wiring": True,
            "claims": True,
            "figures": True,
            "tex_lint": True,
            "consistency": True,
            "biography": False,
            "afterword": False,
            "qr": False,
            "cover": False,
        },
        agent=AgentConfig(command=agent_command, timeout_seconds=getattr(args, "agent_timeout", 1800)),
        skills={
            "ocr_extract": SkillConfig(adapter="bundled", tool="tools/ppocrvl1.6_api.py", required=True, command=getattr(args, "ocr_command", "")),
        },
    )
    path = write_config(config)
    print(f"Initialized: {root}")
    print(f"Config: {path}")
    print_status(inspect(config))
    return 0


def command_status(args: argparse.Namespace) -> int:
    status = inspect(load_config(_resolve_experiment_repo(args.repo)))
    print_status(status, as_json=args.json)
    return 1 if status.blocked else 0


def command_skills(args: argparse.Namespace) -> int:
    if getattr(args, "standalone", False):
        config = ProjectConfig(
            root=args.repo.resolve(),
            title="registry-doctor",
            source_path="",
            source_kind="unknown",
            skills=dict(DEFAULT_SKILLS),
        )
    else:
        config = load_config(args.repo)
    registry = SkillRegistry(config)
    entries = registry.all(config)
    payload = [
        {
            "capability": entry.capability,
            "enabled": entry.enabled,
            "available": entry.available,
            "executor": entry.executor,
            "version": entry.version,
            "resource": str(entry.resource) if entry.resource else "",
            "manifest": str(entry.manifest) if entry.manifest else "",
            "message": entry.message,
        }
        for entry in entries
    ]
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for entry in payload:
            state = "READY" if entry["available"] else "OFF" if not entry["enabled"] else "BLOCK"
            print(f"{state:5} {entry['capability']}: {entry['message']}")
            if entry["resource"]:
                print(f"      resource: {entry['resource']}")
            if entry["manifest"]:
                print(f"      manifest: {entry['manifest']}")
    return 1 if any(
        entry.enabled
        and registry.specs.get(entry.capability, SkillConfig()).required
        and not entry.available
        for entry in entries
    ) else 0


def command_templates(args: argparse.Namespace) -> int:
    payload = [
        {
            "id": spec.template_id,
            "version": spec.version,
            "document_class": spec.document_class,
            "assets": list(spec.assets),
        }
        for spec in registered_templates().values()
    ]
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in payload:
            print(f"READY {item['id']}: v{item['version']} [{item['document_class']}] assets={len(item['assets'])}")
    return 0


def command_run(args: argparse.Namespace) -> int:
    config = load_config(_resolve_experiment_repo(args.repo))
    if getattr(args, "experience_store", ""):
        config = replace(config, experience=replace(config.experience, store=args.experience_store))
    roles = _selected_roles(config, inspect(config), args)
    if args.until_blocked:
        automatic = {
            "ocr_extract", "ocr_repair", "source_integrity", "kb_build", "kb_integrity", "source_review", "outline_review",
            "style_calibration", "figure_authoring", "figure_review", "decorative_image", "chapter_01_quality", "serial_ready",
            "consistency_review", "afterword", "qr_review", "cover_authoring",
        }
        status = inspect(config)
        for _ in range(args.max_steps):
            if status.stage not in automatic and not status.stage.endswith("_draft"):
                break
            before = (status.stage, status.current_chapter, status.source)
            status = run_next(
                config,
                agent_command=args.agent_command,
                chapter=args.chapter if status.stage == "serial_ready" else "",
                instruction=args.instruction,
                roles=_selected_roles(config, status, args),
            )
            if (status.stage, status.current_chapter, status.source) == before:
                break
    else:
        status = run_next(config, agent_command=args.agent_command, chapter=args.chapter, instruction=args.instruction, roles=roles)
    print_status(status, as_json=args.json)
    return 1 if status.blocked else 0


def command_fix(args: argparse.Namespace) -> int:
    config = load_config(_resolve_experiment_repo(args.repo))
    if getattr(args, "experience_store", ""):
        config = replace(config, experience=replace(config.experience, store=args.experience_store))
    status, message = fix_next(config, agent_command=args.agent_command, issue_id=args.issue)
    print(message)
    print_status(status, as_json=args.json)
    return 1 if status.blocked else 0


def _issue_rows(config: ProjectConfig) -> list[dict]:
    """Return the source inbox merged with the persistent repair registry."""
    parsed = parse_problem_inbox(config.root)
    registry = load_issue_registry(config.root)
    rows: list[dict] = []
    seen: set[str] = set()
    for issue in parsed:
        row = dict(issue.__dict__)
        row.update({key: value for key, value in registry.get(issue.id, {}).items() if value is not None})
        rows.append(row)
        seen.add(issue.id)
    for issue_id, row in registry.items():
        if issue_id not in seen and str(row.get("status", "open")) in {"resolved", "closed"}:
            rows.append(dict(row))
    return sorted(rows, key=lambda row: str(row.get("id", "")))


def command_issues(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    rows = _issue_rows(config)
    if args.action == "list":
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            if not rows:
                print("No recorded issues.")
            for row in rows:
                print(f"{row.get('id', '')}: {row.get('status', 'open')}"
                      f"{(' [Chapter ' + str(row['chapter']) + ']') if row.get('chapter') else ''}"
                      f" - {str(row.get('text', '')).splitlines()[0]}")
        return 0

    requested_id = args.issue_id
    registry = load_issue_registry(config.root)
    registry_key = next((key for key in registry if key.lower() == requested_id.lower()), None)
    rows_by_id = {str(row.get("id", "")).lower(): row for row in rows}
    if registry_key is None:
        registry_key = next((key for key in rows_by_id if key == requested_id.lower()), None)
        if registry_key is None:
            raise ValueError(f"Unknown issue id: {args.issue_id}")
        canonical_id = rows_by_id[registry_key].get("id", requested_id)
        registry[canonical_id] = rows_by_id[registry_key]
        registry_key = canonical_id
    registry[registry_key] = {
        **registry[registry_key],
        "id": registry_key,
        "status": args.status,
        **({"resolution": "Marked resolved by the user."} if args.status in {"resolved", "closed"} else {}),
    }
    path = config.root / ".mathbook" / "issues.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"issues": list(registry.values())}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Issue {registry_key}: {args.status}")
    print(f"Registry: {path}")
    return 0


def command_lint(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    checks = [tex_lint_check(config), page_budget_check(config)]
    if args.chapter:
        checks = [tex_lint_check(config, args.chapter)]
    if args.json:
        print(json.dumps([check.__dict__ for check in checks], ensure_ascii=False, indent=2))
    else:
        for check in checks:
            print(f"- {check.status.upper():5} {check.name}: {check.message}")
    return 1 if any(check.status == "block" for check in checks) else 0


def _gate_path(config: ProjectConfig, target: str) -> tuple[Path, str]:
    normalized = target.lower().strip()
    if normalized in {"source", "outline", "biography"}:
        return config.root / "logs" / "human-gates" / f"{normalized}.md", ""
    chapter = normalized.removeprefix("chapter-").zfill(2)
    if not chapter.isdigit():
        raise ValueError(f"Unknown gate target: {target}")
    phase = "first-chapter" if chapter == "01" else "chapter"
    return config.root / "logs" / "human-gates" / f"{phase}-{chapter}.md", chapter


def command_gate(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    path, chapter = _gate_path(config, args.target)
    from .biographies import biography_fingerprint
    from .artifacts import outline_fingerprint

    biography = args.target.lower().strip() == "biography"
    expected = (
        chapter_fingerprint(config.root, chapter)
        if chapter and args.decision == "approved"
        else biography_fingerprint(config.root)
        if biography and args.decision == "approved"
        else outline_fingerprint(config.root)
        if args.target.lower().strip() == "outline" and args.decision == "approved"
        else ""
    )
    if not path.exists():
        kind = "chapter" if chapter else args.target.lower().strip()
        fingerprint = (
            chapter_fingerprint(config.root, chapter)
            if chapter
            else biography_fingerprint(config.root)
            if biography
            else outline_fingerprint(config.root)
            if args.target.lower().strip() == "outline"
            else ""
        )
        write_gate(path, config.title, kind, fingerprint)
    set_gate_status(path, args.decision, args.notes, expected)
    print(f"Gate {args.decision}: {path}")
    print_status(inspect(config), as_json=args.json)
    return 0


def command_finalize(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    status = inspect(config)
    if status.stage != "complete":
        print(
            f"Publication gate failed: workflow is at {status.stage}, not complete ({status.next_action}).",
            file=sys.stderr,
        )
        return 1
    checks = [repair_integrity_check(config), kb_integrity_check(config), claim_check(config.root, publication=True), figure_check(config.root), *enabled_checks(config)]
    failed = [check for check in checks if check.status == "block"]
    for check in checks:
        print(f"- {check.status.upper():5} {check.name}: {check.message}")
    if failed:
        print("Publication gate failed; TeX build was not run.", file=sys.stderr)
        return 1
    book = config.root / "book.tex"
    if not book.exists():
        print("Publication gate failed: book.tex is missing.", file=sys.stderr)
        return 1
    command = args.build_command or "latexmk -xelatex -interaction=nonstopmode -halt-on-error book.tex"
    print(f"Build: {command}")
    completed = subprocess.run(command, cwd=config.root, shell=True, check=False)
    if completed.returncode:
        return completed.returncode
    pdf = config.root / "book.pdf"
    if not pdf.exists():
        print("Build command succeeded but book.pdf is missing.", file=sys.stderr)
        return 1
    print(f"Publication-ready artifact: {pdf}")
    try:
        summary, store, markdown = capture_experiment(config)
        print(f"Experiment summary: {summary}")
        print(f"Repair experience: {store}")
        print(f"Repair experience view: {markdown}")
    except (OSError, ValueError) as exc:
        print(f"warning: publication succeeded but experience capture failed: {exc}", file=sys.stderr)
    return 0


def _selected_roles(config: ProjectConfig, status: ProjectStatus, args: argparse.Namespace) -> tuple[str, ...] | None:
    explicit = tuple(getattr(args, "role", []) or [])
    if explicit:
        return explicit
    if getattr(args, "full", False):
        return None
    if status.stage == "source_review":
        return ("source-reviewer",)
    if status.stage == "outline_review":
        return ("outline-planner",)
    if status.stage.startswith("chapter_") or status.stage == "serial_ready":
        return ("writer",)
    return {
        "consistency_review": ("book-editor",),
        "biography_plan": ("historian",),
        "biography_insert": ("historian",),
        "biography_review": ("historian",),
        "afterword": ("afterword-writer",),
        "qr_review": ("afterword-writer",),
        "cover_authoring": ("cover-designer",),
        "cover_review": ("cover-designer",),
    }.get(status.stage)


def command_chapters(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    if getattr(args, "experience_store", ""):
        config = replace(config, experience=replace(config.experience, store=args.experience_store))
    start = int(args.from_chapter)
    end = int(args.to_chapter)
    if start > end:
        raise ValueError("--from must not exceed --to")
    initial = inspect(config)
    allowed_initial = {"serial_ready", f"chapter_{start:02d}_draft", f"chapter_{start:02d}_review"}
    if initial.stage not in allowed_initial and not (getattr(args, "expand", False) and initial.stage in {"complete", "publication_review", "consistency_review"}):
        print_status(initial, as_json=args.json)
        return 1
    for number in range(start, end + 1):
        chapter = f"{number:02d}"
        print(f"===== Chapter {chapter} =====", flush=True)
        status = draft_chapter_once(
            config,
            chapter,
            agent_command=args.agent_command,
            instruction=args.instruction,
            roles=_selected_roles(config, ProjectStatus(f"chapter_{chapter}_draft", "", (), current_chapter=chapter), args),
            force=getattr(args, "expand", False),
        )
        chapter_file = find_chapter(config.root, chapter)
        if is_placeholder(chapter_file):
            print_status(status, as_json=args.json)
            return 1
    status = inspect(config)
    print(f"Drafted Chapters {start:02d}--{end:02d}; only configured calibration chapters require human gates.")
    print_status(status, as_json=args.json)
    page_block = any(check.name == "page_budget" and check.status == "block" for check in status.checks)
    if page_block and not getattr(args, "strict", False):
        print("Batch drafting succeeded; publication readiness remains blocked by the page budget. Use --strict to make this a failing exit.")
    return 1 if page_block and getattr(args, "strict", False) else 0


def command_configure(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    modules = dict(config.modules)
    for name in args.enable:
        modules[name] = True
    for name in args.disable:
        modules[name] = False
    chapter_count = args.chapter_count if args.chapter_count is not None else config.chapter_count
    budget = config.page_budget
    budget_values = {
        "minimum": args.page_minimum,
        "target_min": args.page_target_min,
        "target_max": args.page_target_max,
        "soft_max": args.page_soft_max,
    }
    if any(value is not None for value in budget_values.values()):
        budget = PageBudgetConfig(
            minimum=budget_values["minimum"] if budget_values["minimum"] is not None else budget.minimum,
            target_min=budget_values["target_min"] if budget_values["target_min"] is not None else budget.target_min,
            target_max=budget_values["target_max"] if budget_values["target_max"] is not None else budget.target_max,
            soft_max=budget_values["soft_max"] if budget_values["soft_max"] is not None else budget.soft_max,
        )
    if not (0 <= budget.minimum <= budget.target_min <= budget.target_max <= budget.soft_max):
        raise ValueError("page budget must satisfy 0 <= minimum <= target_min <= target_max <= soft_max")
    experience = ExperienceConfig(
        mode=args.experience_mode if args.experience_mode is not None else config.experience.mode,
        store=args.experience_store if args.experience_store is not None else config.experience.store,
        max_patterns=args.experience_max_patterns if args.experience_max_patterns is not None else config.experience.max_patterns,
    )
    if experience.max_patterns < 1:
        raise ValueError("experience max patterns must be at least 1")
    path = write_config(replace(
        config,
        chapter_count=chapter_count,
        modules=modules,
        page_budget=budget,
        experience=experience,
    ))
    print(f"Updated: {path}")
    print_status(inspect(load_config(args.repo)), as_json=args.json)
    return 0


def command_experience(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    if args.action == "capture":
        summary, store, markdown = capture_experiment(config, args.store)
        payload = {"summary": str(summary), "store": str(store), "markdown": str(markdown)}
    elif args.action == "ingest":
        if args.summary is None:
            raise ValueError("experience ingest requires --summary")
        summary = args.summary if args.summary.is_absolute() else config.root / args.summary
        store, markdown = ingest_experiment_summary(config, summary.resolve(), args.store)
        payload = {"summary": str(summary), "store": str(store), "markdown": str(markdown)}
    else:
        store, markdown = render_experience_store(config, args.store)
        payload = {"store": str(store), "markdown": str(markdown), "data": load_experience_store(store)}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Repair experience store: {payload['store']}")
        print(f"Grouped view: {payload['markdown']}")
        if "summary" in payload:
            print(f"Experiment summary: {payload['summary']}")
    return 0


def _max_chapter(root: Path) -> int | None:
    values = [int(match.group(1)) for path in (root / "chapters").glob("[0-9]*.tex") if (match := re.match(r"(\d+)", path.stem)) and int(match.group(1)) < 99]
    return max(values) if values else None


def command_migrate(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    modules = dict(config.modules)
    inferred = {
        "book_template": True,
        "source_integrity": True,
        "consistency": True,
        "afterword": (config.root / "chapters" / "99-afterword.tex").exists(),
        "cover": cover_asset(config.root) is not None,
    }
    afterword = config.root / "chapters" / "99-afterword.tex"
    inferred["qr"] = bool(afterword.exists() and re.search(r"\\includegraphics", afterword.read_text(encoding="utf-8")))
    for name, value in inferred.items():
        modules[name] = value
    updated = replace(config, chapter_count=_max_chapter(config.root) or config.chapter_count, modules=modules)
    path = write_config(updated)
    print(f"Migrated config: {path}")
    print("Existing human approvals were preserved but not silently rebound; use `mathbook gate approved <target>` after reviewing stale gates.")
    print_status(inspect(updated), as_json=args.json)
    return 0


def command_cover_review(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    asset = cover_asset(config.root)
    if asset is None:
        raise FileNotFoundError("No resolvable cover asset is wired into book.tex")
    preview = args.preview if args.preview.is_absolute() else config.root / args.preview
    preview = preview.resolve()
    if not preview.exists():
        raise FileNotFoundError(preview)
    try:
        preview_value = preview.relative_to(config.root).as_posix()
    except ValueError:
        raise ValueError("cover preview must live inside the book repository")
    path = config.root / "logs" / "cover-review.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "status": args.status,
        "sha256": hashlib.sha256(asset.read_bytes()).hexdigest(),
        "asset": asset.relative_to(config.root).as_posix(),
        "preview": preview_value,
        "preview_sha256": hashlib.sha256(preview.read_bytes()).hexdigest(),
        "notes": args.notes,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Recorded cover review: {path}")
    print_status(inspect(config), as_json=args.json)
    return 0


def command_figure_review(args: argparse.Namespace) -> int:
    config = load_config(args.repo)
    asset = args.asset if args.asset.is_absolute() else config.root / args.asset
    asset = asset.resolve()
    preview = args.preview if args.preview.is_absolute() else config.root / args.preview
    preview = preview.resolve()
    if not asset.exists():
        raise FileNotFoundError(asset)
    if not preview.exists():
        raise FileNotFoundError(preview)
    try:
        asset_value = asset.relative_to(config.root).as_posix()
        preview_value = preview.relative_to(config.root).as_posix()
    except ValueError as exc:
        raise ValueError("figure asset and preview must live inside the book repository") from exc
    path = config.root / "logs" / "figure-reviews.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except json.JSONDecodeError as exc:
        raise ValueError("invalid logs/figure-reviews.json") from exc
    reviews = payload.setdefault("reviews", {})
    previous = reviews.get(asset_value, {})
    entry = dict(previous)
    entry.update({
        "status": args.status,
        "sha256": hashlib.sha256(asset.read_bytes()).hexdigest(),
        "preview": preview_value,
        "preview_sha256": hashlib.sha256(preview.read_bytes()).hexdigest(),
        "notes": args.notes,
    })
    reviews[asset_value] = entry
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Recorded figure review: {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mathbook", description="Reusable mathematical-book workflow engine")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="initialize or adopt a book product from PDF, TeX, or Markdown")
    init.add_argument("source", type=Path, help="PDF/TeX/Markdown file or a directory of sources; relative paths use ../book-resources")
    init.add_argument("--additional-source", type=Path, action="append", default=[], help="additional PDF/TeX/Markdown source; may be repeated")
    init.add_argument("--repo", type=Path, default=None, help="experiment directory; defaults to ../mathbook-experiments/<title>")
    init.add_argument("--title", default="")
    init.add_argument("--template", default="elegantbook", help="registered book template id")
    init.add_argument("--chapter-count", type=int, default=None)
    init.add_argument("--adopt", action="store_true")
    init.add_argument("--agent-command", default=None, help="agent command; defaults to Codex from PATH")
    init.add_argument("--agent-timeout", type=int, default=1800)
    init.add_argument("--ocr-command", default="", help="command that writes Markdown/images to MATHBOOK_OCR_RAW_DIR and MATHBOOK_OCR_IMAGES_DIR")
    init.set_defaults(require_project_setup=True)
    init.set_defaults(func=command_init)

    for name, func, help_text in [
        ("run", command_run, "advance the project by one state-machine action"),
        ("fix", command_fix, "prepare or execute the next structured repair"),
        ("status", command_status, "show current stage, gates, and blockers"),
    ]:
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--repo", type=Path, default=None)
        command.add_argument("--json", action="store_true")
        if name in {"run", "fix"}:
            command.add_argument("--agent-command", default="")
            command.add_argument("--experience-store", default="", help="use this repair-experience store for this run only")
        if name == "run":
            command.add_argument("--chapter", default="")
            command.add_argument("--instruction", default="")
            command.add_argument("--until-blocked", action="store_true", help="continue automatic stages until a human gate or missing capability")
            command.add_argument("--max-steps", type=int, default=20)
            command.add_argument("--quick", action="store_true", help="deprecated alias for the default single-role execution")
            command.add_argument("--full", action="store_true", help="run the complete configured role chain for this state action")
            command.add_argument("--role", action="append", default=[], help="role to run; may be repeated and overrides the configured stage pipeline")
        if name == "fix":
            command.add_argument("--issue", default="")
        command.set_defaults(func=func)

    skills = sub.add_parser("skills", help="diagnose registered capability resources, manifests, executors, and dependencies")
    skills.add_argument("--repo", type=Path, default=Path.cwd())
    skills.add_argument("--json", action="store_true")
    skills.add_argument("--standalone", action="store_true", help="diagnose bundled defaults without requiring book.toml")
    skills.set_defaults(func=command_skills)

    templates = sub.add_parser("templates", help="list registered book templates and bundled assets")
    templates.add_argument("--json", action="store_true")
    templates.set_defaults(func=command_templates)

    studio = sub.add_parser("studio", help="start the persistent terminal workbench")
    studio.add_argument("--repo", type=Path, default=None, help="experiment directory; defaults to the most recent experiment")
    studio.add_argument("--once", action="store_true", help="advance automatic work to the next decision and print the dashboard")
    studio.set_defaults(func=lambda args: command_studio(_resolve_experiment_repo(args.repo), once=args.once))

    gate = sub.add_parser("gate", help="record a human gate decision")
    gate.add_argument("decision", choices=["approved", "revise", "rejected", "pending"])
    gate.add_argument("target", help="source, outline, biography, or a chapter number such as 01")
    gate.add_argument("--repo", type=Path, default=Path.cwd())
    gate.add_argument("--notes", default="")
    gate.add_argument("--json", action="store_true")
    gate.set_defaults(func=command_gate)
    finalize = sub.add_parser("finalize", help="run publication claim/figure gates and compile book.pdf")
    finalize.add_argument("--repo", type=Path, default=Path.cwd())
    finalize.add_argument("--build-command", default="")
    finalize.set_defaults(func=command_finalize)

    chapters = sub.add_parser("chapters", help="draft and compile a numeric chapter range; only calibration chapters use human gates")
    chapters.add_argument("--repo", type=Path, default=Path.cwd())
    chapters.add_argument("--from", dest="from_chapter", required=True)
    chapters.add_argument("--to", dest="to_chapter", required=True)
    chapters.add_argument("--agent-command", default="")
    chapters.add_argument("--instruction", default="")
    chapters.add_argument("--experience-store", default="", help="use this repair-experience store for this batch only")
    chapters.add_argument("--quick", action="store_true", help="deprecated alias for the default single-role execution")
    chapters.add_argument("--expand", action="store_true", help="revise and expand chapters that already exist instead of skipping them")
    chapters.add_argument("--strict", action="store_true", help="return failure when the resulting book is not publication-ready")
    chapters.add_argument("--full", action="store_true", help="run the complete configured role chain for each chapter")
    chapters.add_argument("--role", action="append", default=[])
    chapters.add_argument("--json", action="store_true")
    chapters.set_defaults(func=command_chapters)

    configure = sub.add_parser("configure", help="update reusable lifecycle configuration")
    configure.add_argument("--repo", type=Path, default=Path.cwd())
    configure.add_argument("--chapter-count", type=int, default=None)
    configure.add_argument("--enable", action="append", default=[], choices=["book_template", "source_integrity", "chapter_wiring", "claims", "figures", "tex_lint", "consistency", "page_budget", "biography", "afterword", "qr", "cover"])
    configure.add_argument("--disable", action="append", default=[], choices=["book_template", "source_integrity", "chapter_wiring", "claims", "figures", "tex_lint", "consistency", "page_budget", "biography", "afterword", "qr", "cover"])
    configure.add_argument("--page-minimum", type=int, default=None)
    configure.add_argument("--page-target-min", type=int, default=None)
    configure.add_argument("--page-target-max", type=int, default=None)
    configure.add_argument("--page-soft-max", type=int, default=None)
    configure.add_argument("--experience-mode", choices=["auto", "off"], default=None)
    configure.add_argument("--experience-store", default=None, help="shared repair-experience JSON path; relative paths use the book repository")
    configure.add_argument("--experience-max-patterns", type=int, default=None)
    configure.add_argument("--json", action="store_true")
    configure.set_defaults(func=command_configure)

    experience = sub.add_parser("experience", help="capture, ingest, or inspect grouped cross-experiment repair experience")
    experience.add_argument("action", choices=["capture", "ingest", "show"])
    experience.add_argument("--repo", type=Path, default=Path.cwd())
    experience.add_argument("--summary", type=Path, default=None, help="experiment-summary JSON to ingest")
    experience.add_argument("--store", default="", help="override the configured shared experience store")
    experience.add_argument("--json", action="store_true")
    experience.set_defaults(func=command_experience)

    migrate = sub.add_parser("migrate", help="infer lifecycle configuration from an existing book without reapproving gates")
    migrate.add_argument("--repo", type=Path, default=Path.cwd())
    migrate.add_argument("--json", action="store_true")
    migrate.set_defaults(func=command_migrate)

    cover_review = sub.add_parser("cover-review", help="record a human hash-bound visual review of the current cover")
    cover_review.add_argument("status", choices=["passed", "waived", "failed"])
    cover_review.add_argument("--repo", type=Path, default=Path.cwd())
    cover_review.add_argument("--preview", type=Path, required=True)
    cover_review.add_argument("--notes", default="")
    cover_review.add_argument("--json", action="store_true")
    cover_review.set_defaults(func=command_cover_review)

    figure_review = sub.add_parser("figure-review", help="record a hash-bound human review of one figure and its preview")
    figure_review.add_argument("asset", type=Path, help="figure path relative to the book repository")
    figure_review.add_argument("--repo", type=Path, default=Path.cwd())
    figure_review.add_argument("--preview", type=Path, required=True)
    figure_review.add_argument("--status", choices=["passed", "waived", "failed"], default="passed")
    figure_review.add_argument("--notes", default="")
    figure_review.set_defaults(func=command_figure_review)

    lint = sub.add_parser("lint", help="run deterministic TeX and configured delivery checks")
    lint.add_argument("--repo", type=Path, default=Path.cwd())
    lint.add_argument("--chapter", default="")
    lint.add_argument("--json", action="store_true")
    lint.set_defaults(func=command_lint)

    issues = sub.add_parser("issues", help="list or resolve stable issues recorded by mathbook fix")
    issues.add_argument("action", choices=["list", "resolve"])
    issues.add_argument("issue_id", nargs="?", default="")
    issues.add_argument("--repo", type=Path, default=Path.cwd())
    issues.add_argument("--status", choices=["open", "resolved", "closed"], default="resolved")
    issues.add_argument("--json", action="store_true")
    issues.set_defaults(func=command_issues)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_local_environment()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError, TimeoutError, subprocess.CalledProcessError) as exc:  # type: ignore[name-defined]
        print(f"error: {exc}", file=sys.stderr)
        return 2
