from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..config import DEFAULT_SKILLS
from ..models import Check, ProjectConfig, SkillConfig
from .base import Availability, SkillAction
from .workspace import resolve_skill, resource_roots


EXECUTORS = {
    "ocr_extract": "tool",
    "ocr_repair": "tool-agent",
    "kb": "internal",
    "artwork_search": "tool",
    "style": "agent",
    "math_figures": "agent",
    "decorative_images": "agent",
    "biographies": "agent",
}


@dataclass(frozen=True)
class ResolvedResource:
    path: Path
    root: Path
    origin: str
    manifest: Path | None = None
    version: str = ""


def _manifest_for(skill_root: Path) -> Path | None:
    candidates = [skill_root / "manifest.json", skill_root / ".claude-plugin" / "plugin.json"]
    return next((path for path in candidates if path.exists()), None)


def _read_manifest(path: Path, expected_name: str) -> tuple[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid manifest {path}: {exc}") from exc
    name = str(payload.get("name", "")).strip()
    version = str(payload.get("version", "")).strip()
    if name != expected_name:
        raise ValueError(f"manifest name mismatch: expected {expected_name}, got {name or '(missing)'}")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version):
        raise ValueError(f"manifest version is missing or invalid for {expected_name}: {version or '(missing)'}")
    return name, version


