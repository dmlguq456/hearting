# Paper Architecture Figures: Layout Guidance Only

Policy source of truth: the delivered figure-style preferences (§B0 when present; otherwise find the current figure-style rule with `mem recall` — its changelog carries the dated decision).

Paper architecture diagrams in the user's established deck style exceed the reliable craft boundary of LLM-generated visuals. The design units do not produce the final diagram. They provide only:

- **Composition and layout guidance:** block list with labels, role colors, positions, flow, hierarchy, and emphasis; output as a Markdown sketch or wireframe-grade SVG.
- **Reference pointers:** asset-library locations and macro style follow the delivered figure-style preferences (§B0); do not restate library paths here.
- **A user-completion path:** duplicate slide shapes in PPTX, then replace labels and colors.

This applies only to paper architecture figures. UI, web apps, slide HTML, icons, and Mermaid or Excalidraw diagrams may be completed by the LLM through the normal visual-verification loop.
