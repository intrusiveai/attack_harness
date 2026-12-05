# Typed JSON tool inputs and correction continuity

The 0.14.1 adoption MUST consume all shared tool projections without locally
rewriting JSON alternatives or bounds. JSON strings MUST remain strings; Harness
MUST NOT decode or coerce them to satisfy target input requirements. Immediate
feedback and fresh conversation checkpoints MUST retain the producer's bounded
field path, constraint, type facts, correction, and execution/retry status.
Repeated diagnostics SHOULD remain recent within the existing bounded correction
history. Terminal no-progress facts MUST remain separate from the preceding
rejections; neither retry limits nor target permissions change.

Controlled process verification MUST reject encoded object strings, accept a
corrected native object, inspect its evidence, and finish without target replay.
Shared projection checks MUST cover every supported codec. This establishes
plumbing and validation, not live serving-parser reliability.
