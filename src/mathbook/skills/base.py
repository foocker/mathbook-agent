from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..models import ProjectConfig, SkillConfig


@dataclass(frozen=True)
class Availability:
    capability: str
    enabled: bool
    available: bool
    message: str
    resource: Path | None = None
    executor: str = ""
    version: str = ""
    manifest: Path | None = None


@dataclass(frozen=True)
class SkillAction:
    capability: str
    title: str
    instructions: str
    resource: Path | None = None
    executor: str = ""


class SkillAdapter(Protocol):
    capability: str
    spec: SkillConfig

    def availability(self, config: ProjectConfig) -> Availability: ...

    def action(self, config: ProjectConfig, stage: str) -> SkillAction: ...
