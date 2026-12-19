# Estimated model reservations

Harness MUST adopt the exact Operator-owned 0.14.1 interface approved in
`build/contract-lock.json`, its Python implementation, and shared reservation
fixtures. CI provenance MUST select that implementation without making source
commit equality a runtime compatibility requirement. Older interfaces MUST fail
the existing version/digest check before execution.

## Admission and planning

- Operator MUST remain the sole owner of request admission and settlement. Harness
  MUST NOT add a tokenizer, counting service, counting configuration, or independent
  authoritative reservation calculation.
- `NativeConversation.model_reservation` MUST be advisory: the existing complete
  request byte/usage estimate capped at prompt allowance, plus completion allowance.
  A previous reservation or usage count MUST NOT guarantee the next request's cost.
- Before exploration or optional model-based compaction, Harness MUST plan for the
  next request plus assessment and one correction. Fewer than three planning costs
  or calls MUST enter sticky restricted finalization. This is best effort, not a
  guaranteed allocation. Finalization MUST NOT preserve another two-request floor.
- `can_fund_model` MUST permit host admission while positive tokens/calls remain
  and no host denial has occurred, even below the profile maximum or local estimate.
- Context sizing, immutable native prefixes, scenario checkpoints, repair state,
  evidence integrity, deadlines and other counters MUST remain enforced.

## Host response handling

- Shared validation MUST accept valid actual usage above estimated reservation,
  preserving independent prompt/output limits. Harness MUST retain reservation
  method, input estimate, buffer, reserved input and fallback reason separately
  from actual usage. Cached input MUST NOT be discounted or counted twice.
- Fallback estimate/buffer zero MUST mean counting unavailable, not free input.
  Unknown usage MUST remain uncertain and MUST NOT permit more effects.
- At zero remaining tokens, Harness MUST block new target exploration. It MAY
  accept a valid finish in the already-returned response; it MUST NOT generate
  again to construct or repair one. Otherwise it MUST finish unavailable honestly.
- The `model_token_budget_exhausted` diagnostic MUST retain actual remaining and
  overrun facts, plus total/consumed when available. It MUST NOT invent an estimate
  for a request that was never submitted to Operator.
- An authoritative model `LIMIT_EXCEEDED` with reason
  `model_reservation_unavailable`, effect `none`, and `gap-and-continue` MUST
  settle the local response phase and enter bounded finalization. No unchanged
  or reduced model retry is permitted after denial. `model_context_exceeded` is a
  different fault: it MUST permit one request in a fresh conversation (see
  [model relay](../docs/MODEL_RELAY.md#replies-a-campaign-cannot-use)). Other errors
  MUST retain their existing fail-closed behavior.
- Denial diagnostics MUST retain the host's exact budget and estimator facts.
  Earlier tool errors and unresolved assessment repair MUST remain separate history.
  Harness MUST NOT replace the denial with local estimates or unrelated counters.
- Model operation correlation, duplicate protection and the completion handshake
  MUST remain intact. No target replay or fabricated assessment is permitted.

## Verification and documentation

Shared vectors and controlled conversation tests MUST cover smaller affordable
requests under a large profile, above/below-estimate settlement, fallback, cached
usage, overrun/exact exhaustion, denial without retry, and correction history.
Matching real Operator/Harness processes MUST exercise execution, observation
inspection, accepted finish, exit zero, cleanup and exported accounting through
FIFO and spool. Host denial MUST preserve its numeric facts in inspection/report/
export. An unavailable assessment MUST remain unsuccessful despite exit zero.
Integration, model relay and context-sizing documentation MUST describe these
semantics and supersede fixed maximum-reservation guarantees. Controlled tests
MUST NOT be presented as live-provider qualification; publication is separate.
