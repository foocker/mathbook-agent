#!/usr/bin/env python3
"""Repair OCR Markdown into a canonical/repaired Markdown source.

This tool is the callable Stage 0b gate:

  raw PDF + OCR raw Markdown + OCR images + repair guide
    -> repaired Markdown + repair notes (+ optional KB units)

It is intentionally PDF/OCR-source-agnostic: pass any local PDF and the
Markdown produced by OCR for that PDF. Native/user-provided TeX is not a
repair target; index it separately as `native_tex` when building KB units.
The tool infers the image directory when possible, calls a command-line
agent such as `codex exec` when requested, and writes repaired Markdown plus
notes.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from kb_build_units import build as build_kb_units


BUNDLED_REPAIR_GUIDE = Path(__file__).resolve().parents[1] / "contracts" / "ocr-repair-guide.md"


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


PAGE_RE = re.compile(r"^<!--\s*page\s+(\d+)\s*-->\s*$", re.IGNORECASE | re.MULTILINE)
LATEX_TEXT_CMD_RE = re.compile(r"\\(operatorname|mathrm|text|mathbf|mathsf)\{([^{}]*)\}")
SPACED_LATIN_RE = re.compile(r"(?<![A-Za-z])(?:[A-Za-z]\s+){1,}[A-Za-z](?![A-Za-z])")
IMAGE_RE = re.compile(r"<img\s+[^>]*src=[\"']([^\"']+)[\"']", re.IGNORECASE)
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
MARKDOWN_EXTENSIONS = {".md", ".markdown"}


COMPACT_PHRASES = {
    "forany": "for any",
    "forall": "for all",
    "and": "and",
    "or": "or",
    "otherwise": "otherwise",
}

CONNECTOR_PHRASES = {"and", "or", "for any", "for all", "otherwise"}

@dataclass
class RepairReport:
    pdf: str
    raw_md: str
    images_dir: str
    guide: str
    output_md: str
    notes_md: str
    stats: Counter = field(default_factory=Counter)
    page_count_before: int = 0
    page_count_after: int = 0
    page_sequence_ok: bool = True
    referenced_images: list[str] = field(default_factory=list)
    missing_images: list[str] = field(default_factory=list)
    unreferenced_images: list[str] = field(default_factory=list)
    residual_spaced_latin: list[dict] = field(default_factory=list)
    agent_command: str = ""
    agent_prompt: str = ""
    agent_last_message: str = ""
    kb_units: str = ""


def count_pages(text: str) -> tuple[int, bool]:
    pages = [int(match.group(1)) for match in PAGE_RE.finditer(text)]
    if not pages:
        return 0, False
    expected = list(range(pages[0], pages[0] + len(pages)))
    return len(pages), pages == expected


def compact_letters(value: str) -> str:
    return re.sub(r"[^A-Za-z]+", "", value)


def with_boundary(original: str, replacement: str) -> str:
    leading_tilde = original.startswith("~")
    trailing_tilde = original.endswith("~")
    leading_dash = original.startswith("-")
    result = replacement
    if leading_dash and not result.startswith("-"):
        result = "-" + result
    if leading_tilde and not result.startswith("~"):
        result = "~" + result
    if trailing_tilde and not result.endswith("~"):
        result = result + "~"
    return result


def with_math_word_spacing(original: str, replacement: str) -> str:
    if replacement not in CONNECTOR_PHRASES:
        return with_boundary(original, replacement)
    result = with_boundary(original, replacement)
    if not result.startswith("~"):
        result = "~" + result
    if not result.endswith("~"):
        result = result + "~"
    return result


def collapse_spaced_latin(value: str) -> str:
    return re.sub(r"\s+", "", value)


def repair_latex_text_content(command: str, content: str, report: RepairReport) -> str:
    compact = compact_letters(content)
    compact_lower = compact.lower()

    if command == "operatorname":
        repaired = collapse_spaced_latin(content)
        if repaired != content:
            report.stats["latex_operatorname_compacted"] += 1
        return repaired

    if compact_lower in COMPACT_PHRASES:
        repaired = with_math_word_spacing(content, COMPACT_PHRASES[compact_lower])
        if repaired != content:
            report.stats[f"latex_{command}_phrase_repaired"] += 1
        return repaired

    # Safe short command content such as H o m, d i m, c o n t.
    if len(compact) <= 12 and SPACED_LATIN_RE.search(content):
        repaired = SPACED_LATIN_RE.sub(lambda match: collapse_spaced_latin(match.group(0)), content)
        if repaired != content:
            report.stats[f"latex_{command}_short_compacted"] += 1
        return repaired

    # Phrases with explicit TeX spacing separators can be repaired word-by-word.
    if "~" in content:
        parts = re.split(r"(~+)", content)
        repaired_parts = []
        changed = False
        for part in parts:
            if part.startswith("~"):
                repaired_parts.append(part)
                continue
            compact_part = compact_letters(part).lower()
            if compact_part in COMPACT_PHRASES:
                repaired_parts.append(COMPACT_PHRASES[compact_part])
                changed = True
            elif len(compact_part) <= 12:
                repaired = SPACED_LATIN_RE.sub(lambda match: collapse_spaced_latin(match.group(0)), part)
                repaired_parts.append(repaired)
                changed = changed or repaired != part
            else:
                repaired_parts.append(part)
        if changed:
            report.stats[f"latex_{command}_tilde_phrase_repaired"] += 1
            return "".join(repaired_parts)

    return content


def repair_latex_text_commands(text: str, report: RepairReport) -> str:
    def repl(match: re.Match[str]) -> str:
        command = match.group(1)
        content = match.group(2)
        repaired = repair_latex_text_content(command, content, report)
        return f"\\{command}" + "{" + repaired + "}"

    previous = None
    current = text
    while previous != current:
        previous = current
        current = LATEX_TEXT_CMD_RE.sub(repl, current)
    return current


def referenced_images(text: str) -> list[str]:
    return IMAGE_RE.findall(text) + MD_IMAGE_RE.findall(text)


def infer_images_dir(raw_md: Path) -> Path | None:
    text = raw_md.read_text(encoding="utf-8")
    for ref in referenced_images(text):
        ref_path = Path(ref)
        if ref_path.is_absolute():
            parent = ref_path.parent
            if parent.exists():
                return parent
            continue
        if len(ref_path.parts) >= 2:
            candidate = raw_md.parent / ref_path.parts[0]
            if candidate.exists() and candidate.is_dir():
                return candidate
    for name in ("imgs", "images", "figures"):
        candidate = raw_md.parent / name
        if candidate.exists() and candidate.is_dir():
            return candidate
    return None


def repair_image_roots(
    text: str,
    raw_md: Path,
    output_dir: Path,
    images_dir: Path,
    report: RepairReport,
) -> str:
    image_root_name = images_dir.name
    current = text
    for ref in referenced_images(text):
        ref_path = Path(ref)
        if ref_path.is_absolute():
            continue
        candidates = [raw_md.parent / ref, output_dir / ref]
        if any(candidate.exists() for candidate in candidates):
            continue
        if len(ref_path.parts) >= 2:
            candidate_ref = Path(image_root_name) / ref_path.name
            if (images_dir / ref_path.name).exists():
                current = current.replace(ref, candidate_ref.as_posix())
                report.stats["image_root_repaired"] += 1
    return current


def copy_images(images_dir: Path, output_dir: Path) -> Path:
    target = output_dir / images_dir.name
    if images_dir.exists() and images_dir.is_dir():
        shutil.copytree(images_dir, target, dirs_exist_ok=True)
    return target


def inspect_images(text: str, output_dir: Path, images_target: Path, report: RepairReport) -> None:
    refs = referenced_images(text)
    report.referenced_images = refs
    for ref in refs:
        ref_path = Path(ref)
        if ref_path.is_absolute():
            exists = ref_path.exists()
        else:
            exists = (output_dir / ref_path).exists()
        if not exists:
            report.missing_images.append(ref)

    if images_target.exists():
        all_images = {
            path.relative_to(output_dir).as_posix()
            for path in images_target.rglob("*")
            if path.is_file()
        }
        ref_set = set(refs)
        report.unreferenced_images = sorted(all_images - ref_set)


def find_residual_spaced_latin(text: str, limit: int = 30) -> list[dict]:
    residuals: list[dict] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        if len(residuals) >= limit:
            break
        if not any(cmd in line for cmd in ("\\operatorname", "\\mathrm", "\\text", "\\mathbf", "\\mathsf")):
            continue
        match = SPACED_LATIN_RE.search(line)
        if match:
            value = match.group(0).strip()
            if value in {"r l", "l l", "c c", "r l r"} and "\\begin{array}" in line:
                continue
            if value in {"C S", "d y", "a p", "a G"}:
                continue
            residuals.append(
                {
                    "line": line_no,
                    "match": match.group(0),
                    "text": line.strip()[:260],
                }
            )
    return residuals


def local_repair(text: str, report: RepairReport) -> str:
    current = text
    current = repair_latex_text_commands(current, report)
    return current


def write_agent_prompt(
    prompt_path: Path,
    pdf: Path,
    raw_md: Path,
    images_dir: Path,
    guide: Path,
    output_md: Path,
    notes_md: Path,
    prepass_md: Path | None,
    context_files: list[Path],
) -> None:
    prepass_line = f"- Deterministic prepass Markdown: `{prepass_md}`\n" if prepass_md else ""
    context_lines = ""
    if context_files:
        context_lines = "Additional reference/context files (reference only; do not repair them):\n"
        for item in context_files:
            context_lines += f"- `{item}`\n"
    prompt = f"""# OCR Repair Task

