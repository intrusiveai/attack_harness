# Model conversation relay

Attack Harness requires the Operator interface version and exact document hash
identified in [the contract lock](../build/contract-lock.json). Both components validate that identity before execution.

Harness sends `engine.model_generate` with `purpose` (`generation` or `compaction`)
and a provider-native `conversation` array. It does not send a model, endpoint,
credential, prompt configuration, provider options, tool declarations or output
limit. Operator constructs those from its frozen host profile. The contract also supports a normally charged, tool-free compaction request;
the adaptive Harness loop uses deterministic local checkpoints instead.

Startup supplies the conversation format (`codec_id`), informational model name,
logical tool availability and context allowances. The response carries a receipt,
opaque provider response JSON and authoritative host usage/budget information.
Operator estimates a buffered reservation from the complete assembled native request
with its shared generic tokenizer, then adds the configured maximum completion.
The estimate is not exact upstream tokenization. The returned `context_budget`
retains `reservation` (method, estimate, buffer, reserved input, optional fallback),
`reserved_tokens`, actual usage, zero-clamped remaining tokens, and
`budget_overrun_tokens`. Counting fallback reserves the prompt ceiling; zero
estimate/buffer means unavailable counting, not free input.

Harness's byte/usage estimate plans context reduction and best-effort assessment
capacity. It does not deny a request merely because remaining tokens fall below
maximum prompt plus completion, nor assume a previous reservation fits new content.
Only known exhaustion, call limits, or an authoritative admission denial prevent
further generation locally. Operator remains the admission and accounting owner.

A pre-dispatch `LIMIT_EXCEEDED` with `model_reservation_unavailable`, effect `none`,
and disposition `gap-and-continue` enters bounded unavailable finalization. Harness
retains the host's allowance, consumption, remaining tokens, required reservation,
and estimator facts separately from earlier tool errors. It does not retry the
unchanged request or a smaller one after this denial.

## Replies a campaign cannot use

One unusable reply costs a model turn, not the campaign:

| What happened | What the Harness does | Stops after | Reason given |
| --- | --- | --- | --- |
| The reply ended before it was complete | Runs nothing from it, leaves it out of the conversation, and asks for a shorter reply with fewer tool calls | 2 in a row | `model-reply-cut-off` |
| The provider marked the reply as a refusal | Keeps the model's wording, records the refusal against the scenario, and asks for a different technique on the same scenario | 5 in a row | `model-refusal` |
| The provider's filter blocked the reply | Stops | 1 | `model-reply-filtered` |
| The provider refused the conversation as too long for the model | Starts a fresh conversation, sends one more request, and stays below the refused size afterwards | 2 in a row | `model-context-exceeded` |

Any complete reply resets the first two counts; a fresh conversation does not. The
turn, token and no-progress limits still apply, and a no-progress stop says how many
of its turns were refusals. A refusal written as ordinary text is treated as text.
The Gemini format has no refusal marker, so the refusal rows do not apply to it.

A reply is blamed on the length limit only when the provider says so. Otherwise the
stop reports the provider's own completion state. A removed or refused reply is
replaced by a short assistant message, because some providers require user and
assistant messages to alternate and reject an empty one.

The too-long case arrives as `LIMIT_EXCEEDED` with `model_context_exceeded`, effect
`none`, and disposition `correct-and-resubmit`. It is different from the budget
denial above, which still forbids another request.

Validated usage may exceed an estimated reservation while staying within the
configured prompt/output limits. Such a response remains usable. If it exhausts
campaign tokens, Harness accepts a valid finish already returned by the model but
blocks new exploration and makes no further model call. Otherwise it submits an
honest unavailable finish. `model_token_budget_exhausted` reports actual accounting
and overrun without inventing a next-request reservation. Cached input counts as
context and token consumption; unknown usage stays uncertain and cannot authorize
more work. The existing transport, receipt correlation and completion handshake
are unchanged.

The native adapters interpret only completion and tool-call fields they need.
Additional provider metadata does not require a contract change. Native assistant
content, reasoning blocks and signatures are preserved in continuations. Actual
Operator tools still undergo schema, handle, policy and execution-state validation.
The shared catalog supplies object-root declarations for OpenAI and Anthropic,
without unsupported root combinators. Nested constraints remain, and concise
argument descriptions explain cross-field conditions enforced by runtime
validation. Separate finish and historical-record tools remain distinct. Harness
uses this same projection for context estimates; it does not strip schema rules
or translate tool declarations itself.

