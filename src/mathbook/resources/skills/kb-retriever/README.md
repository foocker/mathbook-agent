# MathBook KB Retriever

A local retrieval and provenance skill for MathBook planning, drafting, and review. It finds verifiable evidence in project source units and preserves stable citations.

## Data

Indexes live at `sources/kb/*.units.jsonl`, with one JSON unit per line. Common fields include `id`, `source_file`, `source_stage`, `page`, `heading`, `text`, and `anchors.line_start/line_end`. Treat unit IDs as opaque strings and cite them exactly.

Supported prose sources are repaired Markdown, canonical Markdown, and native Markdown or TeX. PDFs must pass through the MathBook OCR and repair workflow. Raw OCR, original PDFs, and web snippets are not direct citations for book content.

## Retrieval

1. Follow the project configuration, source plan, and current chapter blueprint.
2. Check unit IDs explicitly referenced by the blueprint or claim ledger.
3. Search remaining units using the chapter goal, headings, and relevant terminology.
4. Verify each claim against the unit text and retain its file, page, or line anchor.
5. Report missing evidence without claiming that an unlocated fact is absent from the source.

Excel is unsupported. The skill does not expand the local source set through web search by default. See [SKILL.md](./SKILL.md) for the full contract.

## Files

- `SKILL.md` — agent contract
- `references/pdf_reading.md` — MathBook PDF source and verification boundaries
- `scripts/convert_pdf_to_images.py` — helper for rendering PDF pages as images

Adapted from [garden-skills kb-retriever](https://github.com/ConardLi/garden-skills/tree/main/skills/kb-retriever), which is distributed under the MIT License.
