# OpenTikZ core visual guide

This guide supports the bundled figure-authoring skill. It focuses on drawing decisions that improve clarity, mathematical fidelity, and readability in a printed book.

## Lead with meaning

- Give each figure one principal message. Make the most important relation visually prominent and keep supporting details subordinate.
- Choose a representation that fits the content. Use axes for quantitative relationships, geometric constructions for spatial relationships, directed graphs for mappings or dependencies, and panels for comparisons or multi-step explanations.
- Preserve mathematical truth. A visual simplification must not change incidence, direction, scale, ordering, or logical implication.

## Compose for the page

- Set the available width and aspect ratio before positioning content. Reserve space for labels, annotations, legends, and the outer margin.
- Use a small coordinate grid for complex compositions. Align related objects and distribute repeated elements evenly.
- Group related content with spacing or a restrained background region. Leave visible separation between groups.
- Place connectors behind foreground content and route them consistently. Minimize crossings and distinguish unavoidable crossings clearly.
- Use panels when one canvas becomes too dense. Keep panel proportions, title placement, and reading direction consistent.
- Do not solve crowding by shrinking all text. Reflow, simplify, widen, or split the composition while preserving its meaning.

## Keep a coherent visual system

- Reuse a small set of line widths, node shapes, corner treatments, and label styles.
- Assign color by role rather than decorating each object independently. Use a color-blind-friendly palette and confirm that line patterns, labels, or shapes still distinguish categories in grayscale.
- Keep mathematical notation in TeX text. Ensure labels do not touch node borders or overlap curves, axes, arrows, or one another.
- Prefer flat, restrained fills. Use shadows, gradients, icons, and three-dimensional effects only when they clarify structure.

## Match the drawing method to the content

- **Plots** use explicit axes, ticks, units, and scale. Place data points and curves from the stated values. Use marks or line styles as well as color to distinguish series.
- **Geometric figures** use named points and consistent coordinates. Check the claimed parallelism, perpendicularity, incidence, orientation, and angle marks.
- **Graphs and mappings** use a consistent edge direction and clear arrowheads. Label important relations close to their paths and avoid routing through nodes.
- **Processes and systems** use aligned stages, repeated node styles, and a stable reading direction. Group loops and branches so that the path is easy to follow.
- **Composite explanations** separate the main construction from derivations, insets, or annotations. Mark a correspondence between panels when the reader must compare them.

## Final-size check

Inspect the rendered preview at the size it will occupy in the book. Check all labels, stroke visibility, arrow direction, line crossings, clipping, whitespace, and color contrast. If an element is hard to read at page size, change the composition instead of trusting the full-screen preview.
