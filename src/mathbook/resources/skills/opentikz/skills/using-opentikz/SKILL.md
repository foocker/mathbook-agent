---
name: using-opentikz
description: Use for creating, refining, compiling, and visually checking simple or complex academic TikZ figures. Plan a complete composition before coding and verify the final-size preview before delivery.
---

# OpenTikZ core figure authoring

Use this skill when a MathBook task requests a precise mathematical diagram or a structured explanatory figure. The goal is a polished, editable figure that communicates the intended idea clearly at book size. Aim to complete the work in one authoring pass by resolving the structure, layout, labels, and visual hierarchy before writing TikZ, then compile and inspect the result before delivery.

## Work in the book project

- Follow the figure request's exact output paths and preserve the distinction between a book-compatible TikZ fragment and its standalone preview wrapper.
- Read the request, the shared book contract, and the supplied preamble. Use the source context already attached to the request. Do not add an unrelated icon collection, template, asset, or dependency.
- Keep the requested mathematics, labels, data, and terminology exact. Never invent a formula, relation, value, source claim, or geometric property.
- Do not pause for routine design choices. Choose a restrained, readable default and proceed. Ask only when the request leaves the figure's mathematical identity genuinely ambiguous and the supplied source cannot resolve it.

## Design before coding

First identify the figure's single main message and the evidence needed to express it. Then choose the right visual form. Use coordinate plots for quantitative relations, geometric constructions for spatial facts, graphs or arrows for mappings and dependencies, aligned panels for comparisons, and layered diagrams for processes or systems.

For a complex figure, settle these items before writing TikZ:

1. **Page footprint.** Choose portrait, landscape, or a two-panel composition to match the book column and the amount of content. Leave room for titles, labels, annotations, and a safe outer margin.
2. **Hierarchy.** Establish a clear focal object, a secondary structure, and supporting labels. Highlight only the relationship the reader should notice first.
3. **Spatial plan.** Set a coordinate grid or named layout anchors. Align related elements and reserve label areas before connecting nodes. Use repeated styles and loops for repeated objects.
4. **Connection plan.** Decide the direction of reading and route arrows or curves consistently. Put connectors behind nodes, minimize crossings, and use bridges or explicit labels where a crossing cannot be avoided.
5. **Visual language.** Assign each color and line style one meaning. Use a small color-blind-friendly palette, restrained fills, consistent stroke weights, and a clear text hierarchy. Check that the figure remains understandable in grayscale.
6. **Mathematical fidelity.** Verify axes, orientation, scale, incidence, arrow direction, labels, and special cases against the request and source context.

Simple figures need only the choices relevant to them. Do not add panels, legends, or decoration without a reader-facing purpose.

## TikZ construction

- Keep the source editable and structured. Define reusable TikZ styles and named dimensions near the top. Give meaningful nodes and coordinates semantic names.
- Use relative positioning for block diagrams and a deliberate coordinate system for plots or geometry. Use `\foreach` for repeated structures when that makes their relationships clearer.
- Separate background group regions, connectors, primary objects, and annotations into a readable order. Keep paths behind labels and nodes when possible.
- Use the book's available packages and font setup. Include only the TikZ libraries actually needed. Do not force a font that differs from the book or makes the standalone wrapper fail.
- Use color names from `reference/color-palettes/color-palettes.md`. See `reference/layout/layout.md` for spacing and alignment, and `reference/annotations/annotations.md` for callouts, braces, and labels.
- Avoid excessive shadows, gradients, pseudo-3D effects, decorative icons, tiny labels, and arbitrary line crossings. Prefer one consistent visual system over local flourishes.

## Render, inspect, and repair before delivery

Compilation catches syntax errors, but it does not establish visual quality. Before completing the task:

1. Compile the standalone preview wrapper with the configured LaTeX toolchain. Use XeLaTeX when the labels require CJK fonts.
2. Render a page-sized preview to PNG with `pdftoppm` or an available equivalent. Keep the preview temporary unless the task asks for a permanent preview file.
3. Inspect the rendered image with the host image-viewing tool at both normal size and the intended book scale.
4. Check for clipping, collisions, cramped labels, ambiguous arrows, inconsistent alignment, weak contrast, oversized empty areas, and text that becomes unreadable when placed in the book.
5. Correct every visible defect and recompile and inspect the changed preview. Do not stop after a successful compile or claim a visual inspection that did not happen.

Deliver only the requested figure source and wrapper. Do not write a figure-review record in the authoring stage. Preserve the existing source-hash review workflow for later approval.
