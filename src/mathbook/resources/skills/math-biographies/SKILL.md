---
name: math-biographies
description: When the optional biography module is enabled, plan and insert sourced mathematician biographies into relevant chapters using project-configured count, length, format, placement, and whole-book de-duplication. This skill handles structured biography inserts only. Stories, anecdotes, quotations, and illustrations follow their own project settings and workflows.
---

# Math Biographies

This capability runs only when the project has enabled the biography module and requested at least one biography. Read the project biography settings, reader contract, outline, chapter files, existing plan, and existing ledger before acting.

This skill is limited to structured mathematician biography inserts. It does not enable, plan, or generate chapter stories, historical anecdotes, quotations, portraits, or other illustrations. Follow the separate project-start choices and workflows for those features. Do not add them as a substitute for a biography or to meet the biography count.

Plan the complete set of people in `blueprint/biography-plan.json` before editing any chapter. Select only people with a specific mathematical relationship to their assigned chapter. A name occurrence alone is insufficient. Use stable lower-case hyphenated person IDs and never repeat a person within the book.

Choose a person only when the connection helps explain the mathematics, its history, or the reader's understanding of the chapter. Do not fill a quota with a weak connection. Respect the configured target count and length, but never invent a person, event, quotation, or source to satisfy them. If the requested count cannot be responsibly supported, identify the evidence or relevance gap and leave the plan for correction instead of proceeding with fabricated material.

Respect the project's count, length unit/range, LaTeX environment, title template, and placement rules. Add `% MATHBOOK_BIOGRAPHY: person-id` immediately before each inserted block. Keep biographies outside exercises and never split a definition, theorem, proof, or worked calculation.

Every historical claim needs a factual source. Prefer primary sources or reliable scholarly and institutional references. Record enough detail to find the source and verify the claim, such as the exact work or page, stable URL, archive record, or source unit ID and location. Never invent citations or present uncertain dates, attributions, or anecdotes as facts. If a claim cannot be verified, remove or qualify it and record the gap.

Reconcile existing marked and unmarked biography blocks before editing. Preserve valid existing material, avoid duplicates across chapters, and do not change a person's assignment during insertion unless the plan is revised and revalidated.

After insertion, write `logs/biography-ledger.json`, bind `plan_sha256` to the current plan bytes, and record each person's ID, chapter, artifact, inserted status, sources, and measured length. Run deterministic checks. Leave any configured human gate for a human to approve.

Use this plan shape:

```json
{
  "version": 1,
  "settings": {
    "target_count": 4,
    "min_length": 180,
    "max_length": 320,
    "length_unit": "characters",
    "format": {
      "environment": "project-environment",
      "title_template": "project-defined template"
    },
    "placement_rules": "project-defined rules"
  },
  "people": [
    {
      "person_id": "stable-person-id",
      "name": "display name",
      "aliases": ["optional alternate name"],
      "chapter": "04",
      "placement": "after-section:4.2",
      "relevance": "specific mathematical relationship to this chapter",
      "sources": ["factual source identifier and location"],
      "status": "planned"
    }
  ]
}
```

Use this ledger shape after every planned block is present:

```json
{
  "version": 1,
  "plan_sha256": "sha256 of the exact biography-plan.json bytes",
  "entries": [
    {
      "person_id": "stable-person-id",
      "chapter": "04",
      "artifact": "chapters/04-draft.tex",
      "status": "inserted",
      "sources": ["factual source identifier and location"],
      "measured_length": 240
    }
  ]
}
```

Measure only the biography body, excluding its title and TeX commands. The deterministic checker recalculates this value using the configured unit.

The bundled `references/heine-renwu-example.tex` shows one user-supplied Chinese format. It is a reference only and must not become the default for unrelated projects.
