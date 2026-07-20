# Local Environment

`mathbook-agent` uses `uv` for its Python environment. Agent execution, TeX
compilation and PDF inspection remain system dependencies.
This document lists prerequisites and verification commands only; install each
dependency using the method appropriate for the local machine.

## Workstation layout

Use this independent-repository layout:

```text
parent\mathbook-agent        code repository
parent\book-resources       read-only source-material library
parent\mathbook-experiments generated books and experiment artifacts
```

The `mathbook-agent` checkout is the only Git repository in this layout.
`book-resources` and `mathbook-experiments` remain private local directories and
must not be initialized as repositories by MathBook. This keeps large OCR,
image, KB, build, and agent-run artifacts outside version control.

Open the cloned `mathbook-agent` directory as the agent workspace. Keep source PDFs,
native Markdown/TeX, OCR output, KB indexes, and generated manuscripts outside
the code repository. The engine never needs a sibling `domains` or `tools`
directory when using its bundled resources.

## Required software

- Python 3.11 or newer
- `uv`
- Codex CLI, installed and authenticated
- TeX Live with `xelatex`, `latexmk`, and `dvisvgm`
- Poppler with `pdfinfo` and `pdftoppm`
- Windows PowerShell

Studio runs the workflow in one terminal, and generated book directories do
not need to be Git repositories.

Verify that required commands are on `PATH`:

```powershell
Get-Command uv, codex, xelatex, latexmk, pdfinfo, pdftoppm, dvisvgm
uv --version
codex --version
```

Codex must already be authenticated before Studio starts agent work. Keep the
project's agent command in `book.toml`, for example:

```toml
[agent]
command = "codex.cmd exec --skip-git-repo-check --sandbox workspace-write -"
timeout_seconds = 1800
```

## Project environment

After the prerequisites are available, prepare this checkout:

```powershell
cd mathbook-agent
uv sync
uv run mathbook --help
```

Run the test suite and the persistent workbench through the same environment:

```powershell
uv run python -m unittest discover -s tests -v
uv run mathbook studio --repo <book-repo>
```

`uv run` is preferred over a globally installed `mathbook` executable. It
ensures the command uses this checkout and its locked dependencies.

If any prerequisite was installed after PowerShell started, open a new terminal
so its `PATH` is reloaded. `mathbook` reports a build blocker when a compiler is
missing; it does not replace a failed TeX build with a fake PDF.

## OCR and agent credentials

For the bundled PaddleOCR adapter, copy `.env.example` to `.env` in the
`mathbook-agent` checkout and fill in the token:

```powershell
Copy-Item .env.example .env
notepad .env
uv run mathbook run --repo <book> --until-blocked
```

MathBook loads this ignored `.env` automatically. Existing environment
variables take precedence. Keep credentials out of `book.toml`, source files,
and issue logs.

## Single-terminal workflow

`mathbook studio` handles OCR, source planning, drafting, repair, expansion,
figure review, cover, and afterword actions in the current terminal.

The workbench state is resumable from `.mathbook/studio.json`; run history and
live events are retained under `.mathbook/runs/` and `.mathbook/studio.log`.

The Studio `[N]` action accepts a new PDF, TeX, or Markdown reference at any
time. Native text is indexed immediately. A PDF without a native companion is
sent through OCR; clean OCR is promoted directly to canonical text, while
low-quality or uncertain OCR uses the repair adapter. When credentials or an
agent are unavailable, the source remains pending and can be resumed later.
The operation never rebuilds existing `sources/kb/*.units.jsonl` files.

Native Markdown and TeX sources may keep referenced assets in sibling
`images/`, `imgs/`, or `figures/` directories. Initialization and Studio `[N]`
copy those sidecars with their relative paths intact; conflicting files with
the same destination name are rejected instead of overwritten.

Studio `[P]` configures the optional biography plugin and runs its complete
plan/insert/review workflow in the current terminal. Biography settings and
artifacts belong to the active book; installing MathBook does not impose a
particular TeX environment or biography format.

For CI or a health check, advance automatic work to the next decision without opening a menu:

```powershell
uv run mathbook studio --repo <book> --once
```

## Encoding

Use UTF-8 PowerShell and Python files. For older Windows shells, start a UTF-8
session before invoking scripts:

```powershell
chcp 65001
```

The repository's `.bat` launchers remain ASCII-only; non-ASCII instructions
belong in PowerShell, Python, Markdown, or JSON files written explicitly as
UTF-8.
