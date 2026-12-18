from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class SkillConfig:
    adapter: str = "workspace"
    skill: str = ""
    tool: str = ""
    enabled: bool = True
    required: bool = False
    command: str = ""


@dataclass(frozen=True)
class AgentConfig:
    command: str = ""
    timeout_seconds: int = 1800


@dataclass(frozen=True)
class PageBudgetConfig:
    minimum: int = 0
    target_min: int = 0
    target_max: int = 0
    soft_max: int = 0


@dataclass(frozen=True)
class ExperienceConfig:
    mode: str = "auto"
    store: str = ""
    max_patterns: int = 8


@dataclass(frozen=True)
class BiographyConfig:
    target_count: int = 0
    min_length: int = 180
    max_length: int = 320
    length_unit: str = "characters"
    environment: str = ""
    title_template: str = ""
    placement_rules: str = ""
    require_sources: bool = True
    human_review: bool = True


@dataclass(frozen=True)
class ProjectConfig:
    root: Path
    title: str
    source_path: str
    source_kind: str
    template: str = "elegantbook"
    project_setup_complete: bool = True
    editorial_features: dict[str, bool] = field(default_factory=dict)
    source_paths: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    added_source_ids: tuple[str, ...] = ()
    chapter_count: int | None = None
    calibration_chapters: tuple[str, ...] = ("01",)
    optional_review_chapters: tuple[str, ...] = ("02",)
    outline_roles: tuple[str, ...] = ("outline-planner", "pedagogy-critic", "style-editor", "figure-planner")
    chapter_roles: tuple[str, ...] = ("writer", "claim-reviewer", "pedagogy-critic", "style-editor", "figure-planner")
    source_review_roles: tuple[str, ...] = ("source-reviewer",)
    afterword_roles: tuple[str, ...] = ("afterword-writer", "style-editor")
    cover_roles: tuple[str, ...] = ("cover-designer", "style-editor")
    consistency_roles: tuple[str, ...] = ("book-editor", "style-editor")
    biography_roles: tuple[str, ...] = ("historian", "claim-reviewer")
    modules: dict[str, bool] = field(default_factory=dict)
    skills: dict[str, SkillConfig] = field(default_factory=dict)
    skill_workspace_root: str = ""
    agent: AgentConfig = field(default_factory=AgentConfig)
    page_budget: PageBudgetConfig = field(default_factory=PageBudgetConfig)
    experience: ExperienceConfig = field(default_factory=ExperienceConfig)
    biographies: BiographyConfig = field(default_factory=BiographyConfig)


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    message: str


@dataclass(frozen=True)
class ProjectStatus:
    stage: str
    next_action: str
    checks: tuple[Check, ...]
    current_chapter: str = ""
    source: str = ""

    @property
    def blocked(self) -> bool:
        return any(check.status == "block" for check in self.checks)


@dataclass(frozen=True)
class Issue:
    id: str
    chapter: str
    text: str
    status: str = "open"
    source: str = "problems.md"
    kind: str = "agent"
