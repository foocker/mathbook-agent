from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from mathbook.biographies import (
    PLAN_PATH,
    biography_fingerprint,
    biography_stage,
    configure_biographies,
    validate_biography_ledger,
    validate_biography_plan,
)
from mathbook.checks import biography_check
from mathbook.config import load_config, write_config
from mathbook.gates import set_gate_status, write_gate
from mathbook.models import BiographyConfig, ProjectConfig
from mathbook.modules import enabled_checks


class BiographyPluginTests(unittest.TestCase):
    def project(self, *, human_review: bool = False) -> ProjectConfig:
        root = Path(tempfile.mkdtemp(prefix="mathbook-biographies-"))
        (root / "chapters").mkdir(parents=True)
        config = ProjectConfig(
            root=root,
            title="Generic Mathematics Book",
            source_path="",
            source_kind="native_tex",
            chapter_count=2,
            modules={"biography": True, "consistency": False},
            biographies=BiographyConfig(
                target_count=1,
                min_length=10,
                max_length=30,
                length_unit="characters",
                environment="portraitbox",
                title_template="{name} ({years})",
                placement_rules="After the first mathematically relevant section.",
                human_review=human_review,
            ),
        )
        write_config(config)
        return load_config(root)

    def write_plan(self, config: ProjectConfig, people: list[dict] | None = None) -> Path:
        path = config.root / PLAN_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "settings": {
                "target_count": 1,
                "min_length": 10,
                "max_length": 30,
                "length_unit": "characters",
                "format": {
                    "environment": "portraitbox",
                    "title_template": "{name} ({years})",
                },
                "placement_rules": "After the first mathematically relevant section.",
            },
            "people": people or [{
                "person_id": "ada-lovelace",
                "name": "Ada Lovelace",
                "chapter": "01",
                "placement": "after-section:1.1",
                "relevance": "The chapter studies algorithmic descriptions.",
                "sources": ["local-kb:history-unit-1"],
                "status": "planned",
            }],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def insert_and_ledger(self, config: ProjectConfig) -> None:
        chapter = config.root / "chapters" / "01-draft.tex"
        chapter.write_text(
            "\\chapter{Algorithms}\n"
            "% MATHBOOK_BIOGRAPHY: ada-lovelace\n"
            "\\begin{portraitbox}{Ada Lovelace}\n"
            "Relevant life.\n"
            "\\end{portraitbox}\n",
            encoding="utf-8",
        )
        digest = hashlib.sha256((config.root / PLAN_PATH).read_bytes()).hexdigest()
        ledger = {
            "version": 1,
            "plan_sha256": digest,
            "entries": [{
                "person_id": "ada-lovelace",
                "chapter": "01",
                "artifact": "chapters/01-draft.tex",
                "status": "inserted",
                "sources": ["local-kb:history-unit-1"],
                "measured_length": 13,
            }],
        }
        path = config.root / "logs" / "biography-ledger.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_config_round_trip_and_enable_helper(self) -> None:
        config = self.project()
        disabled = replace(config, modules={"biography": False})
        write_config(disabled)
        settings = replace(config.biographies, target_count=3, environment="renwu")
        enabled = configure_biographies(config.root, settings)
        self.assertTrue(enabled.modules["biography"])
        self.assertEqual(enabled.biographies.target_count, 3)
        self.assertEqual(enabled.biographies.environment, "renwu")
        self.assertTrue(enabled.skills["biographies"].enabled)

    def test_plan_must_precede_insertion(self) -> None:
        config = self.project()
        self.assertEqual(biography_stage(config)[0], "biography_plan")
        self.write_plan(config)
        self.assertEqual(validate_biography_plan(config), [])
        self.assertEqual(biography_stage(config)[0], "biography_insert")

    def test_complete_plan_and_ledger_pass_without_human_gate(self) -> None:
        config = self.project(human_review=False)
        self.write_plan(config)
        self.insert_and_ledger(config)
        self.assertEqual(validate_biography_ledger(config), [])
        self.assertEqual(biography_stage(config)[0], "complete")
        self.assertEqual(biography_check(config).status, "pass")

    def test_human_gate_becomes_stale_when_a_biography_changes(self) -> None:
        config = self.project(human_review=True)
        self.write_plan(config)
        self.insert_and_ledger(config)
        gate = config.root / "logs" / "human-gates" / "biography.md"
        fingerprint = biography_fingerprint(config.root)
        write_gate(gate, config.title, "biography", fingerprint)
        set_gate_status(gate, "approved", expected_fingerprint=fingerprint)
        self.assertEqual(biography_stage(config)[0], "complete")
        chapter = config.root / "chapters" / "01-draft.tex"
        chapter.write_text(chapter.read_text(encoding="utf-8") + "% revised\n", encoding="utf-8")
        stage, message = biography_stage(config)
        self.assertEqual(stage, "biography_review")
        self.assertEqual(message, "stale")

    def test_duplicate_person_and_untracked_existing_block_are_rejected(self) -> None:
        config = self.project()
        person = {
            "person_id": "ada-lovelace",
            "name": "Ada Lovelace",
            "chapter": "01",
            "placement": "after-section:1.1",
            "relevance": "Directly relevant.",
            "sources": ["source"],
            "status": "planned",
        }
        path = self.write_plan(config, [person, dict(person, chapter="02")])
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["settings"]["target_count"] = 2
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertTrue(any("duplicate person_id" in error for error in validate_biography_plan(config)))

        self.write_plan(config)
        self.insert_and_ledger(config)
        with (config.root / "chapters" / "02-draft.tex").open("w", encoding="utf-8") as handle:
            handle.write("\\chapter{Second}\n\\begin{portraitbox}{Existing}\nOld block.\n\\end{portraitbox}\n")
        self.assertTrue(any("untracked existing" in error for error in validate_biography_ledger(config)))

    def test_disabled_module_is_not_a_book_blocker(self) -> None:
        config = self.project()
        config = replace(config, modules={"biography": False, "consistency": False})
        self.assertNotIn("biography", {check.name for check in enabled_checks(config)})

    def test_heine_format_is_reference_not_default(self) -> None:
        config = ProjectConfig(root=Path("."), title="Generic", source_path="", source_kind="native_tex")
        self.assertEqual(config.biographies.environment, "")
        self.assertNotIn("renwu", config.biographies.title_template)


if __name__ == "__main__":
    unittest.main()
