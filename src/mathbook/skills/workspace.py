from __future__ import annotations

import os
from pathlib import Path

from ..models import ProjectConfig


def bundled_resource_root() -> Path:
    return Path(__file__).resolve().parents[1] / "resources"


def resource_roots(config: ProjectConfig, adapter: str = "workspace") -> list[tuple[Path, str]]:
    roots: list[tuple[Path, str]] = []
    if adapter == "workspace":
        if config.skill_workspace_root:
            configured = Path(config.skill_workspace_root)
            roots.append((configured if configured.is_absolute() else config.root / configured, "configured"))
        if os.environ.get("MATHBOOK_SKILLS_ROOT"):
            roots.append((Path(os.environ["MATHBOOK_SKILLS_ROOT"]), "environment"))
    roots.append((bundled_resource_root(), "bundled"))
    if adapter == "workspace":
        roots.extend((path, "discovered") for path in config.root.parents)

    resolved: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for path, origin in roots:
        path = path.resolve()
        if path in seen:
            continue
        seen.add(path)
        if (path / "skills").is_dir() and (path / "tools").is_dir():
            resolved.append((path, origin))
    return resolved


def discover_workspace(config: ProjectConfig) -> Path | None:
    roots = resource_roots(config, "workspace")
    return roots[0][0] if roots else None


def resolve_skill(root: Path, name: str) -> Path | None:
    base = root / "skills" / name
    candidates = [base / "SKILL.md", base / "skills" / "using-opentikz" / "SKILL.md"]
    return next((path for path in candidates if path.exists()), None)
