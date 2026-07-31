# Ai Smart Pasture - Project Instructions

This project runs on a **multi-agent orchestration model** defined in [`.agents/`](.agents/).

## Load order

1. Read [`.agents/AGENTS.md`](.agents/AGENTS.md) - the master orchestration document. It defines the agent roster, model assignments, workflows, and rules. Follow it for ANY task in this repository.
2. Project vision and requirements: [`.agents/project/vision.md`](.agents/project/vision.md)
3. Architecture and module map: [`.agents/project/architecture.md`](.agents/project/architecture.md)

## Non-negotiable rules

- **Model policy**: All agents run ONLY on free OpenCode Zen models (`opencode/*-free`, `opencode/big-pickle`). Never use paid Zen models. See [`.agents/models/zen-free-catalog.md`](.agents/models/zen-free-catalog.md).
- **Deliverable**: HTML-first web application (no build step required to run). Works by opening `index.html` or serving the folder statically.
- **Product**: Smart Ranch (스마트 목장) management platform - dashboard, per-animal care, smart farm control, carbon footprint / energy / reduction analytics.
- When in doubt about workflow, consult `.agents/AGENTS.md` before acting.
