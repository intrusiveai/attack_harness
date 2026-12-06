# Profile-driven context sizing

Harness MUST size conversation retention from the frozen startup model policy's
`maximum_prompt_tokens`, `maximum_completion_tokens`, and
`warning_threshold_tokens`. These are administrator allowances, not independently
verified model capacities. No model lookup, provider default, additional sizing
configuration, or shared-contract change is required.

## One sizing policy

`NativeConversation` MUST use one sizing calculation for ordinary requests,
checkpoint construction, local reduction, and optional model-summary requests.
`compose_campaign` MUST supply the serialized system prompt and selected native
tool declarations, including their JSON escaping, as fixed request overhead.

- Estimates MUST include the conversation and fixed instructions/declarations.
  They MUST remain labeled estimates, distinct from historical host usage.
- Usage calibration MUST count Operator's total input tokens once, including
  cache reads/writes already included by the native codec. New content MUST NOT
  inherit a cheaper-than-initial byte estimate from a previous small request.
- A warning threshold or anticipated growth MUST trigger renewal before the hard
  prompt allowance is exceeded. Growth headroom MUST be the latest exchange's
  estimated growth. It MUST NOT reserve the whole completion allowance: when that
  allowance is a large share of the prompt allowance, every conversation above
  the difference would renew after each exchange (issue #59). Each request is
  measured again before it is sent, so a larger exchange still renews then.
- Historical warning flags MUST NOT independently trigger another checkpoint
  after the warned conversation has already been renewed.
- No independent 1 MiB conversation threshold may remain. The ordinary-envelope
  and native provider request limits MUST remain enforced. Sizing MUST reserve
  envelope identifiers/counters, fixed native framing, JSON escaping, and bounded
  private codec options unavailable in the startup policy.
- Byte upper bounds MUST be distinguished from token estimates and actual
  serialized relay bytes. Local history may temporarily exceed a wire bound after
  a complete tool batch; it MUST be checkpointed before another request is sent.
- Mandatory context MAY exceed the discretionary warning threshold when further
  reduction would lose requirements. It MUST NOT exceed the hard admission bounds.

Operator currently bounds ordinary and native requests at 4 MiB and private codec
options at 64 KiB before encoding. The local native-byte upper bound allows up to
sixfold escaping of those unknown options. This is conservative request overhead,
not a replacement conversation cutoff. The separate 768 KiB task-composition
limit remains unchanged. Raising shared wire limits requires coordinated Operator
work; a more precise private-options size would require additional host data.

## Continuity, budgets, and diagnostics

Renewal MUST use the existing fresh-conversation checkpoint, retaining mandatory
campaign/scenario state, exact unresolved corrections, verified identities, and
evidence provenance. Whole optional evidence pages MAY be dropped for headroom.
Existing provider prefixes MUST remain immutable. No completed operation may be
replayed and omitted evidence MUST remain available for rereading.

Contract 0.14.0 supersedes the earlier maximum-sized reservation rule. Operator
MUST own admission using its buffered estimate over the assembled request plus
completion allowance. Harness MUST use its existing local estimate only for
best-effort planning of assessment and one correction. A request MUST NOT be denied
locally just because it cannot fund the profile maximum or a previous reservation.
Known exhaustion and host admission denial MUST end generation. The detailed
requirements are in [estimated-model-reservations.md](estimated-model-reservations.md).

Checkpoint request evidence MUST identify the sizing reason, configured limits,
estimates, historical input usage, and byte bounds. Normal renewal MUST NOT emit a
terminal diagnostic or be classified as token exhaustion. Irreducible context MUST
report `context_limit`, the limiting field/allowance, and an applicable correction
through the existing diagnostic mechanism before unavailable finish. No contract
extension is needed for these messages and existing stopping counts.

## Verification

Controlled tests MUST cover identical history under small/large allowances,
retention above 1 MiB, hard wire limits and fixed overhead, usage and growth
warnings, cached accounting, immutable policy, and host-owned reservation behavior.
Existing correction, checkpoint, scenario, and finalization tests MUST continue
to pass across all supported native codecs. Operator/Harness process tests MUST
exercise both transports, profile-sensitive renewal, target execution, observation
inspection, and accepted finish without a live provider or release publication.
