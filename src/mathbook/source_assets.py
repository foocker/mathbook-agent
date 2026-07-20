from __future__ import annotations

import hashlib
import shutil
from pathlib import Path


SIDECAR_DIRECTORIES = ("images", "imgs", "figures")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_source_sidecars(source: Path, destination: Path) -> list[Path]:
    """Copy conventional native-source asset folders without rewriting links."""
    if source.suffix.lower() not in {".md", ".markdown", ".tex"}:
        return []
    copied: list[Path] = []
    for name in SIDECAR_DIRECTORIES:
        source_dir = source.parent / name
        if not source_dir.is_dir():
            continue
        target_dir = destination.parent / name
        for asset in sorted(path for path in source_dir.rglob("*") if path.is_file()):
            target = target_dir / asset.relative_to(source_dir)
            if target.exists():
                if _digest(target) != _digest(asset):
                    raise ValueError(
                        f"source sidecar collision at {target}; use distinct source asset names"
                    )
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(asset, target)
            copied.append(target)
    return copied