@dataclass(frozen=True)
class CapabilityAdapter:
    capability: str
    spec: SkillConfig

    @property
    def executor(self) -> str:
        return EXECUTORS.get(self.capability, "agent")

    def _resolve(self, config: ProjectConfig) -> ResolvedResource | None:
        for root, origin in resource_roots(config, self.spec.adapter):
            if self.spec.skill:
                resource = resolve_skill(root, self.spec.skill)
                if resource is None:
                    continue
                skill_root = root / "skills" / self.spec.skill
                manifest = _manifest_for(skill_root)
                version = ""
                if manifest:
                    _, version = _read_manifest(manifest, self.spec.skill)
                return ResolvedResource(resource, root, origin, manifest, version)
            if self.spec.tool:
                resource = root / self.spec.tool
                if resource.exists():
                    return ResolvedResource(resource, root, origin)
        return None

    def availability(self, config: ProjectConfig) -> Availability:
        executor = self.executor
        if not self.spec.enabled:
            return Availability(self.capability, False, False, "disabled by book.toml", executor=executor)
        label = self.spec.skill or self.spec.tool or self.capability
        try:
            resolved = self._resolve(config)
        except ValueError as exc:
            return Availability(self.capability, True, False, str(exc), executor=executor)
        if resolved is None:
            return Availability(
                self.capability,
                True,
                False,
                f"{self.spec.adapter} resource not found: {label}",
                executor=executor,
            )

        base = dict(
            resource=resolved.path,
            executor=executor,
            version=resolved.version,
            manifest=resolved.manifest,
        )
        if self.spec.skill and resolved.manifest is None:
            return Availability(
                self.capability, True, False, f"skill manifest is missing: {label}", **base
            )

        if self.capability == "ocr_extract":
            if importlib.util.find_spec("requests") is None:
                return Availability(self.capability, True, False, "Python dependency is missing: requests", **base)
            has_token = bool(os.environ.get("PADDLEOCR_TOKEN"))
            if not self.spec.command and not has_token:
                return Availability(
                    self.capability,
                    True,
                    False,
                    "OCR extractor is installed, but no command or PaddleOCR token is available",
                    **base,
                )

        if self.capability == "ocr_repair":
            helper = resolved.path.parent / "kb_build_units.py"
            guides = [
                resolved.root / "contracts" / "ocr-repair-guide.md",
                resolved.root / "domains" / "math-book" / "truth" / "ocr-repair-guide.md",
            ]
            guide_exists = any(path.exists() for path in guides)
            missing = ([helper.name] if not helper.exists() else []) + ([] if guide_exists else ["ocr-repair-guide.md"])
            if missing:
                return Availability(
                    self.capability,
                    True,
                    False,
                    "OCR repair runtime is missing: " + ", ".join(missing),
                    **base,
                )

        if self.capability == "math_figures":
            missing = [command for command in ("latexmk", "pdftoppm") if not shutil.which(command)]
            if missing:
                return Availability(
                    self.capability,
                    True,
                    False,
                    "OpenTikZ runtime is missing: " + ", ".join(missing),
                    **base,
                )

        mode = ""
        if self.capability == "decorative_images":
            host_mode = os.environ.get("MATHBOOK_HOST_IMAGEGEN", "").lower() in {"1", "true", "yes", "on"}
            if host_mode:
                mode = "host-native"
            else:
                node = shutil.which("node")
                check_mode = resolved.path.parent / "scripts" / "check-mode.js"
                if not node or not check_mode.exists():
                    return Availability(
                        self.capability,
                        True,
                        False,
                        "no host image generator is declared and the bundled image runtime requires node",
                        **base,
                    )
                try:
                    completed = subprocess.run(
                        [node, str(check_mode), "--json"],
                        cwd=resolved.path.parent,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        capture_output=True,
                        timeout=5,
                        check=True,
                    )
                    mode = str(json.loads(completed.stdout).get("mode", "unknown"))
                except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
                    return Availability(
                        self.capability, True, False, f"bundled image runtime check failed: {exc}", **base
                    )
                if mode != "A":
                    return Availability(
                        self.capability,
                        True,
                        False,
                        f"bundled image runtime is {mode}; use an available host image generator or enable its API runtime",
                        **base,
                    )

        version = f" v{resolved.version}" if resolved.version else ""
        mode_text = f", mode {mode}" if mode else ""
        message = f"ready: {label}{version} [{resolved.origin}; {executor}{mode_text}]"
        return Availability(self.capability, True, True, message, **base)

    def action(self, config: ProjectConfig, stage: str) -> SkillAction:
        availability = self.availability(config)
        if not availability.available:
            raise FileNotFoundError(availability.message)
        contracts = {
            "ocr_extract": "Extract every PDF into sequential page-anchored raw Markdown and images under the standard source directories.",
            "kb": "Use the MathBook KB contract. Check explicitly referenced unit IDs first, then search by the current chapter's scope. Verify source anchors and cite only repaired/canonical/native units.",
            "artwork_search": "Search Wikimedia Commons for candidate artworks and archival images. Compare thematic relevance, resolution, creator and collection metadata, and license status. Use only results marked reusable unless rights are independently verified. Record full attribution and the direct source URL.",
            "style": "Read the complete bundled skill. Inventory the available style samples and their scope, extract only patterns supported by evidence, state confidence and limitations, and calibrate with both a rule-compliance critic and an independent direct comparison against the samples. Do not require multiple registers when they are not present.",
            "math_figures": "For requests explicitly marked redraw, read the complete bundled OpenTikZ skill, create an editable standalone-compilable figure, render and inspect one preview, and record a source-hash-bound review. Do not redraw a suitable declared source asset.",
            "decorative_images": "Read the complete bundled image skill and create only non-factual decorative raster imagery. Never use it for definitions, data, proof steps, or precise geometry.",
            "ocr_repair": "Repair raw OCR into canonical text with sequential page anchors, image integrity, repair notes, and a machine-readable report.",
            "biographies": "When the optional biography module is enabled, handle only structured mathematician biography inserts. Keep stories, quotations, and illustrations on their separate project-configured workflows. Plan relevant people for the whole book, verify factual sources, apply configured formatting, and maintain a plan-hash-bound no-duplicate ledger.",
        }
        return SkillAction(
            self.capability,
            f"{self.capability} adapter for {stage}",
            contracts.get(self.capability, f"Execute capability {self.capability} for stage {stage}."),
            availability.resource,
            availability.executor,
        )


class SkillRegistry:
    def __init__(self, config: ProjectConfig):
        specs = dict(DEFAULT_SKILLS)
        specs.update(config.skills)
        self.specs = specs
        self.adapters = {
            capability: CapabilityAdapter(capability, spec)
            for capability, spec in specs.items()
            if spec.adapter in {"bundled", "workspace"}
        }

    def availability(self, config: ProjectConfig, capability: str) -> Availability:
        adapter = self.adapters.get(capability)
        if adapter is None:
            return Availability(capability, False, False, "adapter is not configured")
        return adapter.availability(config)

    def action(self, config: ProjectConfig, capability: str, stage: str) -> SkillAction:
        adapter = self.adapters.get(capability)
        if adapter is None:
            raise FileNotFoundError(f"adapter is not configured: {capability}")
        return adapter.action(config, stage)

    def all(self, config: ProjectConfig) -> list[Availability]:
        return [self.availability(config, capability) for capability in sorted(self.specs)]

    def checks(self, config: ProjectConfig) -> list[Check]:
        checks: list[Check] = []
        for availability in self.all(config):
            status = "pass" if availability.available else "info"
            checks.append(Check(f"skill_{availability.capability}", status, availability.message))
        return checks
