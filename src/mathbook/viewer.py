from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _open_path(path: Path) -> None:
    if os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def run_figure_workflow(config, *, open_browser: bool = True) -> Path:
    """Open the compiled book for whole-output visual review."""
    viewer = config.root / "book.pdf"
    if not viewer.exists():
        raise FileNotFoundError("book.pdf is missing; compile the book before visual review")
    if open_browser:
        try:
            _open_path(viewer)
        except OSError:
            pass
    return viewer
