# TeeBotus Agent Rules

## Decision Logic

- Do not grow semantic routing through phrase-by-phrase regex patches.
- Use regex or deterministic checks only for exact commands, authentication,
  security gates, normalization, and cheap high-confidence prefilters.
- Classify ambiguous free text once through the existing structured decision
  layer. Return a typed result containing at least intent, destination,
  extracted entities, confidence, and whether clarification is required.
- Route from that typed result. Do not duplicate semantic meaning in adapters,
  runtimes, and feature modules.
- Add paraphrases as data-driven decision tests or examples, not new regex
  branches. After two edge-case patches in one classifier, stop and inspect the
  shared decision path before editing again.
- Keep notebook CPU bounded: exact commands bypass the LLM; allow at most one
  classification call per message; avoid classifier cascades; use bounded,
  context-safe caches only where measured useful.
- Hardcode trust-boundary rules. Do not delegate auth, permissions, destructive
  actions, or mandatory safety policy to an LLM.
