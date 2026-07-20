# MathBook Product Contract

- This repository is an ElegantBook TeX project.
- Keep `book.tex` on `elegantbook.cls` and load `preamble.tex`.
- Write publication prose directly in TeX, one chapter per file under `chapters/`.
- Wire chapter files into `book.tex` only after the relevant human outline gate is approved.
- Use repaired/canonical KB units for source-backed claims; never draft from raw OCR.
- For each mathematical figure, explicitly choose source-reuse, annotated-source, or redraw. Prefer a suitable provided/licensed source illustration and record provenance; use TikZ only when the source is missing, illegible, or pedagogically insufficient.
- Hash-review every publication figure. Keep redrawn TikZ figures as standalone-reviewed fragments under `figures/`.
- Do not approve human gates from an automated role run.
- This is a generated private book workspace, intentionally not a Git repository. Do not run Git commands and do not create, modify, or depend on `.git`; validate work with direct file reads and the MathBook checks instead.
