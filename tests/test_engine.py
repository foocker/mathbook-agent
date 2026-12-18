from __future__ import annotations

import tempfile
import unittest
import hashlib
import json
import sys
import contextlib
import io
import os
from unittest.mock import patch
from dataclasses import replace
from pathlib import Path

from mathbook.artifacts import canonical_blueprint_chapter_count, chapter_fingerprint, find_chapter, is_placeholder, normalize_blueprint_chapter_headings, outline_fingerprint
from mathbook.config import load_config, write_config
from mathbook.engine import (
    _chapter_kb_context,
    _query_terms,
    _prepare_afterword_workspace,
    _task_prompt,
    ensure_afterword_wiring,
    fix_next,
    inspect,
    run_afterword_scoped,
    run_next,
)
from mathbook.experience import capture_experiment, load_experience_store
from mathbook.gates import gate_status, set_gate_status, write_gate
from mathbook.models import Check, ProjectConfig, ProjectStatus
from mathbook.models import SkillConfig
from mathbook.cli import command_init, load_local_environment
from mathbook.cli import command_gate
from mathbook.cli import command_run
from mathbook.cli import command_finalize
from mathbook.cli import command_cover_review
from mathbook.cli import command_chapters
from mathbook.cli import command_migrate
from mathbook.cli import command_skills
from mathbook.cli import command_issues, command_lint, command_figure_review
from mathbook.cli import _default_agent_command, _resolve_experiment_repo, _selected_roles
from mathbook.models import AgentConfig, ExperienceConfig, PageBudgetConfig
from mathbook.engine import _role_prompt
from mathbook.skills import SkillRegistry
from mathbook.checks import afterword_check, book_template_check, figure_check, kb_integrity_check, page_budget_check, qr_check, record_chapter_visual_review, repair_integrity_check, style_contract_check, tex_lint_check
from mathbook.issues import parse_problem_inbox
from mathbook.studio import (
    StudioSession,
    _chapter_acceptance_blockers,
    _config_for_session,
    _approve_current_gate,
    _auto_accept_source_gate,
    advance_to_calibration,
    _expand_selector,
    _print_menu,
    _planned_chapter_count,
    _read_biography_settings,
    _stage_has_run,
    build_serial,
    load_session,
    revise_outline,
    revise_project,
    revise_current_chapter,
    run_afterword_workflow,
    run_cover_workflow,
    run_repairs,
    _role_for_stage,
    save_session,
    studio_loop,
)
from mathbook.source_audit import source_fingerprint
from mathbook.ingest import add_reference_source
from mathbook.initialization import configure_source_plan, load_source_plan, is_directory_instruction
from mathbook.templates import registered_templates
from mathbook.runner import _is_bulk_asset_line, _pump, ensure_generated_workspace_contract, recover_stale_runs, run_agent
from mathbook.viewer import run_figure_workflow


class Args:
    pass