Repair OCR Markdown for a math book source.

Inputs:
- Original PDF: `{pdf}`
- OCR raw Markdown: `{raw_md}`
- OCR images directory (repair working copy): `{images_dir}`
- OCR repair guide: `{guide}`
{prepass_line}
{context_lines}
Outputs you must write:
- Repaired Markdown: `{output_md}`
- Repair notes: `{notes_md}`

Rules:
- Repair only the OCR Markdown named above. Native/user-provided TeX is not a repair target.
- Preserve all `<!-- page N -->` anchors in order.
- Fix OCR/structure errors only: split math operators, split roman text in math, heading mistakes, image path mismatches.
- Do not summarize, rewrite, translate, or add content not present in the PDF.
- If uncertain, keep the original text and add `<!-- FIXME-OCR: ... -->`.
- Ensure image references in the repaired Markdown resolve relative to its output directory.
- The bundled repair executable is already running this task. Do not search for
  a project-local `tools/` directory from `book.toml`; that value is only a
  logical capability id, not a path inside the generated book.
- You may use additional context files as references, but only edit the two output files named above.
"""
    prompt_path.write_text(prompt, encoding="utf-8")


def run_agent_command(command: str, prompt_path: Path, env_extra: dict[str, str]) -> None:
    env = os.environ.copy()
    env.update(env_extra)
    prompt = prompt_path.read_text(encoding="utf-8")
    completed = subprocess.run(
        command,
        input=prompt,
        text=True,
        shell=True,
        env=env,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise SystemExit(f"agent command failed with exit code {completed.returncode}: {command}")


def build_codex_command(args: argparse.Namespace, last_message_path: Path) -> list[str]:
    codex_bin = shutil.which(args.codex_bin) or args.codex_bin
    command = [codex_bin, "exec"]
    if args.codex_dangerously_bypass_approvals_and_sandbox:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    elif args.codex_sandbox:
        command.extend(["--sandbox", args.codex_sandbox])
    if args.codex_approval_policy:
        help_result = subprocess.run(
            [codex_bin, "exec", "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if "--ask-for-approval" in help_result.stdout:
            command.extend(["--ask-for-approval", args.codex_approval_policy])
        else:
            print(
                "WARN: this Codex CLI does not support --ask-for-approval; omitting that option.",
                file=sys.stderr,
            )
    if args.codex_model:
        command.extend(["--model", args.codex_model])
    if args.codex_profile:
        command.extend(["--profile", args.codex_profile])
    if args.codex_search:
        command.append("--search")
    if args.codex_ephemeral:
        command.append("--ephemeral")
    if args.codex_skip_git_repo_check:
        command.append("--skip-git-repo-check")
    if args.codex_cd:
        command.extend(["--cd", str(args.codex_cd)])
    for item in args.codex_add_dir or []:
        command.extend(["--add-dir", str(item)])
    for item in args.codex_config or []:
        command.extend(["--config", item])
    for item in args.codex_extra_arg or []:
        command.append(item)
    command.extend(["--output-last-message", str(last_message_path)])
    command.append("-")
    return command


def run_codex_exec(command: list[str], prompt_path: Path, env_extra: dict[str, str]) -> None:
    env = os.environ.copy()
    env.update(env_extra)
    prompt = prompt_path.read_text(encoding="utf-8")
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            text=True,
            env=env,
            encoding="utf-8",
        )
    except FileNotFoundError as exc:
        raise SystemExit(
            f"Codex CLI not found: {command[0]}. Pass --codex-bin with the path to codex.cmd or codex.exe."
        ) from exc
    if completed.returncode != 0:
        raise SystemExit(f"codex exec failed with exit code {completed.returncode}: {shlex.join(command)}")


def write_kb_units(output_md: Path, kb_units: Path, raw_pdf: Path) -> None:
    units = build_kb_units([output_md], raw_pdf.as_posix(), "repaired")
    kb_units.parent.mkdir(parents=True, exist_ok=True)
    with kb_units.open("w", encoding="utf-8") as fh:
        for unit in units:
            fh.write(json.dumps(unit, ensure_ascii=False) + "\n")


def write_notes(report: RepairReport) -> None:
    lines = [
        "# OCR Repair Notes",
        "",
        f"- PDF: `{report.pdf}`",
        f"- Raw Markdown: `{report.raw_md}`",
        f"- Images: `{report.images_dir}`",
        f"- Guide: `{report.guide}`",
        f"- Repaired Markdown: `{report.output_md}`",
        "",
        "## Summary",
        "",
        f"- Page anchors before: {report.page_count_before}",
        f"- Page anchors after: {report.page_count_after}",
        f"- Page sequence OK: {str(report.page_sequence_ok).lower()}",
        f"- Referenced images: {len(report.referenced_images)}",
        f"- Missing referenced images: {len(report.missing_images)}",
        f"- Unreferenced extracted images: {len(report.unreferenced_images)}",
        "",
        "## Repair Counts",
        "",
    ]
    if report.stats:
        for key, value in sorted(report.stats.items()):
            if value:
                lines.append(f"- {key}: {value}")
    else:
        lines.append("- no deterministic repairs applied")

    if report.missing_images:
        lines.extend(["", "## Missing Images", ""])
        lines.extend(f"- `{item}`" for item in report.missing_images)

    if report.unreferenced_images:
        lines.extend(["", "## Unreferenced Extracted Images", ""])
        for item in report.unreferenced_images[:50]:
            lines.append(f"- `{item}`")

    if report.residual_spaced_latin:
        lines.extend(["", "## Residual Spaced Latin Candidates", ""])
        lines.append("These may need the command-line repair agent or human review.")
        lines.append("")
        for item in report.residual_spaced_latin:
            lines.append(f"- L{item['line']}: `{item['match']}` in `{item['text']}`")

    if report.agent_command:
        lines.extend(["", "## Agent Hook", ""])
        lines.append(f"- Command: `{report.agent_command}`")
        lines.append(f"- Prompt: `{report.agent_prompt}`")

    if report.kb_units:
        lines.extend(["", "## KB Units", ""])
        lines.append(f"- `{report.kb_units}`")

    Path(report.notes_md).write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_report_json(report: RepairReport, path: Path) -> None:
    payload = {
        "pdf": report.pdf,
        "raw_md": report.raw_md,
        "images_dir": report.images_dir,
        "guide": report.guide,
        "output_md": report.output_md,
        "notes_md": report.notes_md,
        "stats": dict(report.stats),
        "page_count_before": report.page_count_before,
        "page_count_after": report.page_count_after,
        "page_sequence_ok": report.page_sequence_ok,
        "referenced_images": report.referenced_images,
        "missing_images": report.missing_images,
        "unreferenced_images": report.unreferenced_images,
        "residual_spaced_latin": report.residual_spaced_latin,
        "agent_command": report.agent_command,
        "agent_prompt": report.agent_prompt,
        "agent_last_message": report.agent_last_message,
        "kb_units": report.kb_units,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf_arg", nargs="?", type=Path, help="original PDF path")
    parser.add_argument("raw_md_arg", nargs="?", type=Path, help="OCR raw Markdown path")
    parser.add_argument("--pdf", type=Path, help="original PDF path; overrides positional pdf")
    parser.add_argument("--raw-md", type=Path, help="OCR raw Markdown path; overrides positional raw_md")
    parser.add_argument("--images-dir", type=Path, help="OCR extracted images directory; inferred if omitted")
    parser.add_argument(
        "--guide",
        "--repair-guide",
        "--memory",
        default=BUNDLED_REPAIR_GUIDE,
        type=Path,
        help="OCR repair guide / repair-memory path",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        help="output directory; default: <raw-md-dir>/<raw-md-stem>.repair",
    )
    parser.add_argument("--name", help="output basename; default is raw Markdown stem")
    parser.add_argument(
        "--mode",
        choices=["local", "agent", "local-then-agent", "codex", "local-then-codex"],
        default="local",
        help="repair mode; generic agent modes require --agent-command; codex modes use codex exec",
    )
    parser.add_argument(
        "--agent-command",
        default="",
        help="optional shell command for an external repair agent; prompt is passed on stdin",
    )
    parser.add_argument(
        "--context-file",
        action="append",
        default=[],
        type=Path,
        help="additional reference/context file for the command-line agent; may be repeated and is not repaired",
    )
    parser.add_argument(
        "--dry-run-agent",
        action="store_true",
        help="write the agent prompt and print the command, but do not execute the external agent",
    )
    parser.add_argument("--codex-bin", default="codex", help="Codex executable for --mode codex")
    parser.add_argument("--codex-model", default="", help="optional Codex model")
    parser.add_argument("--codex-profile", default="", help="optional Codex config profile")
    parser.add_argument(
        "--codex-dangerously-bypass-approvals-and-sandbox",
        "--dangerously-bypass-approvals-and-sandbox",
        action="store_true",
        dest="codex_dangerously_bypass_approvals_and_sandbox",
        help="pass --dangerously-bypass-approvals-and-sandbox to codex exec",
    )
    parser.add_argument(
        "--codex-sandbox",
        default="",
        choices=["", "read-only", "workspace-write", "danger-full-access"],
        help="optional codex sandbox mode when not using the dangerous bypass flag",
    )
    parser.add_argument(
        "--codex-approval-policy",
        default="",
        choices=["", "untrusted", "on-failure", "on-request", "never"],
        help="optional codex approval policy",
    )
    parser.add_argument("--codex-cd", type=Path, default=Path.cwd(), help="working root passed to codex exec -C")
    parser.add_argument("--codex-add-dir", action="append", default=[], type=Path, help="extra writable dir for codex; may be repeated")
    parser.add_argument("--codex-config", action="append", default=[], help="extra -c key=value config for codex; may be repeated")
    parser.add_argument("--codex-extra-arg", action="append", default=[], help="raw extra argument appended to codex exec; may be repeated")
    parser.add_argument("--codex-search", action="store_true", help="enable Codex web search for this repair run")
    parser.add_argument("--codex-ephemeral", action="store_true", help="pass --ephemeral to codex exec")
    parser.add_argument("--codex-skip-git-repo-check", action="store_true", help="pass --skip-git-repo-check to codex exec")
    parser.add_argument("--no-copy-images", action="store_true", help="do not copy OCR images into output dir")
    parser.add_argument("--kb-units", type=Path, help="optional output KB units JSONL built from repaired md")
    return parser.parse_args()


def resolve_inputs(args: argparse.Namespace) -> None:
    args.pdf = args.pdf or args.pdf_arg
    args.raw_md = args.raw_md or args.raw_md_arg
    if not args.pdf:
        raise SystemExit("missing PDF path: pass positional <pdf> or --pdf")
    if not args.raw_md:
        raise SystemExit("missing OCR raw Markdown path: pass positional <raw.md> or --raw-md")
    if args.raw_md.suffix.lower() not in MARKDOWN_EXTENSIONS:
        raise SystemExit(
            f"OCR repair expects raw OCR Markdown (.md/.markdown), not {args.raw_md.suffix or 'a suffixless file'}: "
            f"{args.raw_md}. Native/user-provided TeX should go directly to KB with --source-stage native_tex."
        )
    require_path(args.raw_md, "raw Markdown")
    if not args.images_dir:
        args.images_dir = infer_images_dir(args.raw_md)
        if not args.images_dir:
            raise SystemExit(
                "could not infer OCR images directory from Markdown references or sibling imgs/images; "
                "pass --images-dir"
            )
    if not args.out_dir:
        args.out_dir = args.raw_md.parent / f"{args.raw_md.stem}.repair"


def require_path(path: Path, description: str) -> None:
    if not path.exists():
        raise SystemExit(f"{description} does not exist: {path}")


def main() -> int:
    args = parse_args()
    resolve_inputs(args)
    require_path(args.pdf, "PDF")
    require_path(args.raw_md, "raw Markdown")
    require_path(args.images_dir, "images directory")
    require_path(args.guide, "repair guide")
    for context_file in args.context_file:
        require_path(context_file, "context file")
    if args.mode in {"agent", "local-then-agent"} and not args.agent_command:
        raise SystemExit(f"--mode {args.mode} requires --agent-command")

    name = args.name or args.raw_md.stem
    args.out_dir.mkdir(parents=True, exist_ok=True)
    output_md = args.out_dir / f"{name}.repaired.md"
    notes_md = args.out_dir / f"{name}.repair-notes.md"
    report_json = args.out_dir / f"{name}.repair-report.json"
    prompt_path = args.out_dir / f"{name}.agent-prompt.md"
    last_message_path = args.out_dir / f"{name}.agent-last-message.md"
    prepass_md = args.out_dir / f"{name}.prepass.md"

    raw_text = args.raw_md.read_text(encoding="utf-8")
    page_count_before, page_sequence_before_ok = count_pages(raw_text)
    report = RepairReport(
        pdf=args.pdf.as_posix(),
        raw_md=args.raw_md.as_posix(),
        images_dir=args.images_dir.as_posix(),
        guide=args.guide.as_posix(),
        output_md=output_md.as_posix(),
        notes_md=notes_md.as_posix(),
        page_count_before=page_count_before,
        page_sequence_ok=page_sequence_before_ok,
    )

    images_target = args.images_dir
    if not args.no_copy_images:
        images_target = copy_images(args.images_dir, args.out_dir)

    if args.mode in {"local", "local-then-agent", "local-then-codex"}:
        repaired = local_repair(raw_text, report)
        repaired = repair_image_roots(repaired, args.raw_md, args.out_dir, images_target, report)
        if args.mode == "local":
            output_md.write_text(repaired, encoding="utf-8")
        else:
            prepass_md.write_text(repaired, encoding="utf-8")

    if args.mode in {"agent", "local-then-agent", "codex", "local-then-codex"}:
        write_agent_prompt(
            prompt_path,
            args.pdf,
            args.raw_md,
            images_target,
            args.guide,
            output_md,
            notes_md,
            prepass_md if args.mode in {"local-then-agent", "local-then-codex"} else None,
            args.context_file,
        )
        report.agent_prompt = prompt_path.as_posix()
        env_extra = {
            "OCR_REPAIR_PROMPT": prompt_path.as_posix(),
            "OCR_REPAIR_PDF": args.pdf.as_posix(),
            "OCR_REPAIR_RAW_MD": args.raw_md.as_posix(),
            "OCR_REPAIR_IMAGES_DIR": images_target.as_posix(),
            "OCR_REPAIR_GUIDE": args.guide.as_posix(),
            "OCR_REPAIR_OUTPUT_MD": output_md.as_posix(),
            "OCR_REPAIR_NOTES_MD": notes_md.as_posix(),
            "OCR_REPAIR_CONTEXT_FILES": os.pathsep.join(path.as_posix() for path in args.context_file),
        }
        if args.mode in {"codex", "local-then-codex"}:
            codex_command = build_codex_command(args, last_message_path)
            report.agent_command = shlex.join(codex_command)
            report.agent_last_message = last_message_path.as_posix()
            if args.dry_run_agent:
                print(report.agent_command)
                write_notes(report)
                write_report_json(report, report_json)
                return 0
            run_codex_exec(codex_command, prompt_path, env_extra)
        else:
            report.agent_command = args.agent_command
            if args.dry_run_agent:
                print(report.agent_command)
                write_notes(report)
                write_report_json(report, report_json)
                return 0
            run_agent_command(args.agent_command, prompt_path, env_extra)
        if not output_md.exists():
            raise SystemExit(f"agent command did not create repaired Markdown: {output_md}")

    final_text = output_md.read_text(encoding="utf-8")
    page_count_after, page_sequence_after_ok = count_pages(final_text)
    report.page_count_after = page_count_after
    report.page_sequence_ok = page_sequence_before_ok and page_sequence_after_ok and page_count_before == page_count_after
    inspect_images(final_text, args.out_dir, images_target, report)
    report.residual_spaced_latin = find_residual_spaced_latin(final_text)

    if args.kb_units:
        write_kb_units(output_md, args.kb_units, args.pdf)
        report.kb_units = args.kb_units.as_posix()

    write_notes(report)
    write_report_json(report, report_json)

    print(f"wrote repaired Markdown: {output_md}")
    print(f"wrote repair notes: {notes_md}")
    print(f"wrote repair report: {report_json}")
    if report.kb_units:
        print(f"wrote KB units: {report.kb_units}")
    if report.missing_images:
        print(f"WARN missing referenced images: {len(report.missing_images)}")
    if report.residual_spaced_latin:
        print(f"WARN residual spaced-latin candidates: {len(report.residual_spaced_latin)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