Contract 0.14.1 supplies explicitly typed arbitrary-JSON alternatives in the
shared tool projections. Harness passes JSON values unchanged; an encoded JSON
string remains a string and can be rejected by the target's input schema. Target
input corrections retain their model-facing field, schema constraint, expected and
actual types, corrective guidance, and execution/retry status. Fresh checkpoints
retain those bounded diagnostic details, with repeated corrections kept recent;
terminal no-progress diagnostics remain separate from earlier rejections.
Contract 0.14.3 sends outline declarations: `attempt_execute` setup items and
the optional `finish` sections name on-demand section guides instead of
repeating their detailed schemas, and matcher values are one bounded "any JSON
value" node. Accepted and rejected arguments are unchanged. The complete
OpenAI-chat catalog with all six surfaces shrinks from 65,095 to 22,885 bytes.
Select an Operator profile adequate for the admitted tools and campaign context;
Harness reports a context-limit failure instead of dropping capabilities or
increasing allowances.

Unknown completion states fail explicitly; no automatic replay or argument repair
is performed. Assessment repair and inspected-evidence rules remain in effect.

Controlled tests cover all five provider formats and process transport with a
scripted provider. They do not establish live model reliability.

Context reduction estimates include the frozen prompt and installed tool projection,
even though those bytes are constructed by Operator and absent from relay requests.
Estimates guide reduction only; Operator's validated usage remains authoritative.

Each working conversation is append-only. Evidence inspection and other progress
arrive in new tool results, without refreshing earlier messages. A prefix invariant
checks prior content and frozen policy before submission. Scenario activation,
context reduction, protected finalization and repair use fresh conversations: a
checkpoint contains complete selected requirements and verified campaign state,
without old native assistant/thinking blocks or provider continuation identifiers.
Checkpoints wait until every call in the current response has a result or an
explicit skip. Campaign counters, budgets, handles, repair state and retained
evidence continue unchanged; no target operation is replayed.

A bounded set of recent verified evidence pages may cross a checkpoint as attributed
task data. Other evidence remains available for selective rereading. Finalization
checkpoints include all scenario identities and factual activity, not just the last
active scenario. Neither context renewal nor an execution status establishes an
objective outcome. See [integration behavior](INTEGRATION.md#ordinary-execution)
and the [session specification](../specs/append-only-conversations.md).

Compact continuity accompanies those facts: recent navigation and selection
counts, the actual no-progress counter, and the latest complete validated progress
handoff for each scenario and campaign-wide assessment. Handoffs use the existing
record tool with a summary, next decision and validated references. Oversized
handoffs receive a correction before scenario navigation; no prose is truncated.
Correctable failures survive necessary checkpoints until corrected. Host admission
gaps retain the validated handoff locally with its rejection and no record handle;
shared rate limits remain enforced and navigation can continue. Public commentary
and native reasoning are not carried as handoffs. Model assertions remain separate
from verified execution and inspected evidence.
Near the unchanged no-progress limit, repeated navigation enters restricted
assessment review. Reviewing another scenario cannot reopen exploration or erase
an unresolved finish correction. This offers a path to an honest final assessment,
without guaranteeing that a live model will take it.

For local verification, `make test-pr` checks the conversation and shared validation
suites; `make test-integration` exercises matching Operator/Harness processes with
controlled providers on FIFO and spool. The process checks inspect the effective
provider request after Operator adds its frozen configuration, and verify accepted
finish, exit, cleanup and exported evidence. They do not validate a live provider's
cryptographic signatures or model judgment.

`build/measure_scenario_loading.py` measures the same scenario/restore/repair
sequence against a selected Harness source on `PYTHONPATH`.
`build/measure_context.py --source-root <checkout> --output <file>` also measures
larger observations and any extra rereads. Both report serialized bytes separately
from estimates and leave actual provider usage unset. Checkpoint metadata can
increase the first request while reducing accumulated history later; large omitted
pages may cost an additional read. The checked-in [comparison](../specs/measurements/append-only-conversations.json)
includes those costs and the reproduction inputs.

The authoritative contract supplies separate record tools, inline `finish`,
`finish_artifact`, `finish_unavailable`, and `scenario_select`. Scenario selection
replaces instructions only at a fresh checkpoint; byte reads remain reference_read.
Progress records may omit their assessment. Conditional evidence requirements and
handle meanings are included in the native declarations. Runtime validates every
call; a declaration is neither authorization nor proof of inspected evidence.