class MathBookEngineTests(unittest.TestCase):
    def temp_root(self) -> Path:
        return Path(tempfile.mkdtemp(prefix="mathbook-v2-test-"))

    def init_project(self, suffix: str = ".tex") -> tuple[Path, ProjectConfig]:
        base = self.temp_root()
        source = base / f"source{suffix}"
        source.write_text("\\section{Source}\n" if suffix == ".tex" else "source", encoding="utf-8")
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "Reusable Test Book"
        args.chapter_count = None
        args.adopt = False
        command_init(args)
        return repo, load_config(repo)

    def approve(self, path: Path, title: str, kind: str, fingerprint: str = "") -> None:
        if kind == "outline" and not fingerprint:
            fingerprint = outline_fingerprint(path.parents[2])
        write_gate(path, title, kind, fingerprint)
        text = path.read_text(encoding="utf-8").replace("Status: pending", "Status: approved")
        path.write_text(text, encoding="utf-8")

    def write_chapter(self, repo: Path, chapter: str) -> None:
        path = repo / "chapters" / f"{chapter}-draft.tex"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\\chapter{Generic}\n" + ("Mathematical prose. " * 30), encoding="utf-8")
        claims = repo / "claims" / f"{chapter}.json"
        claims.parent.mkdir(parents=True, exist_ok=True)
        claims.write_text(f'{{"chapter":"{chapter}","claims":[]}}\n', encoding="utf-8")
        book = repo / "book.tex"
        relative = path.relative_to(repo).with_suffix("").as_posix()
        text = book.read_text(encoding="utf-8") if book.exists() else "\\begin{document}\n\\end{document}\n"
        if f"\\include{{{relative}}}" not in text:
            text = text.replace("\\end{document}", f"\\include{{{relative}}}\n\\end{{document}}")
            book.write_text(text, encoding="utf-8")

    def write_repaired_source(self, repo: Path, source_id: str, folder: str | None = None) -> Path:
        base = repo / "sources" / "repaired"
        if folder:
            base = base / folder
        base.mkdir(parents=True, exist_ok=True)
        repaired = base / f"{source_id}.repaired.md"
        repaired.write_text(f"<!-- page 1 -->\n# {source_id}\nText.\n", encoding="utf-8")
        (base / f"{source_id}.repair-notes.md").write_text("# Notes\n\nReviewed.\n", encoding="utf-8")
        (base / f"{source_id}.repair-report.json").write_text(json.dumps({
            "page_count_before": 1,
            "page_count_after": 1,
            "page_sequence_ok": True,
            "missing_images": [],
            "residual_spaced_latin": [],
        }), encoding="utf-8")
        return repaired

    def test_tex_project_advances_through_two_calibration_gates(self) -> None:
        repo, config = self.init_project(".tex")
        config = replace(config, calibration_chapters=("01", "02"))
        self.assertEqual(inspect(config).stage, "kb_build")
        run_next(config)
        self.assertEqual(inspect(config).stage, "source_review")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")

        self.write_chapter(repo, "01")
        self.approve(
            repo / "logs" / "human-gates" / "first-chapter-01.md",
            config.title,
            "chapter",
            chapter_fingerprint(repo, "01"),
        )
        self.assertEqual(inspect(config).stage, "chapter_02_draft")

        self.write_chapter(repo, "02")
        self.approve(
            repo / "logs" / "human-gates" / "chapter-02.md",
            config.title,
            "chapter",
            chapter_fingerprint(repo, "02"),
        )
        self.assertEqual(inspect(config).stage, "serial_ready")

    def test_init_uses_bundled_elegantbook_template(self) -> None:
        repo, config = self.init_project(".tex")
        book = (repo / "book.tex").read_text(encoding="utf-8")
        self.assertIn("{elegantbook}", book)
        self.assertIn("\\input{preamble}", book)
        self.assertTrue((repo / "elegantbook.cls").exists())
        self.assertTrue((repo / "preamble.tex").exists())
        self.assertEqual(config.calibration_chapters, ("01",))
        self.assertEqual(config.optional_review_chapters, ("02",))
        self.assertTrue((repo / "AGENTS.md").exists())
        self.assertEqual(config.template, "elegantbook")
        self.assertIn("elegantbook", registered_templates())
        self.assertEqual(book_template_check(repo, config.template).status, "pass")

    def test_project_setup_wizard_saves_feature_and_review_choices(self) -> None:
        base = self.temp_root()
        source = base / "source.tex"
        source.write_text("\\section{Source}\n", encoding="utf-8")
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "Kickoff Choices"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.require_project_setup = True
        command_init(args)
        config = load_config(repo)
        self.assertEqual(inspect(config).stage, "project_setup")

        answers = ["A geometry book.", "", "s,q", "n", "n", "q"]
        with patch("mathbook.studio.configure_source_plan") as source_plan, patch(
            "builtins.input", side_effect=answers
        ):
            self.assertEqual(studio_loop(config, once=False), 0)
        source_plan.assert_called_once()

        saved = load_config(repo)
        self.assertTrue(saved.project_setup_complete)
        self.assertEqual(saved.template, "elegantbook")
        self.assertEqual(saved.editorial_features, {
            "stories": True,
            "quotations": True,
            "web_artwork_search": False,
        })
        self.assertFalse(saved.modules["figures"])
        self.assertFalse(saved.skills["math_figures"].enabled)
        self.assertFalse(saved.skills["artwork_search"].enabled)
        self.assertEqual(saved.calibration_chapters, ())
        self.assertEqual(saved.optional_review_chapters, ())

    def test_unconfirmed_setup_blocks_noninteractive_work(self) -> None:
        repo, config = self.init_project(".tex")
        config = replace(config, project_setup_complete=False)
        write_config(config)
        self.assertEqual(inspect(config).stage, "project_setup")
        self.assertEqual(run_next(config).stage, "project_setup")
        with patch("builtins.input", side_effect=AssertionError("once mode must not prompt")):
            self.assertEqual(studio_loop(config, once=True), 1)

    def test_first_chapter_review_can_be_disabled(self) -> None:
        repo, config = self.init_project(".tex")
        config = replace(config, chapter_count=2, calibration_chapters=())
        run_next(config)
        self.assertEqual(inspect(config).stage, "source_review")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        configured = replace(config, agent=AgentConfig(command="fake"))

        def write_current_chapter(updated, status, roles, agent_command, instruction="") -> None:
            self.write_chapter(repo, status.current_chapter)

        session = StudioSession()
        with patch("mathbook.engine._run_role_chain", side_effect=write_current_chapter), patch(
            "mathbook.engine._compile_book"
        ):
            status = run_next(configured, chapter="01")
            self.assertEqual(status.stage, "serial_ready")
            self.assertEqual(status.current_chapter, "02")
            self.assertFalse((repo / "logs" / "human-gates" / "first-chapter-01.md").exists())

            final_stage = advance_to_calibration(configured, session)

        self.assertTrue(session.chapter01_approved)
        self.assertFalse(is_placeholder(find_chapter(repo, "02")))
        self.assertFalse((repo / "logs" / "human-gates" / "first-chapter-01.md").exists())
        self.assertNotEqual(final_stage, "chapter_01_review")

    def test_init_never_creates_git_metadata_in_the_experiment(self) -> None:
        repo, _ = self.init_project(".tex")
        self.assertFalse((repo / ".git").exists())

    def test_local_env_is_loaded_without_overriding_existing_environment(self) -> None:
        env_root = self.temp_root()
        (env_root / ".env").write_text("MATHBOOK_TEST_LOCAL_ENV=from-dotenv\n", encoding="utf-8")
        os.environ.pop("MATHBOOK_TEST_LOCAL_ENV", None)
        with patch("mathbook.cli.Path.cwd", return_value=env_root):
            self.assertEqual(load_local_environment(), env_root / ".env")
        self.assertEqual(os.environ.get("MATHBOOK_TEST_LOCAL_ENV"), "from-dotenv")
        os.environ["MATHBOOK_TEST_LOCAL_ENV"] = "existing"
        with patch("mathbook.cli.Path.cwd", return_value=env_root):
            load_local_environment()
        self.assertEqual(os.environ.get("MATHBOOK_TEST_LOCAL_ENV"), "existing")
        os.environ.pop("MATHBOOK_TEST_LOCAL_ENV", None)

    def test_directory_initialization_input_is_rejected(self) -> None:
        repo, config = self.init_project(".tex")
        self.assertTrue(is_directory_instruction(config, f'"{repo}"'))
        self.assertFalse(is_directory_instruction(config, "Describe a book about geometry"))

    def test_studio_reprompts_after_directory_input(self) -> None:
        repo, config = self.init_project(".tex")
        answers = [f'"{repo}"', "A middle-school geometry book with a visual style.", "q"]
        with patch("builtins.input", side_effect=answers):
            self.assertEqual(studio_loop(config, once=False), 0)
        prompt = (repo / "blueprint" / "initialization-prompt.md").read_text(encoding="utf-8")
        self.assertIn("middle-school geometry", prompt)
        self.assertNotIn(str(repo), prompt)

    def test_interactive_studio_waits_for_a_menu_choice_before_advancing(self) -> None:
        repo, config = self.init_project(".tex")
        prompt = repo / "blueprint" / "initialization-prompt.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("A geometry book.\n", encoding="utf-8")
        with patch("mathbook.studio._advance_safely") as advance, patch("builtins.input", return_value="q"):
            self.assertEqual(studio_loop(config, once=False), 0)
        advance.assert_not_called()

    def test_studio_refresh_does_not_advance_the_workflow(self) -> None:
        repo, config = self.init_project(".tex")
        prompt = repo / "blueprint" / "initialization-prompt.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("A geometry book.\n", encoding="utf-8")
        with patch("mathbook.studio._advance_safely") as advance, patch("builtins.input", side_effect=["s", "q"]):
            self.assertEqual(studio_loop(config, once=False), 0)
        advance.assert_not_called()

    def test_stale_run_records_are_recovered(self) -> None:
        repo, _ = self.init_project(".tex")
        run = repo / ".mathbook" / "runs" / "old-run"
        run.mkdir(parents=True, exist_ok=True)
        (run / "status.json").write_text(
            json.dumps({"status": "running", "stage": "chapter_01_draft", "started_at": "2000-01-01T00:00:00"}),
            encoding="utf-8",
        )
        self.assertEqual(recover_stale_runs(repo, 1), 1)
        status = json.loads((run / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "abandoned")

    def test_studio_auto_accepts_clean_pending_source_audit_before_outline(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        run_next(config)
        source_gate = repo / "logs" / "human-gates" / "source.md"
        set_gate_status(source_gate, "pending", "Automated audit notes are informational for Studio.")
        self.assertTrue(_auto_accept_source_gate(config))
        self.assertEqual(gate_status(source_gate), "approved")

    def test_studio_preserves_source_revision_decision(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        run_next(config)
        source_gate = repo / "logs" / "human-gates" / "source.md"
        set_gate_status(source_gate, "revise", "Repair the source before drafting.")
        self.assertFalse(_auto_accept_source_gate(config))
        self.assertEqual(gate_status(source_gate), "revise")

    def test_native_source_markers_block_before_kb(self) -> None:
        repo, config = self.init_project(".md")
        source = repo / config.source_path
        source.write_text("# Native\n\nMissing symbol ?? and replacement \ufffd.\n", encoding="utf-8")
        status = inspect(config)
        self.assertEqual(status.stage, "source_integrity")
        check = next(check for check in status.checks if check.name == "source_integrity")
        self.assertIn("unresolved_question_marks", check.message)
        self.assertIn("replacement_characters", check.message)

    def test_kb_integrity_detects_native_source_edits(self) -> None:
        repo, config = self.init_project(".md")
        run_next(config)
        source = repo / config.source_path
        source.write_text("# Source\n\nChanged after indexing.\n", encoding="utf-8")
        check = kb_integrity_check(config)
        self.assertEqual(check.status, "block")
        self.assertIn("stale_text", check.message)

    def test_fingerprinted_source_gate_becomes_stale_when_source_changes(self) -> None:
        repo, config = self.init_project(".md")
        run_next(config)
        gate = repo / "logs" / "human-gates" / "source.md"
        write_gate(gate, config.title, "source", source_fingerprint(config))
        set_gate_status(gate, "approved", expected_fingerprint=source_fingerprint(config))
        self.assertEqual(inspect(config).stage, "outline_review")

        source = repo / config.source_path
        source.write_text("# Source\n\nChanged after approval.\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "kb_integrity")
        run_next(config)
        self.assertEqual(inspect(config).stage, "source_review")

    def test_outline_approval_becomes_stale_when_reviewed_artifacts_change(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        run_next(config)
        source_gate = repo / "logs" / "human-gates" / "source.md"
        self.approve(source_gate, config.title, "source", source_fingerprint(config))
        run_next(config)

        outline_gate = repo / "logs" / "human-gates" / "outline.md"
        self.approve(outline_gate, config.title, "outline")
        self.assertEqual(inspect(config).stage, "chapter_01_draft")
        (repo / "blueprint" / "stage1-blueprint.md").write_text(
            "# Changed after approval\n\n### 01. Revised Foundations\n",
            encoding="utf-8",
        )
        self.assertEqual(inspect(config).stage, "outline_review")
        run_next(config)
        self.assertEqual(gate_status(outline_gate), "pending")

    def test_studio_outline_approval_fingerprints_after_heading_normalization(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        run_next(config)
        source_gate = repo / "logs" / "human-gates" / "source.md"
        self.approve(source_gate, config.title, "source", source_fingerprint(config))
        run_next(config)
        outline = repo / "blueprint" / "stage1-blueprint.md"
        outline.write_text("### 1. Foundations\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "outline_review")
        self.assertTrue(_approve_current_gate(config))
        gate = repo / "logs" / "human-gates" / "outline.md"
        self.assertEqual(gate_status(gate, outline_fingerprint(repo)), "approved")

    def test_config_rejects_string_values_for_boolean_fields(self) -> None:
        repo, config = self.init_project(".tex")
        config_path = repo / "book.toml"
        original = config_path.read_text(encoding="utf-8")
        cases = [
            ("figures = true", 'figures = "false"', "modules.figures"),
            (
                '[skills.decorative_images]\nadapter = "bundled"\nskill = "gpt-image-2"\nenabled = true',
                '[skills.decorative_images]\nadapter = "bundled"\nskill = "gpt-image-2"\nenabled = "false"',
                "skills.decorative_images.enabled",
            ),
        ]
        for old, new, expected in cases:
            with self.subTest(field=expected):
                config_path.write_text(original.replace(old, new, 1), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, expected):
                    load_config(repo)
        config_path.write_text(original, encoding="utf-8")

    def test_configured_agent_command_is_provider_neutral_default(self) -> None:
        with patch.dict(os.environ, {"MATHBOOK_AGENT_COMMAND": "other-agent --input -"}):
            self.assertEqual(_default_agent_command(), "other-agent --input -")

    def test_agent_spawn_failure_is_recorded_as_terminal_failure(self) -> None:
        repo, config = self.init_project(".tex")
        configured = replace(config, agent=AgentConfig(command="fake-agent", timeout_seconds=30))
        with patch("mathbook.runner.subprocess.Popen", side_effect=OSError("spawn failed")):
            with self.assertRaisesRegex(OSError, "spawn failed"):
                run_agent(configured, "test prompt", "spawn-failure")
        run_dir = next((repo / ".mathbook" / "runs").glob("*-spawn-failure"))
        record = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "spawn failed")

    def test_successful_agent_stderr_is_labeled_as_activity(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / ".git").mkdir()
        helper = repo.parent / "agent_stderr.py"
        helper.write_text(
            "import sys\n"
            "sys.stdin.read()\n"
            "print('normal progress', file=sys.stderr)\n",
            encoding="utf-8",
        )
        configured = replace(
            config,
            agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30),
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            run_agent(configured, "test prompt", "stderr-label")
        rendered = output.getvalue()
        self.assertIn("[agent-log] normal progress", rendered)
        self.assertNotIn("[agent-error]", rendered)
        self.assertFalse((repo / ".git").exists())
        self.assertIn("intentionally not a Git repository", (repo / "AGENTS.md").read_text(encoding="utf-8"))
        run_dir = next((repo / ".mathbook" / "runs").glob("*-stderr-label"))
        self.assertIn("Do not run Git commands", (run_dir / "prompt.md").read_text(encoding="utf-8"))

    def test_agent_log_stream_suppresses_repeated_diff_lines_but_keeps_full_log(self) -> None:
        destination = self.temp_root() / "stderr.md"
        stream = io.StringIO("diff --git a/a b/a\n+same gate line\ncheck one\ndiff --git a/a b/a\n+same gate line\ncheck two\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _pump(stream, destination, "agent-log")
        rendered = output.getvalue()
        self.assertEqual(rendered.count("+same gate line"), 1)
        self.assertIn("suppressed 2 repeated streamed diff line(s)", rendered)
        self.assertEqual(destination.read_text(encoding="utf-8").count("+same gate line"), 2)

    def test_long_agent_run_prints_heartbeat(self) -> None:
        repo, config = self.init_project(".tex")
        helper = repo.parent / "slow_agent.py"
        helper.write_text("import sys, time\nsys.stdin.read()\ntime.sleep(0.35)\n", encoding="utf-8")
        configured = replace(config, agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=5))
        output = io.StringIO()
        with patch.dict(os.environ, {"MATHBOOK_HEARTBEAT_SECONDS": "0.1"}), contextlib.redirect_stdout(output):
            run_agent(configured, "wait", "heartbeat-test")
        self.assertIn("still running: heartbeat-test", output.getvalue())

    def test_source_integrity_run_reports_partial_progress(self) -> None:
        repo, config = self.init_project(".md")
        source = repo / config.source_path
        source.write_text("# Source\n\nMissing ?? and another ??.\n", encoding="utf-8")
        helper = repo.parent / "repair_one_marker.py"
        helper.write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "source=Path(os.environ['MATHBOOK_REPO'])/'sources'/'native-md'/'source.md'\n"
            "source.write_text(source.read_text(encoding='utf-8').replace('Missing ??', 'Missing symbol', 1), encoding='utf-8')\n",
            encoding="utf-8",
        )
        configured = replace(config, agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=5))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            run_agent(configured, "repair", "source_integrity")
        rendered = output.getvalue()
        self.assertIn("source repair progress: unresolved-markers=2->1", rendered)
        self.assertIn("sources/native-md/source.md", rendered)
        run = next((repo / ".mathbook" / "runs").glob("*-source_integrity"))
        status = json.loads((run / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["source_markers_initial"], 2)
        self.assertEqual(status["source_markers_current"], 1)

    def test_bulk_ocr_image_paths_are_recognized_for_terminal_suppression(self) -> None:
        self.assertTrue(_is_bulk_asset_line("E:\\book\\sources\\repaired\\source\\imgs\\figure.jpg\n"))
        self.assertTrue(_is_bulk_asset_line("E:\\book\\.mathbook\\ocr-staging\\source\\imgs\\figure.png\n"))
        self.assertFalse(_is_bulk_asset_line("E:\\book\\figures\\chapter-01.tex\n"))

    def test_chapter_reviser_prompt_uses_explicit_units_and_forbids_source_scan(self) -> None:
        repo, config = self.init_project(".tex")
        chapter = repo / "chapters" / "01-draft.tex"
        chapter.write_text("\\chapter{Visual geometry}\n", encoding="utf-8")
        (repo / "claims" / "01.json").write_text(
            '{"chapter":"01","claims":[{"sources":[{"unit_id":"source-l3-0123456789"}]}]}\n',
            encoding="utf-8",
        )
        kb = repo / "sources" / "kb" / "source.units.jsonl"
        kb.parent.mkdir(parents=True, exist_ok=True)
        kb.write_text(
            json.dumps({
                "id": "source-l3-0123456789",
                "heading": "Relevant",
                "text": "Triangle construction.",
                "source_file": "sources/repaired/source.md",
                "source_stage": "repaired",
                "page": 8,
                "anchors": {"line_start": 101, "line_end": 108},
            }) + "\n"
            + json.dumps({"id": "source-l5-abcdef0123", "heading": "Irrelevant", "text": "Gauss Bonnet curvature."}) + "\n",
            encoding="utf-8",
        )
        (repo / "blueprint" / "stage1-blueprint.md").write_text(
            "### 1. Visual geometry\n- Core source: `source-l3-0123456789`.\n\n### 2. Next\n- Core source: `source-l5-abcdef0123`.\n",
            encoding="utf-8",
        )
        status = ProjectStatus("chapter_01_draft", "revise Chapter 01", (), current_chapter="01")
        prompt = _task_prompt(
            config,
            status,
            "Role: chapter-reviser\nRole contract: revise.\n\nAdditional human instruction:\nAdd figures.",
        )
        kb_context = _chapter_kb_context(repo, "01")
        self.assertIn("source-l3-0123456789", kb_context)
        self.assertIn("page 8", kb_context)
        self.assertIn("lines 101-108", kb_context)
        self.assertNotIn("source-l5-abcdef0123", kb_context)
        self.assertIn("Do not recursively enumerate", prompt)
        self.assertIn("do not list OCR images", prompt)
        self.assertNotIn("Gauss Bonnet curvature", prompt)

    def test_chapter_kb_context_falls_back_when_explicit_unit_id_is_stale(self) -> None:
        repo, _ = self.init_project(".tex")
        chapter = repo / "chapters" / "01-draft.tex"
        chapter.write_text("\\chapter{正交投影}\n", encoding="utf-8")
        (repo / "claims" / "01.json").write_text(
            '{"chapter":"01","claims":[{"sources":[{"unit_id":"missing-l9-0123456789"}]}]}\n',
            encoding="utf-8",
        )
        (repo / "blueprint" / "stage1-blueprint.md").write_text(
            "### 1. 正交投影\n本章讨论正交投影与向量分解。\n\n### 2. 其他主题\n无关内容。\n",
            encoding="utf-8",
        )
        kb = repo / "sources" / "kb" / "source.units.jsonl"
        kb.parent.mkdir(parents=True, exist_ok=True)
        kb.write_text(
            json.dumps({"id": "source-l2-0123456789", "heading": "正交投影", "text": "向量的正交投影与分解。"}) + "\n"
            + json.dumps({"id": "source-l7-abcdef0123", "heading": "球面曲率", "text": "Gauss Bonnet curvature."}) + "\n",
            encoding="utf-8",
        )

        context = _chapter_kb_context(repo, "01")
        self.assertIn("未找到明确引用的单元 ID", context)
        self.assertIn("source-l2-0123456789", context)
        self.assertNotIn("source-l7-abcdef0123", context)

    def test_kb_query_terms_keep_math_terms_and_ignore_boilerplate(self) -> None:
        terms = _query_terms("本章讨论特征值与向量空间，使用 \\alpha 和 \\frac{a}{b} eigenvalue.")
        self.assertIn("特征值", terms)
        self.assertIn("向量", terms)
        self.assertIn("alpha", terms)
        self.assertIn("eigenvalue", terms)
        self.assertNotIn("frac", terms)
        self.assertNotIn("chapter", terms)

    def test_workspace_upgrade_never_removes_nonempty_git_metadata(self) -> None:
        repo, _ = self.init_project(".tex")
        git_dir = repo / ".git"
        git_dir.mkdir()
        sentinel = git_dir / "config"
        sentinel.write_text("test", encoding="utf-8")
        ensure_generated_workspace_contract(repo)
        self.assertTrue(sentinel.exists())

    def test_cancelled_agent_run_does_not_suppress_stage_retry(self) -> None:
        repo, _ = self.init_project(".tex")
        run_dir = repo / ".mathbook" / "runs" / "20260719-outline_review-outline-planner"
        run_dir.mkdir(parents=True)
        status = run_dir / "status.json"
        status.write_text('{"status":"cancelled"}\n', encoding="utf-8")
        self.assertFalse(_stage_has_run(repo, "outline_review"))
        status.write_text('{"status":"completed"}\n', encoding="utf-8")
        self.assertTrue(_stage_has_run(repo, "outline_review"))

    def test_serial_build_uses_contiguous_approved_blueprint_sequence(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "blueprint" / "stage1-blueprint.md").write_text(
            "\n".join(f"### {number}. Chapter {number}" for number in range(1, 13)) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(_planned_chapter_count(config), 12)
        session = StudioSession(chapter01_approved=True)
        with patch("mathbook.studio.draft_chapter_once") as draft:
            build_serial(config, session)
        self.assertEqual([call.args[1] for call in draft.call_args_list], [f"{number:02d}" for number in range(2, 13)])

    def test_serial_build_skips_existing_chapter02_when_optional_review_is_off(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "blueprint" / "stage1-blueprint.md").write_text(
            "\n".join(f"### {number:02d}. Chapter {number}" for number in range(1, 5)) + "\n",
            encoding="utf-8",
        )
        chapter02 = repo / "chapters" / "02-draft.tex"
        chapter02.parent.mkdir(parents=True, exist_ok=True)
        chapter02.write_text("\\chapter{Two}\n" + ("Text. " * 100), encoding="utf-8")
        session = StudioSession(chapter01_approved=True, review_chapter02=False)
        with patch("mathbook.studio.draft_chapter_once") as draft:
            build_serial(config, session)
        self.assertEqual([call.args[1] for call in draft.call_args_list], ["03", "04"])

    def test_chapter01_menu_presents_two_complete_routes_without_extra_batch_step(self) -> None:
        status = ProjectStatus("chapter_01_review", "review", (), current_chapter="01")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_menu(status, StudioSession())
        rendered = output.getvalue()
        self.assertIn("[1] 第01章满意：接受并自动写完后续章节", rendered)
        self.assertIn("[2] 第01章满意：接受并先审第02章", rendered)
        self.assertNotIn("[A]", rendered)
        self.assertNotIn("[B]", rendered)
        self.assertNotIn("[P]", rendered)

    def test_chapter02_menu_has_one_accept_and_continue_action(self) -> None:
        status = ProjectStatus("chapter_02_review", "review", (), current_chapter="02")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_menu(status, StudioSession(chapter01_approved=True, review_chapter02=True))
        rendered = output.getvalue()
        self.assertIn("[1] 第02章满意：接受并自动写完后续章节", rendered)
        self.assertNotIn("[2]", rendered)
        self.assertNotIn("[B]", rendered)
        self.assertNotIn("[P]", rendered)

    def test_human_gate_menu_does_not_offer_no_op_auto_continue(self) -> None:
        status = ProjectStatus("outline_review", "review", ())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_menu(status, StudioSession())
        rendered = output.getvalue()
        self.assertIn("[G] 接受当前人工复核", rendered)
        self.assertIn("[R] 修订大纲", rendered)
        self.assertNotIn("[A]", rendered)

    def test_serial_ready_menu_keeps_batch_action_only_for_resume(self) -> None:
        status = ProjectStatus("serial_ready", "draft", ())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_menu(status, StudioSession(chapter01_approved=True))
        self.assertIn("[B] 继续生成尚未完成的章节", output.getvalue())

    def test_planned_chapter_count_accepts_chinese_chapter_headings(self) -> None:
        repo, config = self.init_project(".tex")
        blueprint = repo / "blueprint" / "stage1-blueprint.md"
        blueprint.write_text(
            "# Blueprint\n\n" + "\n".join(f"### \u7b2c {number} \u7ae0 Chapter {number}" for number in range(1, 10)) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(_planned_chapter_count(config), 9)
        self.assertEqual(normalize_blueprint_chapter_headings(repo), 9)
        self.assertEqual(canonical_blueprint_chapter_count(repo), 9)
        self.assertIn("### 01. Chapter 1", blueprint.read_text(encoding="utf-8"))

    def test_planned_chapter_count_accepts_titled_budget_rows(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "blueprint" / "stage1-blueprint.md").unlink(missing_ok=True)
        budget = repo / "blueprint" / "page-budget.md"
        budget.write_text(
            "| Chapter | Pages |\n|---|---:|\n"
            + "\n".join(f"| {number:02d} Chapter title | 12 |" for number in range(1, 10))
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(_planned_chapter_count(config), 9)

    def test_canonical_blueprint_rejects_gaps_and_duplicate_numbers(self) -> None:
        repo, _ = self.init_project(".tex")
        blueprint = repo / "blueprint" / "stage1-blueprint.md"
        blueprint.write_text("### 01. One\n### 03. Three\n### 03. Duplicate\n", encoding="utf-8")
        self.assertIsNone(canonical_blueprint_chapter_count(repo))

    def test_chapter_acceptance_ignores_only_its_pending_gate(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "book.pdf").write_bytes(b"pdf")
        status = ProjectStatus(
            "chapter_01_review",
            "review",
            (
                Check("figures", "block", "reviewed=1/6"),
                Check("chapter_01_gate", "block", "pending"),
            ),
            current_chapter="01",
        )
        with patch("mathbook.studio.inspect", return_value=status):
            self.assertEqual(_chapter_acceptance_blockers(config, "01"), ["figures: reviewed=1/6"])

    def test_chapter_acceptance_requires_a_fresh_compiled_pdf(self) -> None:
        repo, config = self.init_project(".tex")
        chapter = repo / "chapters" / "01-draft.tex"
        chapter.write_text("\\chapter{One}\n" + "Text. " * 100, encoding="utf-8")

        blockers = _chapter_acceptance_blockers(config, "01")
        self.assertTrue(any(item.startswith("compiled_pdf: book.pdf is missing") for item in blockers))

        pdf = repo / "book.pdf"
        pdf.write_bytes(b"pdf")
        os.utime(pdf, (chapter.stat().st_mtime - 10, chapter.stat().st_mtime - 10))
        blockers = _chapter_acceptance_blockers(config, "01")
        self.assertTrue(any("older than the chapter" in item for item in blockers))

        os.utime(pdf, (chapter.stat().st_mtime + 10, chapter.stat().st_mtime + 10))
        blockers = _chapter_acceptance_blockers(config, "01")
        self.assertFalse(any(item.startswith("compiled_pdf:") for item in blockers))

    def test_chapter_visual_acceptance_records_external_and_inline_figures(self) -> None:
        repo, _ = self.init_project(".tex")
        chapter = repo / "chapters" / "01-draft.tex"
        figure = repo / "figures" / "diagram.tex"
        figure.parent.mkdir(parents=True, exist_ok=True)
        figure.write_text("\\begin{tikzpicture}\\end{tikzpicture}\n", encoding="utf-8")
        chapter.write_text(
            "\\chapter{One}\n"
            "\\input{figures/diagram.tex}\n"
            "\\begin{tikzpicture}\\end{tikzpicture}\n",
            encoding="utf-8",
        )
        (repo / "book.pdf").write_bytes(b"reviewed book")

        blocked = figure_check(repo, "01")
        self.assertEqual(blocked.status, "block")
        self.assertIn("individually_reviewed=0/1", blocked.message)
        self.assertIn("inline_reviewed=0/1", blocked.message)

        record_chapter_visual_review(repo, "01")
        passed = figure_check(repo, "01")
        self.assertEqual(passed.status, "pass")
        self.assertIn("individually_reviewed=1/1", passed.message)
        self.assertIn("inline_reviewed=1/1", passed.message)

        chapter.write_text(chapter.read_text(encoding="utf-8") + "% changed\n", encoding="utf-8")
        stale = figure_check(repo, "01")
        self.assertEqual(stale.status, "block")
        self.assertIn("inline_reviewed=0/1", stale.message)

    def test_outline_revision_records_instruction_and_reruns_planner(self) -> None:
        repo, config = self.init_project(".tex")
        gate = repo / "logs" / "human-gates" / "outline.md"
        write_gate(gate, config.title, "outline")
        with patch("builtins.input", return_value="Strengthen the visual geometry progression."), patch(
            "mathbook.studio.run_next"
        ) as rerun:
            revise_outline(config)
        self.assertEqual(gate_status(gate), "revise")
        self.assertIn("Strengthen the visual geometry progression", gate.read_text(encoding="utf-8"))
        rerun.assert_called_once_with(
            config,
            roles=("outline-planner",),
            instruction="Strengthen the visual geometry progression.",
        )
        rows = [json.loads(line) for line in (repo / "logs" / "revisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["status"] for row in rows], ["requested", "completed"])
        self.assertEqual(rows[-1]["target"], "outline")
        self.assertIn("logs/human-gates/outline.md", rows[-1]["changed_files"])

    def test_chapter_review_repair_accepts_free_form_instruction(self) -> None:
        repo, config = self.init_project(".tex")
        refreshed = ProjectStatus("figure_authoring", "prepare figures", (), current_chapter="01")
        instruction = "This is a book-wide issue: geometry chapters need concrete figures."
        with patch("builtins.input", return_value=instruction), patch(
            "mathbook.studio.draft_chapter_once", return_value=refreshed
        ) as revise:
            revise_current_chapter(config, "01")
        revise.assert_called_once_with(
            config,
            "01",
            roles=("chapter-reviser",),
            force=True,
            instruction=instruction,
        )
        rows = [json.loads(line) for line in (repo / "logs" / "revisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["source"], "direct")
        self.assertEqual(rows[-1]["target"], "chapter-01")

    def test_direct_project_repair_runs_agent_validates_and_records(self) -> None:
        repo, config = self.init_project(".tex")
        configured = replace(config, agent=AgentConfig(command="agent-command"))
        instruction = r"Replace bare qquad with \qquad globally and repair Figure 2.2."
        with patch("mathbook.studio.run_agent") as agent, patch("mathbook.studio._validate_repair") as validate:
            revise_project(configured, instruction)
        agent.assert_called_once()
        self.assertIn(instruction, agent.call_args.args[1])
        validate.assert_called_once_with(configured, "repair-direct")
        rows = [json.loads(line) for line in (repo / "logs" / "revisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["status"] for row in rows], ["requested", "completed"])
        self.assertTrue(all(row["source"] == "direct" and row["target"] == "project" for row in rows))

    def test_studio_routes_free_form_repair_input_to_direct_project_repair(self) -> None:
        repo, config = self.init_project(".tex")
        prompt = repo / "blueprint" / "initialization-prompt.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("A geometry book.\n", encoding="utf-8")
        instruction = r"Replace qquad with \qquad globally."
        with patch("builtins.input", side_effect=["r", instruction, "q"]), patch(
            "mathbook.studio.revise_project"
        ) as direct:
            self.assertEqual(studio_loop(config, once=False), 0)
        direct.assert_called_once_with(config, instruction)

    def test_cover_workflow_enables_module_and_forces_cover_stages(self) -> None:
        repo, config = self.init_project(".tex")
        stages: list[str] = []

        def run_cover(updated, **kwargs):
            stage = kwargs["force_stage"]
            stages.append(stage)
            if stage == "cover_authoring":
                cover = repo / "figures" / "cover" / "cover.pdf"
                cover.parent.mkdir(parents=True, exist_ok=True)
                cover.write_bytes(b"pdf")
                book = repo / "book.tex"
                book.write_text(book.read_text(encoding="utf-8").replace("\\begin{document}", "\\cover{figures/cover/cover.pdf}\n\\begin{document}"), encoding="utf-8")
            return inspect(updated)

        with patch("mathbook.studio.run_next", side_effect=run_cover):
            updated = run_cover_workflow(config)
        self.assertTrue(updated.modules["cover"])
        self.assertTrue(load_config(repo).modules["cover"])
        self.assertEqual(stages, ["cover_authoring", "cover_review"])

    def test_forced_cover_stage_runs_agent_and_recompiles(self) -> None:
        repo, config = self.init_project(".tex")
        configured = replace(config, agent=AgentConfig(command="agent-command"))
        with patch("mathbook.engine._run_role_chain") as roles, patch("mathbook.engine._compile_book") as compile_book:
            run_next(configured, force_stage="cover_authoring")
        self.assertEqual(roles.call_args.args[1].stage, "cover_authoring")
        compile_book.assert_called_once_with(configured, "cover_authoring")

    def test_studio_accepts_cover_review_with_preview_path(self) -> None:
        repo, config = self.init_project(".tex")
        cover = repo / "figures" / "cover" / "cover.png"
        cover.parent.mkdir(parents=True, exist_ok=True)
        cover.write_bytes(b"cover")
        book = repo / "book.tex"
        book.write_text(book.read_text(encoding="utf-8").replace("\\begin{document}", "\\cover{figures/cover/cover.png}\n\\begin{document}"), encoding="utf-8")
        preview = repo / "figures" / "cover" / "preview.png"
        preview.write_bytes(b"preview")
        with patch("mathbook.studio.inspect", return_value=ProjectStatus("cover_review", "review cover", ())):
            with patch("builtins.input", return_value="figures/cover/preview.png"):
                self.assertTrue(_approve_current_gate(config))
        review = json.loads((repo / "logs" / "cover-review.json").read_text(encoding="utf-8"))
        self.assertEqual(review["status"], "passed")

    def test_afterword_workflow_uses_scoped_stages_and_explicit_qr(self) -> None:
        repo, config = self.init_project(".tex")
        calls: list[tuple[str, str]] = []

        def run_afterword(updated, **kwargs):
            calls.append((kwargs["force_stage"], kwargs["instruction"]))
            return inspect(updated)

        with patch("mathbook.studio.run_next", side_effect=run_afterword):
            updated = run_afterword_workflow(config, "images/reader-qr.png")
        self.assertTrue(updated.modules["afterword"])
        self.assertTrue(updated.modules["qr"])
        self.assertEqual([stage for stage, _ in calls], ["afterword", "qr_review"])
        self.assertIn("images/reader-qr.png", calls[-1][1])
        self.assertIn("Do not enumerate", calls[0][1])

    def test_afterword_workflow_uses_bundled_qr_by_default(self) -> None:
        repo, config = self.init_project(".tex")
        stages: list[str] = []

        def run_afterword(updated, **kwargs):
            stages.append(kwargs["force_stage"])
            return inspect(updated)

        with patch("mathbook.studio.run_next", side_effect=run_afterword):
            updated = run_afterword_workflow(config)
        self.assertTrue((repo / "images" / "shu-yu-qr.jpg").exists())
        self.assertTrue(updated.modules["qr"])
        self.assertEqual(stages, ["afterword", "qr_review"])

    def test_afterword_prompt_excludes_unrelated_blueprints_and_source_text(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "blueprint" / "unrelated.md").write_text("SENTINEL-UNRELATED-BLUEPRINT\n", encoding="utf-8")
        source = repo / config.source_path
        source.write_text("SENTINEL-FULL-SOURCE-TEXT\n", encoding="utf-8")
        status = ProjectStatus("afterword", "write afterword", (), source=config.source_path)
        prompt = _task_prompt(config, status, "Use QR images/reader-qr.png")
        self.assertIn("## Strict workspace scope", prompt)
        self.assertIn("## Book chapter map", prompt)
        self.assertNotIn("SENTINEL-UNRELATED-BLUEPRINT", prompt)
        self.assertNotIn("SENTINEL-FULL-SOURCE-TEXT", prompt)

    def test_afterword_workspace_contains_full_chapter_text_but_no_images(self) -> None:
        repo, config = self.init_project(".tex")
        self.write_chapter(repo, "01")
        chapter = repo / "chapters" / "01-draft.tex"
        chapter.write_text("\\chapter{Geometry}\nSENTINEL-COMPLETE-CHAPTER\n", encoding="utf-8")
        image = repo / "images" / "large-source-image.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"image")
        workspace = _prepare_afterword_workspace(config)
        try:
            self.assertIn(
                "SENTINEL-COMPLETE-CHAPTER",
                (workspace / "chapters" / "01-draft.tex").read_text(encoding="utf-8"),
            )
            self.assertTrue((workspace / "chapters" / "99-afterword.tex").exists())
            self.assertFalse(any(path.suffix.lower() in {".png", ".jpg", ".jpeg"} for path in workspace.rglob("*")))
        finally:
            __import__("shutil").rmtree(workspace, ignore_errors=True)

    def test_scoped_afterword_restores_protected_template_and_copies_back_only_afterword(self) -> None:
        repo, config = self.init_project(".tex")
        self.write_chapter(repo, "01")
        captured: dict[str, Path] = {}

        def fake_agent(updated, prompt, stage, command_override="", *, workdir=None):
            captured["workdir"] = Path(workdir)
            self.assertNotEqual(Path(workdir), repo)
            self.assertIn("complete chapter TeX files", prompt)
            output = Path(workdir) / "chapters" / "99-afterword.tex"
            text = output.read_text(encoding="utf-8")
            text = text.replace("《书名》", "《测试书》", 1)
            text = text.replace("如果你喜欢这样的数学写法", "CHANGED-PROTECTED-COPY", 1)
            output.write_text(text, encoding="utf-8")

        with patch("mathbook.engine.run_agent", side_effect=fake_agent):
            run_afterword_scoped(config, agent_command="fake-agent")
        result = (repo / "chapters" / "99-afterword.tex").read_text(encoding="utf-8")
        self.assertIn("《测试书》", result)
        self.assertIn("如果你喜欢这样的数学写法", result)
        self.assertNotIn("CHANGED-PROTECTED-COPY", result)
        self.assertFalse(captured["workdir"].exists())

    def test_qr_review_is_deterministic_and_never_runs_an_agent(self) -> None:
        repo, config = self.init_project(".tex")
        template = Path(__import__("mathbook.engine", fromlist=["__file__"]).__file__).parent / "resources" / "defaults" / "afterword-template.tex"
        target = repo / "chapters" / "99-afterword.tex"
        target.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        with patch("mathbook.engine.run_agent") as agent, patch("mathbook.engine._compile_book") as compile_book:
            run_next(config, force_stage="qr_review", instruction="QR path: `images/custom-qr.png`")
        agent.assert_not_called()
        self.assertIn("{images/custom-qr.png}", target.read_text(encoding="utf-8"))
        self.assertIn("\\include{chapters/99-afterword}", (repo / "book.tex").read_text(encoding="utf-8"))
        compile_book.assert_called_once_with(config, "qr_review")

    def test_afterword_checks_reject_template_placeholders(self) -> None:
        repo, config = self.init_project(".tex")
        afterword = repo / "chapters" / "99-afterword.tex"
        afterword.write_text("\\chapter{后记}\n" + ("《书名》 " * 80), encoding="utf-8")
        book = repo / "book.tex"
        book.write_text(book.read_text(encoding="utf-8").replace("\\end{document}", "\\backmatter\n\\include{chapters/99-afterword}\n\\end{document}"), encoding="utf-8")
        self.assertEqual(afterword_check(config).status, "block")

    def test_qr_check_reviews_only_protected_followup_block_when_present(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "images").mkdir(parents=True, exist_ok=True)
        (repo / "images" / "other.png").write_bytes(b"image")
        (repo / "chapters" / "99-afterword.tex").write_text(
            "\\chapter{后记}\n"
            "\\includegraphics{images/other.png}\n"
            "% MATHBOOK-FOLLOW-UP-START\n"
            "\\includegraphics{images/missing-qr.png}\n"
            "% MATHBOOK-FOLLOW-UP-END\n",
            encoding="utf-8",
        )
        self.assertEqual(qr_check(config).status, "block")

    def test_chapter_prompt_does_not_embed_unrelated_blueprint_files(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "blueprint" / "unrelated.md").write_text("SENTINEL-UNRELATED-CONTEXT\n", encoding="utf-8")
        (repo / "blueprint" / "stage1-blueprint.md").write_text("### 1. Geometry\nUse triangles.\n", encoding="utf-8")
        status = ProjectStatus("chapter_01_draft", "draft Chapter 01", (), current_chapter="01")
        prompt = _task_prompt(config, status)
        self.assertIn("Scoped chapter context", prompt)
        self.assertIn("Use triangles", prompt)
        self.assertNotIn("SENTINEL-UNRELATED-CONTEXT", prompt)

    def test_chapter_prompt_includes_style_and_project_start_choices(self) -> None:
        repo, config = self.init_project(".tex")
        style = repo / "blueprint" / "style-reference.md"
        style.write_text("# Style Constitution\n\n- Use concrete imagery.\n", encoding="utf-8")
        experience = repo / "blueprint" / "reader-experience-plan.md"
        experience.write_text(
            "# Reader Experience Plan\n\n| Chapter | Device | Purpose |\n|---|---|---|\n| 01 | Opening quotation | Frame the question |\n",
            encoding="utf-8",
        )
        status = ProjectStatus("chapter_01_draft", "draft Chapter 01", (), current_chapter="01")
        prompt = _task_prompt(config, status)
        self.assertIn("## blueprint/style-reference.md", prompt)
        self.assertIn("Use concrete imagery", prompt)
        self.assertIn("Opening quotation", prompt)
        self.assertIn("project-start feature choices", prompt)
        self.assertIn("Use these choices consistently. Do not add a disabled feature.", prompt)
        self.assertIn("Enabled expressive devices should receive a meaningful place", prompt)
        self.assertIn("quotation exact and verifiable", prompt)
        self.assertIn("Search permitted web image-search tools", prompt)
        self.assertIn("clear reuse rights", prompt)

    def test_project_start_choices_disable_features_in_prompts(self) -> None:
        repo, config = self.init_project(".tex")
        skills = dict(config.skills)
        skills["artwork_search"] = replace(skills["artwork_search"], enabled=False)
        skills["math_figures"] = replace(skills["math_figures"], enabled=False)
        configured = replace(
            config,
            editorial_features={"stories": False, "quotations": False, "web_artwork_search": False},
            modules={**config.modules, "figures": False},
            skills=skills,
        )
        status = ProjectStatus("outline_review", "prepare outline", ())
        prompt = _task_prompt(configured, status)
        self.assertIn("Stories and sourced historical anecdotes disabled", prompt)
        self.assertIn("Exact, attributed quotations disabled", prompt)
        self.assertIn("Web artwork search disabled", prompt)
        self.assertIn("Mathematical figures and OpenTikZ disabled", prompt)
        self.assertIn("Mathematical figure production is disabled", prompt)
        self.assertIn("at least one appropriate chapter", prompt)

        role_prompt = _role_prompt(configured, status, "figure-planner")
        self.assertIn("Web artwork search is disabled", role_prompt)
        self.assertNotIn("mathbook.artwork_search --query", role_prompt)

    def test_studio_uses_configured_quality_role_chains(self) -> None:
        _, config = self.init_project(".tex")
        self.assertEqual(_role_for_stage("outline_review", config), config.outline_roles)
        self.assertEqual(_role_for_stage("chapter_01_draft", config), config.chapter_roles)
        status = ProjectStatus("outline_review", "prepare outline", ())
        prompt = _role_prompt(config, status, "figure-planner")
        self.assertIn("mathbook.artwork_search", prompt)
        self.assertIn("--min-width 1400", prompt)
        self.assertIn("rights evidence", prompt)

    def test_biography_settings_leave_people_and_format_to_model(self) -> None:
        with patch("builtins.input", side_effect=AssertionError("unexpected manual choice")):
            settings = _read_biography_settings()
        self.assertEqual(settings.target_count, 0)
        self.assertEqual(settings.environment, "")
        self.assertEqual(settings.title_template, "")

    def test_cli_defaults_to_one_role_and_full_is_explicit(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        status = inspect(config)
        self.assertEqual(status.stage, "source_review")
        args = Args()
        args.role = []
        args.full = False
        args.expand = False
        self.assertEqual(_selected_roles(config, status, args), ("source-reviewer",))
        args.full = True
        self.assertIsNone(_selected_roles(config, status, args))

    def test_codex_commands_skip_git_trust_checks_for_generated_books(self) -> None:
        repo, config = self.init_project(".tex")
        from mathbook.runner import resolve_agent_command
        configured = replace(config, agent=AgentConfig(command="codex.cmd exec --sandbox workspace-write -"))
        self.assertIn("--skip-git-repo-check", resolve_agent_command(configured))

    def test_run_repairs_legacy_book_template_before_workflow(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "book.tex").write_text(
            "\\documentclass{book}\n\\begin{document}\n\\end{document}\n",
            encoding="utf-8",
        )
        self.assertEqual(inspect(config).stage, "template_setup")
        status = run_next(config)
        self.assertEqual(status.stage, "kb_build")
        self.assertEqual(book_template_check(repo, config.template).status, "pass")

    def test_pdf_project_stops_at_ingestion(self) -> None:
        base = self.temp_root()
        source = base / "source.pdf"
        source.write_bytes(b"%PDF-test")
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "PDF Book"
        args.chapter_count = None
        args.adopt = False
        command_init(args)
        self.assertEqual(inspect(load_config(repo)).stage, "ocr_extract")

    def test_pdf_routes_from_raw_ocr_through_repair_to_kb(self) -> None:
        base = self.temp_root()
        source = base / "source.pdf"
        source.write_bytes(b"%PDF-test")
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "PDF Book"
        args.chapter_count = None
        args.adopt = False
        command_init(args)
        raw = repo / "sources" / "ocr-raw" / "source.md"
        raw.write_text("<!-- page 1 -->\n# OCR Source\n\nSome text.\n", encoding="utf-8")
        config = load_config(repo)
        self.assertEqual(inspect(config).stage, "ocr_repair")
        repair = base / "fake_repair.py"
        repair.write_text(
            "from pathlib import Path\n"
            "import os, sys\n"
            "sys.stdin.read()\n"
            "Path(os.environ['OCR_REPAIR_OUTPUT_MD']).write_text('<!-- page 1 -->\\n# OCR Source\\nSome text.\\n', encoding='utf-8')\n"
            "Path(os.environ['OCR_REPAIR_NOTES_MD']).write_text('# Notes\\nReviewed.\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        configured = ProjectConfig(
            root=config.root, title=config.title, source_path=config.source_path,
            source_kind=config.source_kind, source_paths=config.source_paths,
            modules=config.modules, skills=config.skills,
            agent=AgentConfig(command=f'"{sys.executable}" "{repair}"', timeout_seconds=30),
        )
        run_next(configured)
        self.assertEqual(inspect(config).stage, "kb_build")
        run_next(config)
        self.assertEqual(inspect(config).stage, "source_review")

    def test_style_reference_routes_before_outline(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        reference = repo / "sources" / "style-reference" / "samples.md"
        reference.write_text("# Opening\nA.\n# Explanation\nB.\n# Ending\nC.\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "style_calibration")
        run_next(config)
        self.assertTrue((repo / ".mathbook" / "tasks" / "skill-style_calibration.md").exists())

    def test_figure_request_routes_to_opentikz_adapter(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        request = repo / ".mathbook" / "figure-requests" / "fig-01.md"
        request.write_text("Draw a generic mathematical relation.", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "figure_authoring")
        run_next(config)
        task = repo / ".mathbook" / "tasks" / "skill-figure_authoring.md"
        self.assertIn("opentikz", task.read_text(encoding="utf-8").lower())

        figure = repo / "figures" / "fig-01.tex"
        figure.write_text("\\begin{tikzpicture}\\end{tikzpicture}\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "chapter_01_draft")
        figure.write_text(figure.read_text(encoding="utf-8") + "% changed\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "chapter_01_draft")

    def test_figure_task_prompt_explains_missing_opentikz_runtime(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        (repo / ".mathbook" / "figure-requests" / "fig-01.md").write_text(
            "Draw a generic mathematical relation.", encoding="utf-8"
        )

        with patch("mathbook.skills.registry.shutil.which", return_value=None):
            run_next(config)

        task = repo / ".mathbook" / "tasks" / "skill-figure_authoring.md"
        prompt = task.read_text(encoding="utf-8")
        self.assertIn("OpenTikZ runtime is missing", prompt)
        self.assertIn("Do not claim to have executed, rendered, or validated", prompt)

    def test_figure_authoring_prompt_is_single_request_and_compact(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        (repo / "blueprint" / "stage1-blueprint.md").write_text("# SENTINEL-LARGE-BLUEPRINT\n", encoding="utf-8")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        request = repo / ".mathbook" / "figure-requests" / "fig-01.md"
        request.write_text("Draw exactly one relation.", encoding="utf-8")
        status = inspect(config)
        prompt = _task_prompt(config, status)
        self.assertEqual(status.stage, "figure_authoring")
        self.assertIn("Authoring contract:", prompt)
        self.assertIn("Draw exactly one relation.", prompt)
        self.assertIn("render a preview, inspect it visually", prompt)
        self.assertIn("Do not stop at a successful compile", prompt)
        self.assertNotIn("Do not render or inspect a PNG", prompt)
        self.assertNotIn("SENTINEL-LARGE-BLUEPRINT", prompt)
        self.assertLess(len(prompt), 20000)

    def test_source_figure_reuse_skips_opentikz_and_tracks_declared_output(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        request = repo / ".mathbook" / "figure-requests" / "fig-source.md"
        request.write_text(
            "# Source figure\n\n"
            "- Mode: source-reuse\n"
            "- Source asset: `sources/repaired/source/imgs/figure.jpg`\n"
            "- Output: `images/source-figures/fig-source.jpg`\n",
            encoding="utf-8",
        )
        status = inspect(config)
        prompt = _task_prompt(config, status)
        self.assertEqual(status.stage, "figure_authoring")
        self.assertIn("Source-asset contract:", prompt)
        self.assertIn("images/source-figures/fig-source.jpg", prompt)
        self.assertNotIn("Read and follow:", prompt)

        output = repo / "images" / "source-figures" / "fig-source.jpg"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"jpg")
        self.assertEqual(inspect(config).stage, "chapter_01_draft")

    def test_chapter_raster_figure_requires_asset_but_not_individual_review(self) -> None:
        repo = Path(tempfile.mkdtemp(prefix="mathbook-raster-figure-test-"))
        chapter = repo / "chapters" / "01.tex"
        image = repo / "images" / "source-figures" / "diagram.jpg"
        chapter.parent.mkdir(parents=True)
        image.parent.mkdir(parents=True)
        chapter.write_text(r"\chapter{One}\includegraphics[width=.5\textwidth]{source-figures/diagram.jpg}", encoding="utf-8")
        image.write_bytes(b"jpg-v1")

        check = figure_check(repo, "01")
        self.assertEqual(check.status, "pass")
        self.assertIn("assets=1/1", check.message)
        self.assertIn("individually_reviewed=0", check.message)
        before = chapter_fingerprint(repo, "01")

        image.write_bytes(b"jpg-v2")
        self.assertNotEqual(before, chapter_fingerprint(repo, "01"))
        self.assertEqual(figure_check(repo, "01").status, "pass")

        image.unlink()
        missing = figure_check(repo, "01")
        self.assertEqual(missing.status, "block")
        self.assertIn("missing=1", missing.message)

    def test_missing_required_skill_is_explicit_blocker(self) -> None:
        repo, config = self.init_project(".tex")
        broken = ProjectConfig(
            root=config.root,
            title=config.title,
            source_path=config.source_path,
            source_kind=config.source_kind,
            modules=config.modules,
            skills={"kb": SkillConfig(skill="does-not-exist", required=True)},
        )
        status = inspect(broken)
        self.assertEqual(status.stage, "kb_build")
        self.assertTrue(any(check.name == "required_skill_kb" and check.status == "block" for check in status.checks))

    def test_disabled_optional_image_skill_is_not_a_blocker(self) -> None:
        _, config = self.init_project(".tex")
        status = inspect(config)
        image_check = next(check for check in status.checks if check.name == "skill_decorative_images")
        self.assertEqual(image_check.status, "info")
        self.assertFalse(any(check.name == "required_skill_decorative_images" for check in status.checks))

    def test_default_image_capability_is_available_to_model_planning(self) -> None:
        _, config = self.init_project(".tex")
        self.assertTrue(config.skills["decorative_images"].enabled)

    def test_host_image_generator_does_not_require_bundled_image_runtime(self) -> None:
        _, config = self.init_project(".tex")
        with patch.dict(os.environ, {"MATHBOOK_HOST_IMAGEGEN": "1"}), patch(
            "mathbook.skills.registry.shutil.which", return_value=None
        ):
            availability = SkillRegistry(config).availability(config, "decorative_images")
        self.assertTrue(availability.available, availability.message)
        self.assertIn("host-native", availability.message)

    def test_bundled_registry_is_self_contained(self) -> None:
        repo, config = self.init_project(".tex")
        registry = SkillRegistry(config)
        with patch.dict(os.environ, {"PADDLEOCR_TOKEN": "test-token", "MATHBOOK_HOST_IMAGEGEN": "1"}):
            entries = {entry.capability: entry for entry in registry.all(config)}
        for capability in ("ocr_extract", "ocr_repair", "kb", "style", "math_figures"):
            entry = entries[capability]
            self.assertIsNotNone(entry.resource)
            self.assertIn("mathbook-agent", str(entry.resource))
            self.assertIn("resources", str(entry.resource))
            if not entry.available:
                self.assertEqual(capability, "math_figures")
                self.assertIn("OpenTikZ runtime is missing", entry.message)
        self.assertEqual(entries["ocr_extract"].executor, "tool")
        self.assertEqual(entries["ocr_repair"].executor, "tool-agent")
        self.assertEqual(entries["kb"].executor, "internal")
        self.assertEqual(entries["kb"].version, "1.1.0")
        self.assertIn("Excel 不受支持", entries["kb"].resource.read_text(encoding="utf-8"))
        self.assertEqual(entries["biographies"].version, "0.2.0")
        biography_skill = entries["biographies"].resource.read_text(encoding="utf-8")
        self.assertIn("It does not enable, plan, or generate chapter stories", biography_skill)
        self.assertIn("Prefer primary sources or reliable scholarly and institutional references", biography_skill)
        self.assertEqual(entries["style"].version, "1.1.0")
        self.assertEqual(entries["math_figures"].version, "0.2.0")
        opentikz_root = entries["math_figures"].resource.parent.parent.parent
        self.assertTrue((opentikz_root / "docs" / "DESIGN_GUIDE.md").exists())
        self.assertTrue((opentikz_root / "reference" / "layout" / "layout.md").exists())
        self.assertTrue((opentikz_root / "tools" / "render_preview.py").exists())
        self.assertFalse((opentikz_root / "catalog.json").exists())
        self.assertFalse((opentikz_root / "icons").exists())
        self.assertFalse((opentikz_root / "templates").exists())

    def test_skills_command_reports_manifests_and_executors(self) -> None:
        repo, _ = self.init_project(".tex")
        args = Args()
        args.repo = repo
        args.json = True
        output = io.StringIO()
        with patch.dict(os.environ, {"PADDLEOCR_TOKEN": "test-token", "MATHBOOK_HOST_IMAGEGEN": "1"}):
            with contextlib.redirect_stdout(output):
                self.assertEqual(command_skills(args), 0)
        payload = json.loads(output.getvalue())
        by_name = {entry["capability"]: entry for entry in payload}
        self.assertEqual(by_name["kb"]["executor"], "internal")
        self.assertTrue(by_name["kb"]["manifest"].endswith("manifest.json"))
        self.assertEqual(by_name["ocr_repair"]["executor"], "tool-agent")

    def test_skills_command_tolerates_unavailable_optional_image_backend(self) -> None:
        repo, _ = self.init_project(".tex")
        args = Args()
        args.repo = repo
        args.json = True
        output = io.StringIO()
        environment = {"PADDLEOCR_TOKEN": "test-token"}
        with patch.dict(os.environ, environment, clear=False):
            os.environ.pop("MATHBOOK_HOST_IMAGEGEN", None)
            with contextlib.redirect_stdout(output):
                self.assertEqual(command_skills(args), 0)
        payload = json.loads(output.getvalue())
        images = next(entry for entry in payload if entry["capability"] == "decorative_images")
        self.assertTrue(images["enabled"])
        self.assertFalse(images["available"])

    def test_style_contract_requires_evidence_and_two_independent_reviews(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        reference = repo / "sources" / "style-reference" / "samples.md"
        reference.write_text("# Opening\nA.\n# Explanation\nB.\n# Ending\nC.\n", encoding="utf-8")
        contract = repo / "blueprint" / "style-reference.md"
        contract.parent.mkdir(parents=True, exist_ok=True)
        contract.write_text("# Style\n\n- One rule.\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "style_calibration")
        incomplete = style_contract_check(config)
        self.assertEqual(incomplete.status, "block")
        self.assertIn("independent sample-fidelity review", incomplete.message)
        contract.write_text(
            "# Style Constitution\n\n"
            "Status: calibrated-candidate\nEvidence level: moderate\nScope: expository passages.\n\n"
            "## Sources and coverage\n- One style manuscript; opening, explanation, ending.\n\n"
            "## Evidence-backed rules\n"
            "- **Sentence rhythm — preference — exposition — moderate**\n  Rule: Vary sentence length.\n  Evidence: source section, excerpt: short then long.\n  Check: compare adjacent sentences.\n"
            "\n"
            "## Short exemplars\n- source section — 'Consider this case.' Demonstrates direct address.\n\n"
            "## Probe and calibration\n"
            "- Probe task and new subject matter: a new example.\n"
            "- Rule-compliance critic: pass, partial, fail by rule.\n"
            "- Independent sample-fidelity critic: compared directly with source; moderate confidence.\n"
            "- Revisions made: clarified scope.\n",
            encoding="utf-8",
        )
        self.assertEqual(style_contract_check(config).status, "pass")
        self.assertEqual(inspect(config).stage, "outline_review")

    def test_style_adapter_does_not_require_unavailable_registers(self) -> None:
        _, config = self.init_project(".tex")
        action = SkillRegistry(config).action(config, "style", "style_calibration")
        self.assertIn("Do not require multiple registers when they are not present", action.instructions)
        self.assertIn("independent direct comparison against the samples", action.instructions)

    def test_sparse_style_samples_can_continue_with_a_provisional_guide(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        reference = repo / "sources" / "style-reference" / "samples.md"
        reference.write_text("# One short explanatory sample\nA short sentence. Then a longer explanation.\n", encoding="utf-8")
        contract = repo / "blueprint" / "style-reference.md"
        contract.parent.mkdir(parents=True, exist_ok=True)
        contract.write_text(
            "# Style Constitution\n\n"
            "Status: provisional\nEvidence level: limited\nScope: this short explanatory passage only.\n\n"
            "## Sources and coverage\n- One short sample; no other registers are available.\n\n"
            "## Evidence-backed rules\n"
            "- **Sentence rhythm — preference — limited**\n  Rule: Allow a short sentence to introduce a longer explanation.\n  Evidence: sample, excerpt: 'A short sentence.'\n  Check: compare neighboring sentence lengths.\n\n"
            "## Short exemplars\nNo high-confidence exemplar is available.\n\n"
            "## Probe and calibration\n"
            "- Probe task and new subject matter: explain a new idea.\n"
            "- Rule-compliance critic: partial; the rule applies narrowly.\n"
            "- Independent sample-fidelity critic: direct comparison is limited by one short sample.\n"
            "- Revisions made: kept the guide provisional.\n",
            encoding="utf-8",
        )
        check = style_contract_check(config)
        self.assertEqual(check.status, "warn")
        self.assertEqual(inspect(config).stage, "outline_review")

    def test_decorative_image_requires_prompt_and_hash_review(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        image_spec = SkillConfig(adapter="bundled", skill="gpt-image-2", enabled=True)
        configured = replace(config, skills={**config.skills, "decorative_images": image_spec})
        request = repo / ".mathbook" / "image-requests" / "chapter-opener.md"
        request.write_text("Create a decorative chapter opener.", encoding="utf-8")
        with patch.dict(os.environ, {"MATHBOOK_HOST_IMAGEGEN": "1"}):
            self.assertTrue(SkillRegistry(configured).availability(configured, "decorative_images").available)
            self.assertEqual(inspect(configured).stage, "decorative_image")
            image = repo / "images" / "chapter-opener.png"
            image.write_bytes(b"png")
            self.assertEqual(inspect(configured).stage, "decorative_image")
            prompt_path = repo / "logs" / "image-prompts" / "chapter-opener.md"
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text("Prompt", encoding="utf-8")
            review_path = repo / "logs" / "image-reviews.json"
            review_path.write_text(json.dumps({"reviews": {"images/chapter-opener.png": {
                "status": "passed",
                "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                "prompt": "logs/image-prompts/chapter-opener.md",
            }}}), encoding="utf-8")
            self.assertEqual(inspect(configured).stage, "chapter_01_draft")

    def test_gate_command_binds_chapter_approval_to_current_artifact(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        gate = repo / "logs" / "human-gates" / "first-chapter-01.md"
        write_gate(gate, config.title, "chapter")
        args = Args()
        args.repo = repo
        args.target = "01"
        args.decision = "approved"
        args.notes = "Human reviewed the chapter."
        args.json = True
        self.assertEqual(command_gate(args), 0)
        text = gate.read_text(encoding="utf-8")
        self.assertIn(chapter_fingerprint(repo, "01"), text)
        self.assertIn("Human reviewed", text)
        self.assertEqual(inspect(config).stage, "serial_ready")

    def test_gate_command_creates_missing_chapter_gate_before_decision(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        gate = repo / "logs" / "human-gates" / "first-chapter-01.md"
        self.assertFalse(gate.exists())

        args = Args()
        args.repo = repo
        args.target = "01"
        args.decision = "approved"
        args.notes = "Created and approved by the human command."
        args.json = True
        self.assertEqual(command_gate(args), 0)
        text = gate.read_text(encoding="utf-8")
        self.assertIn("Status: approved", text)
        self.assertIn(chapter_fingerprint(repo, "01"), text)
        self.assertIn("Created and approved", text)

    def test_configured_agent_runner_records_run_and_creates_chapter_gate(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        helper = repo.parent / "fake_agent.py"
        helper.write_text(
            "from pathlib import Path\n"
            "import os, sys\n"
            "sys.stdin.read()\n"
            "root=Path(os.environ['MATHBOOK_REPO'])\n"
            "(root/'chapters'/'01-draft.tex').write_text('\\\\chapter{Generic}\\n'+'Prose. '*100, encoding='utf-8')\n"
            "(root/'claims'/'01.json').write_text('{\\\"chapter\\\":\\\"01\\\",\\\"claims\\\":[]}\\n', encoding='utf-8')\n"
            "print('done')\n",
            encoding="utf-8",
        )
        configured = ProjectConfig(
            root=config.root, title=config.title, source_path=config.source_path,
            source_kind=config.source_kind, modules=config.modules, skills=config.skills,
            agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30),
        )
        with patch("mathbook.engine._compile_book"):
            status = run_next(configured)
        self.assertEqual(status.stage, "chapter_01_review")
        runs = list((repo / ".mathbook" / "runs").glob("*-chapter_01_draft-*"))
        self.assertEqual(len(runs), 5)
        self.assertTrue(all('"status": "completed"' in (run / "status.json").read_text(encoding="utf-8") for run in runs))
        self.assertTrue((repo / "logs" / "human-gates" / "first-chapter-01.md").exists())

    def test_chapters_command_drafts_serial_range_without_human_gates(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        for chapter, gate_name in (("01", "first-chapter-01.md"), ("02", "chapter-02.md")):
            self.write_chapter(repo, chapter)
            self.approve(
                repo / "logs" / "human-gates" / gate_name,
                config.title,
                "chapter",
                chapter_fingerprint(repo, chapter),
            )

        helper = repo.parent / "batch_writer.py"
        helper.write_text(
            "from pathlib import Path\n"
            "import os, re, sys\n"
            "prompt=sys.stdin.read()\n"
            "root=Path(os.environ['MATHBOOK_REPO'])\n"
            "chapter=re.search(r'Stage: chapter_(\\d+)_draft', prompt).group(1)\n"
            "(root/'chapters'/f'{chapter}-draft.tex').write_text('\\\\chapter{Batch '+chapter+'}\\n'+'Prose. '*100, encoding='utf-8')\n"
            "(root/'claims'/f'{chapter}.json').write_text('{\\\"chapter\\\":\\\"'+chapter+'\\\",\\\"claims\\\":[]}\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        args = Args()
        args.repo = repo
        args.from_chapter = "03"
        args.to_chapter = "04"
        args.agent_command = f'"{sys.executable}" "{helper}"'
        args.instruction = "Draft once."
        args.quick = False
        args.full = False
        args.expand = False
        args.role = []
        args.json = True
        with patch("mathbook.engine._compile_book"):
            self.assertEqual(command_chapters(args), 0)
        self.assertFalse(is_placeholder(find_chapter(repo, "03")))
        self.assertFalse(is_placeholder(find_chapter(repo, "04")))
        self.assertFalse((repo / "logs" / "human-gates" / "chapter-03.md").exists())
        self.assertFalse((repo / "logs" / "human-gates" / "chapter-04.md").exists())
        self.assertEqual(inspect(config).stage, "serial_ready")

    def test_page_budget_blocks_short_compiled_book(self) -> None:
        repo, config = self.init_project(".tex")
        config = replace(config, page_budget=PageBudgetConfig(160, 160, 180, 190))
        (repo / "book.aux").write_text(r"\gdef \@abspage@last{48}" + "\n", encoding="utf-8")
        check = page_budget_check(config)
        self.assertEqual(check.status, "block")
        self.assertIn("compiled_pages=48", check.message)
        (repo / "book.aux").write_text(r"\gdef \@abspage@last{168}" + "\n", encoding="utf-8")
        check = page_budget_check(config)
        self.assertEqual(check.status, "pass")
        self.assertIn("compiled_pages=168", check.message)

    def test_outline_uses_complete_role_chain(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        helper = repo.parent / "outline_agent.py"
        helper.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
        configured = ProjectConfig(
            root=config.root, title=config.title, source_path=config.source_path,
            source_kind=config.source_kind, source_paths=config.source_paths,
            modules=config.modules, skills=config.skills,
            agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30),
        )
        run_next(configured)
        runs = list((repo / ".mathbook" / "runs").glob("*-outline_review-*"))
        self.assertEqual(len(runs), 4)

    def test_outline_prompt_makes_gate_status_immutable(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        helper = repo.parent / "outline_agent.py"
        helper.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
        configured = replace(config, agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30))
        status = run_next(configured)
        self.assertEqual(status.stage, "outline_review")
        self.assertIn("Status: pending", (repo / "logs" / "human-gates" / "outline.md").read_text(encoding="utf-8"))
        run = next((repo / ".mathbook" / "runs").glob("*-outline_review-outline-planner"))
        prompt = (run / "prompt.md").read_text(encoding="utf-8")
        self.assertIn("existing `Status:` line is immutable", prompt)
        self.assertIn("concurrent human decision", prompt)
        self.assertIn("every chapter heading must use exactly `### NN. Title`", prompt)

    def test_configured_ocr_command_produces_standard_outputs(self) -> None:
        base = self.temp_root()
        source = base / "source.pdf"
        source.write_bytes(b"%PDF-test")
        helper = base / "fake_ocr.py"
        helper.write_text(
            "from pathlib import Path\n"
            "import os\n"
            "raw=Path(os.environ['MATHBOOK_OCR_RAW_DIR']); images=Path(os.environ['MATHBOOK_OCR_IMAGES_DIR'])\n"
            "raw.mkdir(parents=True, exist_ok=True); images.mkdir(parents=True, exist_ok=True)\n"
            "(raw/'source.md').write_text('<!-- page 1 -->\\n# OCR\\nText long enough for quality.\\n![](imgs/diagram.jpg)\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "PDF E2E"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = f'"{sys.executable}" "{helper}"'
        command_init(args)
        config = load_config(repo)
        self.assertEqual(inspect(config).stage, "ocr_extract")
        self.assertEqual(run_next(config).stage, "ocr_repair")
        staged_image = repo / ".mathbook" / "ocr-staging" / "source" / "imgs" / "diagram.jpg"
        staged_image.parent.mkdir(parents=True, exist_ok=True)
        staged_image.write_bytes(b"image")
        repair = base / "fake_repair.py"
        repair.write_text(
            "from pathlib import Path\n"
            "import os, sys\n"
            "sys.stdin.read()\n"
            "out=Path(os.environ['OCR_REPAIR_OUTPUT_MD'])\n"
            "out.write_text('<!-- page 1 -->\\n# OCR\\nText.\\n![](imgs/diagram.jpg)\\n', encoding='utf-8')\n"
            "(out.parent/'agent-images-dir.txt').write_text(os.environ['OCR_REPAIR_IMAGES_DIR'], encoding='utf-8')\n"
            "Path(os.environ['OCR_REPAIR_NOTES_MD']).write_text('# Notes\\nReviewed.\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        configured = ProjectConfig(
            root=config.root, title=config.title, source_path=config.source_path,
            source_kind=config.source_kind, source_paths=config.source_paths,
            modules=config.modules, skills=config.skills,
            agent=AgentConfig(command=f'"{sys.executable}" "{repair}"', timeout_seconds=30),
        )
        self.assertEqual(run_next(configured).stage, "kb_build")
        self.assertTrue((repo / "sources" / "ocr-images" / "imgs" / "diagram.jpg").exists())
        self.assertTrue((repo / "sources" / "repaired" / "imgs" / "diagram.jpg").exists())
        self.assertTrue((repo / "sources" / "repaired" / "agent-images-dir.txt").read_text(encoding="utf-8").endswith("imgs"))
        self.assertEqual(run_next(configured).stage, "source_review")

    def test_until_blocked_extracts_every_registered_pdf(self) -> None:
        base = self.temp_root()
        first = base / "first.pdf"
        second = base / "second.pdf"
        first.write_bytes(b"%PDF-first")
        second.write_bytes(b"%PDF-second")
        helper = base / "fake_ocr.py"
        helper.write_text(
            "from pathlib import Path\n"
            "import os\n"
            "raw=Path(os.environ['MATHBOOK_OCR_RAW_DIR']); name=os.environ['MATHBOOK_OCR_NAME']\n"
            "raw.mkdir(parents=True, exist_ok=True)\n"
            "(raw/f'{name}.md').write_text(f'<!-- page 1 -->\\n# {name}\\nText.\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        repo = base / "book"
        args = Args()
        args.source = first
        args.additional_source = [second]
        args.repo = repo
        args.title = "Two PDF Intake"
        args.chapter_count = 3
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = f'"{sys.executable}" "{helper}"'
        command_init(args)
        run_args = Args()
        run_args.repo = repo
        run_args.agent_command = ""
        run_args.chapter = ""
        run_args.instruction = ""
        run_args.until_blocked = True
        run_args.max_steps = 20
        run_args.json = True
        self.assertEqual(command_run(run_args), 1)
        self.assertTrue((repo / "sources" / "ocr-raw" / "first" / "first.md").exists())
        self.assertTrue((repo / "sources" / "ocr-raw" / "second" / "second.md").exists())
        self.assertEqual(inspect(load_config(repo)).stage, "ocr_repair")

    def test_multiple_pdfs_each_require_raw_repair_and_kb(self) -> None:
        base = self.temp_root()
        first = base / "first.pdf"
        second = base / "second.pdf"
        first.write_bytes(b"%PDF-first")
        second.write_bytes(b"%PDF-second")
        repo = base / "book"
        args = Args()
        args.source = first
        args.additional_source = [second]
        args.repo = repo
        args.title = "Two Source Book"
        args.chapter_count = 3
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = ""
        command_init(args)
        config = load_config(repo)
        self.assertEqual(len(config.source_paths), 2)
        for name in ("first", "second"):
            raw = repo / "sources" / "ocr-raw" / name / f"{name}.md"
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_text(f"<!-- page 1 -->\n# {name}\nText.\n", encoding="utf-8")
        self.assertEqual(inspect(config).stage, "ocr_repair")
        first_repaired = self.write_repaired_source(repo, "first", "first")
        self.assertEqual(inspect(config).stage, "ocr_repair")
        second_repaired = self.write_repaired_source(repo, "second", "second")
        self.assertEqual(inspect(config).stage, "kb_build")
        run_next(config)
        self.assertTrue((repo / "sources" / "kb" / "first.units.jsonl").exists())
        self.assertTrue((repo / "sources" / "kb" / "second.units.jsonl").exists())
        self.assertEqual(inspect(config).stage, "source_review")

    def test_registered_source_ids_and_legacy_raw_ocr_are_supported(self) -> None:
        base = self.temp_root()
        first = base / "中文原书甲.pdf"
        second = base / "中文原书乙.pdf"
        first.write_bytes(b"%PDF-first")
        second.write_bytes(b"%PDF-second")
        repo = base / "book"
        for source_id in ("axler", "lax"):
            raw = repo / "sources" / "raw-ocr" / source_id / f"{source_id}.md"
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_text(f"<!-- page 1 -->\n# {source_id}\nText.\n", encoding="utf-8")
            self.write_repaired_source(repo, source_id, source_id)
        config = ProjectConfig(
            root=repo,
            title="Registered Sources",
            source_path=str(first),
            source_kind="pdf",
            source_paths=(str(first), str(second)),
            source_ids=("axler", "lax"),
            modules={"book_template": False},
        )
        self.assertEqual(inspect(config).stage, "kb_build")
        run_next(config)
        self.assertTrue((repo / "sources" / "kb" / "axler.units.jsonl").exists())
        self.assertTrue((repo / "sources" / "kb" / "lax.units.jsonl").exists())
        first_unit = json.loads((repo / "sources" / "kb" / "axler.units.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first_unit["source_id"], "axler")
        self.assertEqual(inspect(config).stage, "source_review")

    def test_pdf_repaired_markdown_without_report_is_blocked(self) -> None:
        base = self.temp_root()
        source = base / "source.pdf"
        source.write_bytes(b"%PDF-test")
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "Strict Repair Book"
        args.chapter_count = None
        args.adopt = False
        command_init(args)
        raw = repo / "sources" / "ocr-raw" / "source.md"
        raw.write_text("<!-- page 1 -->\n# Raw\nText.\n", encoding="utf-8")
        repaired = repo / "sources" / "repaired" / "source.repaired.md"
        repaired.parent.mkdir(parents=True, exist_ok=True)
        repaired.write_text("<!-- page 1 -->\n# Repaired\nText.\n", encoding="utf-8")
        status = inspect(load_config(repo))
        self.assertEqual(status.stage, "source_integrity")
        self.assertTrue(any(check.name == "source_integrity" and check.status == "block" for check in status.checks))

    def test_pdf_repair_with_fixme_returns_to_bounded_ocr_repair(self) -> None:
        base = self.temp_root()
        source = base / "source.pdf"
        source.write_bytes(b"%PDF-test")
        repo = base / "book"
        args = Args()
        args.source = source
        args.repo = repo
        args.title = "Retry Repair Book"
        args.chapter_count = None
        args.adopt = False
        command_init(args)
        raw = repo / "sources" / "ocr-raw" / "source.md"
        raw.write_text("<!-- page 1 -->\n# Raw\nText.\n", encoding="utf-8")
        repaired = self.write_repaired_source(repo, "source")
        repaired.write_text(
            "<!-- page 1 -->\n# Repaired\n<!-- FIXME-OCR: verify formula -->\n",
            encoding="utf-8",
        )
        self.assertEqual(inspect(load_config(repo)).stage, "ocr_repair")

    def test_finalize_blocks_unresolved_claim_source(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.write_chapter(repo, "01")
        (repo / "claims" / "01.json").write_text(
            '{"chapter":"01","claims":[{"claim":"x","source_unit":"missing"}]}\n',
            encoding="utf-8",
        )
        args = Args()
        args.repo = repo
        args.build_command = ""
        self.assertEqual(command_finalize(args), 1)

    def test_finalize_requires_completed_workflow(self) -> None:
        repo, _ = self.init_project(".tex")
        args = Args()
        args.repo = repo
        args.build_command = ""
        self.assertEqual(command_finalize(args), 1)

    def test_configured_chapter_count_runs_serial_chapters_to_complete(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        self.approve(repo / "logs" / "human-gates" / "first-chapter-01.md", config.title, "chapter", chapter_fingerprint(repo, "01"))
        self.write_chapter(repo, "02")
        self.approve(repo / "logs" / "human-gates" / "chapter-02.md", config.title, "chapter", chapter_fingerprint(repo, "02"))
        helper = repo.parent / "serial_agent.py"
        helper.write_text(
            "from pathlib import Path\n"
            "import os, re, sys\n"
            "prompt=sys.stdin.read(); root=Path(os.environ['MATHBOOK_REPO'])\n"
            "chapter=re.search(r'Stage: chapter_(\\d+)_draft', prompt).group(1)\n"
            "(root/'chapters'/f'{chapter}-draft.tex').write_text('\\\\chapter{Generic}\\n'+'Prose. '*100, encoding='utf-8')\n"
            "(root/'claims'/f'{chapter}.json').write_text('{\\\"chapter\\\":\\\"'+chapter+'\\\",\\\"claims\\\":[]}\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        configured = ProjectConfig(
            root=config.root, title=config.title, source_path=config.source_path,
            source_kind=config.source_kind, chapter_count=4, modules=config.modules,
            skills=config.skills, agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30),
        )
        self.assertEqual(inspect(configured).current_chapter, "03")
        with patch("mathbook.engine._compile_book"):
            self.assertEqual(run_next(configured).current_chapter, "04")
            self.assertEqual(run_next(configured).stage, "complete")

    def test_blueprint_chapter_count_drives_serial_completion_and_biography_stage(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        (repo / "blueprint" / "stage1-blueprint.md").write_text(
            "\n".join(f"### {number}. Chapter {number}" for number in range(1, 4)) + "\n",
            encoding="utf-8",
        )
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        self.approve(repo / "logs" / "human-gates" / "first-chapter-01.md", config.title, "chapter", chapter_fingerprint(repo, "01"))
        configured = replace(config, modules={**config.modules, "biography": True})

        self.assertEqual(inspect(configured).stage, "serial_ready")
        self.assertEqual(inspect(configured).current_chapter, "02")
        self.assertFalse(any(check.name == "biography" for check in inspect(configured).checks))

        self.write_chapter(repo, "02")
        self.write_chapter(repo, "03")
        status = inspect(configured)
        self.assertEqual(status.stage, "biography_plan")
        self.assertTrue(any(check.name == "biography" and check.status == "block" for check in status.checks))

    def test_until_blocked_creates_source_gate_without_duplicate_run(self) -> None:
        repo, _ = self.init_project(".tex")
        args = Args()
        args.repo = repo
        args.agent_command = ""
        args.chapter = ""
        args.instruction = ""
        args.until_blocked = True
        args.max_steps = 20
        args.json = True
        self.assertEqual(command_run(args), 1)
        self.assertTrue((repo / "logs" / "human-gates" / "source.md").exists())
        self.assertEqual(inspect(load_config(repo)).stage, "source_review")

    def test_source_review_runs_dedicated_role_and_leaves_human_gate(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        helper = repo.parent / "source_review_agent.py"
        helper.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
        configured = replace(config, agent=AgentConfig(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30))
        status = run_next(configured)
        self.assertEqual(status.stage, "source_review")
        gate = repo / "logs" / "human-gates" / "source.md"
        self.assertTrue(gate.exists())
        self.assertIn("Status: pending", gate.read_text(encoding="utf-8"))
        runs = list((repo / ".mathbook" / "runs").glob("*-source_review-source-reviewer"))
        self.assertEqual(len(runs), 1)
        self.assertIn("Role: source-reviewer", (runs[0] / "prompt.md").read_text(encoding="utf-8"))
        self.assertIn("logs/source-audit.json", (runs[0] / "prompt.md").read_text(encoding="utf-8"))
        self.assertTrue((repo / "logs" / "source-audit.json").exists())

    def test_optional_delivery_modules_gate_completion(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        self.approve(
            repo / "logs" / "human-gates" / "first-chapter-01.md",
            config.title,
            "chapter",
            chapter_fingerprint(repo, "01"),
        )
        configured = replace(
            config,
            chapter_count=1,
            calibration_chapters=("01",),
            modules={
                "source_integrity": True,
                "chapter_wiring": True,
                "claims": True,
                "figures": True,
                "consistency": True,
                "afterword": True,
                "qr": True,
                "cover": True,
                "biography": False,
            },
        )
        self.assertEqual(inspect(configured).stage, "afterword")
        qr = repo / "images" / "follow-up.png"
        qr.parent.mkdir(parents=True, exist_ok=True)
        qr.write_bytes(b"png")
        afterword = repo / "chapters" / "99-afterword.tex"
        afterword.write_text(
            "\\chapter{Afterword}\n" + ("Reflection. " * 30) + "\n\\includegraphics{follow-up.png}\n",
            encoding="utf-8",
        )
        book = repo / "book.tex"
        text = book.read_text(encoding="utf-8")
        text = text.replace("\\backmatter", "\\backmatter\n\\include{chapters/99-afterword}", 1)
        cover = repo / "figures" / "cover" / "cover.pdf"
        cover.parent.mkdir(parents=True, exist_ok=True)
        cover.write_bytes(b"pdf")
        text = text.replace("\\begin{document}", "\\cover{figures/cover/cover.pdf}\n\\begin{document}", 1)
        book.write_text(text, encoding="utf-8")
        self.assertEqual(inspect(configured).stage, "cover_review")
        preview = repo / "logs" / "cover-preview.png"
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_bytes(b"png")
        args = Args()
        args.repo = repo
        args.preview = preview
        args.status = "passed"
        args.notes = "Inspected."
        args.json = False
        self.assertEqual(command_cover_review(args), 0)
        self.assertEqual(inspect(configured).stage, "complete")

    def test_migrate_infers_existing_chapters_and_delivery_modules(self) -> None:
        repo, config = self.init_project(".tex")
        for chapter in ("01", "02", "03"):
            self.write_chapter(repo, chapter)
        afterword = repo / "chapters" / "99-afterword.tex"
        afterword.write_text("\\chapter{Afterword}\n" + ("Reflection. " * 30) + "\n\\includegraphics{follow-up.png}\n", encoding="utf-8")
        image = repo / "images" / "follow-up.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"png")
        cover = repo / "figures" / "cover.pdf"
        cover.write_bytes(b"pdf")
        book = repo / "book.tex"
        text = book.read_text(encoding="utf-8")
        text = text.replace("\\begin{document}", "\\cover{figures/cover.pdf}\n\\begin{document}", 1)
        text = text.replace("\\backmatter", "\\backmatter\n\\include{chapters/99-afterword}", 1)
        book.write_text(text, encoding="utf-8")
        args = Args()
        args.repo = repo
        args.json = False
        self.assertEqual(command_migrate(args), 0)
        migrated = load_config(repo)
        self.assertEqual(migrated.chapter_count, 3)
        self.assertTrue(migrated.modules["afterword"])
        self.assertTrue(migrated.modules["qr"])
        self.assertTrue(migrated.modules["cover"])

    def test_gate_becomes_stale_when_chapter_changes(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        gate = repo / "logs" / "human-gates" / "first-chapter-01.md"
        self.approve(gate, config.title, "chapter", chapter_fingerprint(repo, "01"))
        chapter = repo / "chapters" / "01-draft.tex"
        chapter.write_text(chapter.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")
        status = inspect(config)
        self.assertEqual(status.stage, "chapter_01_review")
        self.assertTrue(any(check.message == "stale" for check in status.checks))

    def test_unwired_chapter_remains_in_review(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        self.approve(repo / "logs" / "human-gates" / "source.md", config.title, "source")
        self.approve(repo / "logs" / "human-gates" / "outline.md", config.title, "outline")
        self.write_chapter(repo, "01")
        book = repo / "book.tex"
        book.write_text(
            book.read_text(encoding="utf-8").replace("\\include{chapters/01-draft}\n", ""),
            encoding="utf-8",
        )
        self.approve(
            repo / "logs" / "human-gates" / "first-chapter-01.md",
            config.title,
            "chapter",
            chapter_fingerprint(repo, "01"),
        )
        status = inspect(config)
        self.assertEqual(status.stage, "chapter_01_review")
        self.assertTrue(any(check.name == "chapter_wiring" and check.status == "block" for check in status.checks))

    def test_fix_creates_structured_registry_and_task(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        (repo / "problems.md").write_text("## Chapter 03\n\n- Figure label overlaps the axis.\n", encoding="utf-8")
        _, message = fix_next(config)
        self.assertIn("Chapter 03", message)
        self.assertTrue((repo / ".mathbook" / "issues.json").exists())
        self.assertTrue((repo / ".mathbook" / "tasks" / "repair-problem-0001.md").exists())

    def test_explicit_issue_heading_is_one_stable_issue(self) -> None:
        repo, _ = self.init_project(".tex")
        (repo / "problems.md").write_text(
            "## Chapter 10\n\n## P-009: Fix spacing\n- Location: Example 10.9\n- Status: open\n",
            encoding="utf-8",
        )
        issues = parse_problem_inbox(repo)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].id, "P-009")
        self.assertIn("Example 10.9", issues[0].text)

    def test_issue_resolve_persists_without_editing_problem_inbox(self) -> None:
        repo, _ = self.init_project(".tex")
        inbox = repo / "problems.md"
        inbox.write_text("## P-001: Replace malformed token\n", encoding="utf-8")
        args = Args()
        args.repo = repo
        args.action = "resolve"
        args.issue_id = "p-001"
        args.status = "resolved"
        args.json = False
        self.assertEqual(command_issues(args), 0)
        self.assertEqual(json.loads((repo / ".mathbook" / "issues.json").read_text(encoding="utf-8"))["issues"][0]["status"], "resolved")
        self.assertIn("P-001", inbox.read_text(encoding="utf-8"))

    def test_tex_lint_and_deterministic_fix_normalize_both_token_forms(self) -> None:
        repo, config = self.init_project(".tex")
        chapter = repo / "chapters" / "10-draft.tex"
        chapter.write_text("\\chapter{Spacing}\nbadtoken and \\\\badtoken\n", encoding="utf-8")
        (repo / "blueprint" / "repair-rules.json").write_text(json.dumps({"rules": [{
            "id": "spacing",
            "issue_terms": ["badtoken"],
            "globs": ["chapters/*.tex"],
            "lint": [
                {"pattern": "\\\\\\\\badtoken\\b", "message": "double token"},
                {"pattern": "(?<!\\\\)\\bbadtoken\\b", "message": "bare token"}
            ],
            "replacements": [
                {"type": "literal", "from": "\\\\badtoken", "replacement": r"\badtoken"},
                {"type": "regex", "pattern": "(?<!\\\\)\\bbadtoken\\b", "replacement": r"\badtoken"}
            ]
        }]}), encoding="utf-8")
        (repo / "problems.md").write_text("## P-001: malformed badtoken\n", encoding="utf-8")
        self.assertEqual(tex_lint_check(config).status, "block")
        with patch("mathbook.engine._compile_book"):
            status, _ = fix_next(config)
        self.assertEqual(status.stage, "kb_build")
        self.assertEqual(tex_lint_check(config).status, "pass")
        self.assertIn("\\badtoken", chapter.read_text(encoding="utf-8"))
        resolved = json.loads((repo / ".mathbook" / "issues.json").read_text(encoding="utf-8"))["issues"][0]
        self.assertIn("Applied project repair rules", resolved["resolution"])
        self.assertIn("lint passed", resolved["validation"])

    def test_studio_expansion_selector_supports_one_range_list_and_all(self) -> None:
        repo, config = self.init_project(".tex")
        for chapter in ("01", "03", "07"):
            self.write_chapter(repo, chapter)
        self.assertEqual(_expand_selector(config, "03"), ["03"])
        self.assertEqual(_expand_selector(config, "03-05"), ["03", "04", "05"])
        self.assertEqual(_expand_selector(config, "7, 1, 7"), ["01", "07"])
        self.assertEqual(_expand_selector(config, "all"), ["01", "03", "07"])

    def test_studio_repair_all_is_not_limited_to_twelve_issues(self) -> None:
        repo, config = self.init_project(".tex")
        chapter = repo / "chapters" / "10-draft.tex"
        chapter.write_text("\\chapter{Repair}\nmalformed-token\n", encoding="utf-8")
        rules = {"rules": [{
            "id": "malformed-token",
            "issue_terms": ["malformed-token"],
            "globs": ["chapters/*.tex"],
            "lint": [{"pattern": "malformed-token", "message": "malformed token"}],
            "replacements": [{"type": "literal", "from": "malformed-token", "replacement": "valid-token"}],
        }]}
        (repo / "blueprint" / "repair-rules.json").write_text(json.dumps(rules), encoding="utf-8")
        issues = "\n".join(f"## P-{number:03d}: malformed-token issue" for number in range(1, 14))
        (repo / "problems.md").write_text(issues + "\n", encoding="utf-8")
        with patch("mathbook.engine._compile_book"):
            run_repairs(config)
        registry = json.loads((repo / ".mathbook" / "issues.json").read_text(encoding="utf-8"))
        self.assertEqual(len(registry["issues"]), 13)
        self.assertTrue(all(issue["status"] == "resolved" for issue in registry["issues"]))
        revisions = [json.loads(line) for line in (repo / "logs" / "revisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(revisions), 26)
        self.assertTrue(all(row["source"] == "problems.md" for row in revisions))

    def test_experience_store_groups_deduplicates_and_counts_experiments(self) -> None:
        shared = self.temp_root() / "repair-experience.json"
        projects = [self.init_project(".tex") for _ in range(2)]
        for index, (repo, config) in enumerate(projects, 1):
            (repo / "problems.md").write_text(
                f"## P-001: Figure label overlaps the axis in Chapter {index + 2:02d}\n"
                f"## P-002: Figure label overlaps the axis in Chapter {index + 2:02d}\n",
                encoding="utf-8",
            )
            registry = {
                "issues": [
                    {
                        "id": issue_id,
                        "chapter": f"{index + 2:02d}",
                        "text": f"Figure label overlaps the axis in Chapter {index + 2:02d}",
                        "status": "resolved",
                        "resolution": "Moved the label outside the plotted data.",
                        "validation": "Rendered preview inspected.",
                    }
                    for issue_id in ("P-001", "P-002")
                ]
            }
            registry_path = repo / ".mathbook" / "issues.json"
            registry_path.parent.mkdir(parents=True, exist_ok=True)
            registry_path.write_text(json.dumps(registry), encoding="utf-8")
            configured = replace(config, experience=ExperienceConfig(store=str(shared)))
            capture_experiment(configured)
            capture_experiment(configured)

        store = load_experience_store(shared)
        self.assertEqual(len(store["patterns"]), 1)
        self.assertEqual(store["patterns"][0]["category"], "figures")
        self.assertEqual(store["patterns"][0]["frequency"], 2)
        markdown = shared.with_suffix(".md").read_text(encoding="utf-8")
        self.assertIn("## figures", markdown)
        self.assertIn("[2 experiments]", markdown)

    def test_task_prompt_uses_experience_as_secondary_to_current_problem(self) -> None:
        repo, config = self.init_project(".tex")
        shared = repo / ".mathbook" / "repair-experience.json"
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text(json.dumps({
            "version": 1,
            "patterns": [{
                "id": "exp-figures-example",
                "category": "figures",
                "title": "Figure label overlaps the axis",
                "normalized_key": "figure label overlaps the axis",
                "repair": "Move the label after checking the current geometry.",
                "validation": "Inspect a fresh render.",
                "frequency": 4,
                "experiments": ["a", "b", "c", "d"],
            }],
        }), encoding="utf-8")
        configured = replace(config, experience=ExperienceConfig(store=str(shared), max_patterns=3))
        status = ProjectStatus("repair", "Repair P-101", (), current_chapter="03")
        prompt = _task_prompt(configured, status, "Current problems.md issue: the figure label overlaps the axis.")
        self.assertIn("problems.md and current deterministic checks as authoritative", prompt)
        self.assertIn("Historical repair experience", prompt)
        self.assertIn("[4 experiments]", prompt)
        self.assertGreater(prompt.rfind("Current case priority"), prompt.rfind("Historical repair experience"))

        disabled = replace(configured, experience=ExperienceConfig(mode="off", store=str(shared)))
        disabled_prompt = _task_prompt(disabled, status, "Current problems.md issue: the figure label overlaps the axis.")
        self.assertNotIn("[4 experiments]", disabled_prompt)

    def test_experience_capture_rejects_incomplete_experiment(self) -> None:
        repo, config = self.init_project(".tex")
        (repo / "problems.md").write_text("## P-001: unresolved layout problem\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "incomplete experiment"):
            capture_experiment(config, repo / ".mathbook" / "experience.json")

    def test_experience_config_round_trips(self) -> None:
        repo, config = self.init_project(".tex")
        write_config(replace(config, experience=ExperienceConfig(mode="off", store="shared/experience.json", max_patterns=5)))
        loaded = load_config(repo)
        self.assertEqual(loaded.experience.mode, "off")
        self.assertEqual(loaded.experience.store, "shared/experience.json")
        self.assertEqual(loaded.experience.max_patterns, 5)

    def test_figure_review_records_asset_and_preview_hashes(self) -> None:
        repo, config = self.init_project(".tex")
        asset = repo / "figures" / "diagram.tex"
        preview = repo / "logs" / "figure-previews" / "diagram.png"
        asset.parent.mkdir(parents=True, exist_ok=True)
        preview.parent.mkdir(parents=True, exist_ok=True)
        asset.write_text("% figure\n", encoding="utf-8")
        preview.write_bytes(b"preview-v1")
        args = Args()
        args.repo = repo
        args.asset = asset
        args.preview = preview
        args.status = "passed"
        args.notes = "checked"
        self.assertEqual(command_figure_review(args), 0)
        record = json.loads((repo / "logs" / "figure-reviews.json").read_text(encoding="utf-8"))["reviews"]["figures/diagram.tex"]
        self.assertEqual(record["preview_sha256"], hashlib.sha256(b"preview-v1").hexdigest())
        preview.write_bytes(b"preview-v2")
        self.assertEqual(figure_check(repo).status, "pass")
        chapter = repo / "chapters" / "01-draft.tex"
        chapter.parent.mkdir(parents=True, exist_ok=True)
        chapter.write_text("\\chapter{One}\n\\input{figures/diagram}\n", encoding="utf-8")
        check = figure_check(repo, "01")
        self.assertEqual(check.status, "pass")
        self.assertIn("individually_reviewed=1", check.message)

    def test_pdf_viewer_opens_compiled_book_without_figure_ledger(self) -> None:
        repo, config = self.init_project(".tex")
        pdf = repo / "book.pdf"
        pdf.write_bytes(b"pdf")
        with patch("mathbook.viewer._open_path") as opener:
            self.assertTrue(os.path.samefile(run_figure_workflow(config), pdf))
        opener.assert_called_once()
        # Windows may report the same temp path using its short or long name.
        self.assertTrue(os.path.samefile(opener.call_args.args[0], pdf))

        pdf.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "book.pdf is missing"):
            run_figure_workflow(config, open_browser=False)

    def test_source_plan_preserves_free_form_roles_and_constraints(self) -> None:
        repo, config = self.init_project(".tex")
        plan = configure_source_plan(config, "Source A is content; if a later source is style-only, do not index it as content. Ratio and chapter mapping are project-specific.")
        payload = load_source_plan(repo)
        self.assertTrue(plan.exists())
        self.assertIn(config.source_ids[0], payload["sources"])
        self.assertIn("Ratio and chapter mapping", payload["instruction"])

    def test_added_source_adds_one_kb_without_rewriting_existing_indexes(self) -> None:
        repo, config = self.init_project(".tex")
        run_next(config)
        existing = repo / "sources" / "kb" / f"{config.source_ids[0]}.units.jsonl"
        before = hashlib.sha256(existing.read_bytes()).hexdigest()
        outline = repo / "blueprint" / "stage1-blueprint.md"
        outline.parent.mkdir(parents=True, exist_ok=True)
        outline.write_text("# Existing outline\n", encoding="utf-8")
        reference = repo.parent / "new-reference.md"
        reference.write_text("# Added reference\n\nA local theorem and example.\n", encoding="utf-8")
        sidecar = reference.parent / "images" / "reference-diagram.png"
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_bytes(b"diagram")

        result = add_reference_source(repo, reference, requested_id="added-reference", usage_instruction="Use as an additional content reference; preserve the existing outline.")

        updated = load_config(repo)
        self.assertEqual(result["status"], "ready")
        self.assertIn("added-reference", updated.added_source_ids)
        self.assertTrue((repo / "sources" / "kb" / "added-reference.units.jsonl").exists())
        self.assertEqual(
            (repo / "sources" / "native-md" / "images" / "reference-diagram.png").read_bytes(),
            b"diagram",
        )
        self.assertEqual(hashlib.sha256(existing.read_bytes()).hexdigest(), before)
        self.assertEqual(outline.read_text(encoding="utf-8"), "# Existing outline\n")
        self.assertTrue((repo / "blueprint" / "source-additions" / "added-reference-impact.md").exists())

    def test_init_copies_native_source_sidecar_assets(self) -> None:
        base = self.temp_root()
        source_dir = base / "source-material"
        source = source_dir / "notes.md"
        image = source_dir / "images" / "diagram.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"image")
        source.write_text("# Notes\n\n![](images/diagram.jpg)\n", encoding="utf-8")
        repo = base / "book"
        args = Args()
        args.source = source
        args.additional_source = []
        args.repo = repo
        args.title = "Sidecar Test"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 1800
        args.ocr_command = ""

        command_init(args)

        self.assertEqual(
            (repo / "sources" / "native-md" / "images" / "diagram.jpg").read_bytes(),
            b"image",
        )

    def test_simple_init_uses_sibling_workspace_and_recent_experiment(self) -> None:
        workspace = self.temp_root()
        source = workspace / "book-resources" / "geometry" / "notes.md"
        source.parent.mkdir(parents=True)
        source.write_text("# Geometry\n", encoding="utf-8")
        args = Args()
        args.source = Path("geometry") / "notes.md"
        args.additional_source = []
        args.repo = None
        args.title = "Visual Geometry"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = None
        args.agent_timeout = 1800
        args.ocr_command = ""

        with patch("mathbook.cli._workspace_root", return_value=workspace), patch(
            "mathbook.cli._default_agent_command",
            return_value="codex exec --sandbox workspace-write -",
        ):
            command_init(args)
            repo = workspace / "mathbook-experiments" / "Visual-Geometry"
            self.assertEqual(_resolve_experiment_repo(None), repo)

        config = load_config(repo)
        self.assertEqual(config.title, "Visual Geometry")
        self.assertEqual(config.agent.command, "codex exec --sandbox workspace-write -")
        self.assertTrue((repo / "sources" / "native-md" / "notes.md").exists())

    def test_init_accepts_a_direction_directory_and_assigns_unique_source_ids(self) -> None:
        workspace = self.temp_root()
        direction = workspace / "book-resources" / "geometry"
        direction.mkdir(parents=True)
        (direction / "introduction.md").write_text("# Introduction\n\n![](images/diagram.jpg)\n", encoding="utf-8")
        (direction / "introduction.pdf").write_bytes(b"pdf")
        nested = direction / "advanced"
        nested.mkdir()
        (nested / "notes.tex").write_text("\\section{Notes}\n", encoding="utf-8")
        image = direction / "images" / "diagram.jpg"
        image.parent.mkdir()
        image.write_bytes(b"image")
        args = Args()
        args.source = Path("geometry")
        args.additional_source = []
        args.repo = None
        args.title = "Geometry Directory"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 1800
        args.ocr_command = ""

        with patch("mathbook.cli._workspace_root", return_value=workspace):
            command_init(args)

        repo = workspace / "mathbook-experiments" / "Geometry-Directory"
        config = load_config(repo)
        self.assertEqual(len(config.source_paths), 3)
        self.assertEqual(len(set(config.source_ids)), 3)
        self.assertTrue((repo / "sources" / "raw-pdf" / "introduction.pdf").exists())
        self.assertTrue((repo / "sources" / "native-md" / "introduction.md").exists())
        self.assertTrue((repo / "sources" / "native-tex" / "notes.tex").exists())
        self.assertTrue((repo / "sources" / "native-md" / "images" / "diagram.jpg").exists())

    def test_pdf_with_native_companion_skips_ocr_and_repair(self) -> None:
        base = self.temp_root()
        source_dir = base / "source-material"
        source_dir.mkdir()
        (source_dir / "book.md").write_text("# Native\n\nThis is the authored source.\n", encoding="utf-8")
        (source_dir / "book.pdf").write_bytes(b"pdf")
        repo = base / "book"
        args = Args()
        args.source = source_dir
        args.additional_source = []
        args.repo = repo
        args.title = "Native Companion"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = ""

        command_init(args)
        config = load_config(repo)
        configure_source_plan(config, "Use the native source as content and its PDF as a layout companion.")
        source_plan = load_source_plan(repo)["sources"]
        pdf_id = next(
            source_id
            for source_id, value in source_plan.items()
            if str(value["path"]).lower().endswith(".pdf")
        )
        self.assertFalse(source_plan[pdf_id]["include_in_kb"])
        self.assertIn("companion-pdf", source_plan[pdf_id]["uses"])
        self.assertEqual(inspect(config).stage, "kb_build")
        self.assertEqual(run_next(config).stage, "source_review")
        self.assertFalse(any((repo / "sources" / "ocr-raw").glob("**/*.md")))
        self.assertEqual(repair_integrity_check(config).status, "pass")

    def test_verification_only_pdf_with_different_name_skips_ocr(self) -> None:
        base = self.temp_root()
        source_dir = base / "source-material"
        source_dir.mkdir()
        (source_dir / "notes.md").write_text("# Native\n\nAuthored source text.\n", encoding="utf-8")
        (source_dir / "reference-edition.pdf").write_bytes(b"pdf")
        repo = base / "book"
        args = Args()
        args.source = source_dir
        args.additional_source = []
        args.repo = repo
        args.title = "Verification Companion"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = ""

        command_init(args)
        config = load_config(repo)
        configure_source_plan(config, "Use the Markdown for content and the differently named PDF only for verification.")
        plan_path = repo / "blueprint" / "source-plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        pdf_id = next(
            source_id
            for source_id, value in plan["sources"].items()
            if str(value["path"]).lower().endswith(".pdf")
        )
        plan["sources"][pdf_id].update({
            "include_in_kb": False,
            "include_for_style": False,
            "uses": ["content-verification", "page-and-figure-reference"],
        })
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.assertEqual(inspect(config).stage, "kb_build")
        self.assertEqual(run_next(config).stage, "source_review")
        self.assertFalse(any((repo / "sources" / "ocr-raw").glob("**/*.md")))
        self.assertIn("OCR skipped", repair_integrity_check(config).message)

    def test_style_only_pdf_still_requires_ocr(self) -> None:
        base = self.temp_root()
        source = base / "style-reference.pdf"
        source.write_bytes(b"pdf")
        repo = base / "book"
        args = Args()
        args.source = source
        args.additional_source = []
        args.repo = repo
        args.title = "PDF Style Reference"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = ""

        command_init(args)
        config = load_config(repo)
        configure_source_plan(config, "Use this PDF only as a prose style reference.")
        plan_path = repo / "blueprint" / "source-plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        source_id = config.source_ids[0]
        plan["sources"][source_id]["include_in_kb"] = False
        plan["sources"][source_id]["include_for_style"] = True
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.assertEqual(inspect(config).stage, "ocr_extract")

    def test_high_quality_ocr_is_promoted_without_repair(self) -> None:
        base = self.temp_root()
        source = base / "clean.pdf"
        source.write_bytes(b"%PDF-clean")
        helper = base / "clean_ocr.py"
        page = "# Heading\n" + ("A recognized mathematical sentence with stable spacing. " * 3) + "\n"
        quality_text = "<!-- page 1 -->\n" + page + "<!-- page 2 -->\n" + page
        helper.write_text(
            "from pathlib import Path\n"
            "import os\n"
            "raw=Path(os.environ['MATHBOOK_OCR_RAW_DIR']); raw.mkdir(parents=True, exist_ok=True)\n"
            f"(raw/'clean.md').write_text({quality_text!r}, encoding='utf-8')\n",
            encoding="utf-8",
        )
        repo = base / "book"
        args = Args()
        args.source = source
        args.additional_source = []
        args.repo = repo
        args.title = "High Quality OCR"
        args.chapter_count = None
        args.adopt = False
        args.agent_command = ""
        args.agent_timeout = 30
        args.ocr_command = f'"{sys.executable}" "{helper}"'

        command_init(args)
        config = load_config(repo)
        self.assertEqual(run_next(config).stage, "kb_build")
        self.assertTrue((repo / "sources" / "canonical" / "clean.md").exists())
        self.assertFalse((repo / "sources" / "repaired").exists())
        self.assertEqual(repair_integrity_check(config).status, "pass")

    def test_studio_session_is_persistent_and_once_mode_is_noninteractive(self) -> None:
        repo, config = self.init_project(".tex")
        session = StudioSession(review_chapter02=True, last_action="test")
        save_session(repo, session)
        loaded = load_session(repo)
        self.assertTrue(loaded.review_chapter02)
        self.assertEqual(loaded.last_action, "test")
        self.assertEqual(studio_loop(config, once=True), 1)
        self.assertTrue((repo / ".mathbook" / "studio.log").exists())

    def test_optional_chapter02_review_enters_stage_inspection(self) -> None:
        repo, config = self.init_project(".tex")
        session = StudioSession(review_chapter02=True)
        effective = _config_for_session(config, session, config.calibration_chapters)
        self.assertEqual(effective.calibration_chapters, ("01", "02"))
        disabled = _config_for_session(config, StudioSession(review_chapter02=False), config.calibration_chapters)
        self.assertEqual(disabled.calibration_chapters, ("01",))

    def test_generic_package_contains_no_product_case_policy(self) -> None:
        package = Path(__file__).parents[1] / "src" / "mathbook"
        files = [
            *package.glob("*.py"),
            package / "resources" / "tools" / "ocr_repair_agent.py",
            package / "resources" / "contracts" / "ocr-repair-guide.md",
            Path(__file__).parents[1] / "README.md",
        ]
        text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in files
            if path.exists()
        ).lower()
        for forbidden in ("5:3:2", "dominant_chapters", "group-galois", "abel-theorem", "qquad", "noetherian"):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
