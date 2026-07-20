from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .checks import (
    afterword_check,
    biography_check,
    chapter_wiring_check,
    claim_check,
    consistency_check,
    cover_check,
    figure_check,
    page_budget_check,
    qr_check,
    tex_lint_check,
)
from .models import Check, ProjectConfig


class WorkflowModule(Protocol):
    name: str

    def inspect(self, config: ProjectConfig, chapter: str = "") -> Check: ...


@dataclass(frozen=True)
class CheckModule:
    name: str
    checker: Callable[[Path, str], Check]

    def inspect(self, config: ProjectConfig, chapter: str = "") -> Check:
        return self.checker(config.root, chapter)


@dataclass(frozen=True)
class ConfigCheckModule:
    name: str
    checker: Callable[[ProjectConfig, str], Check]

    def inspect(self, config: ProjectConfig, chapter: str = "") -> Check:
        return self.checker(config, chapter)


REGISTRY: dict[str, WorkflowModule] = {
    "chapter_wiring": CheckModule("chapter_wiring", chapter_wiring_check),
    "claims": CheckModule("claims", claim_check),
    "figures": CheckModule("figures", figure_check),
    "tex_lint": ConfigCheckModule("tex_lint", tex_lint_check),
}

BOOK_REGISTRY: dict[str, WorkflowModule] = {
    "consistency": ConfigCheckModule("consistency", consistency_check),
    "page_budget": ConfigCheckModule("page_budget", page_budget_check),
    "afterword": ConfigCheckModule("afterword", afterword_check),
    "qr": ConfigCheckModule("qr", qr_check),
    "cover": ConfigCheckModule("cover", cover_check),
    "biography": ConfigCheckModule("biography", biography_check),
}


def enabled_checks(config: ProjectConfig, chapter: str = "") -> list[Check]:
    checks: list[Check] = []
    for name, module in REGISTRY.items():
        if config.modules.get(name, True):
            checks.append(module.inspect(config, chapter))
    if not chapter:
        for name, module in BOOK_REGISTRY.items():
            default_enabled = name == "consistency"
            if config.modules.get(name, default_enabled):
                checks.append(module.inspect(config, chapter))
    return checks
