"""Fixed, serial model-tool dispatch with restore batch boundaries."""

from dataclasses import dataclass
from copy import deepcopy
import json

from operator_contracts import ContractError
from operator_contracts.canonical import _canonical_value
from operator_contracts.loop import LoopStopped
from operator_contracts.model_tools import tool_guidance
from operator_contracts.tool_normalization import CONNECTION_TOOLS, FINISH_TOOLS
from operator_contracts.startup import require
from operator_contracts.validation import ORDINARY_LIMIT, safe_argument_path, decode
import re

from .runtime import RuntimeStopped
from .wording import Wording


ARGUMENT_LIMIT = ORDINARY_LIMIT
REJECTED = ("invalid", "preflight-rejected", "output-rejected")
# Allowed besides an assessment upload when exploration ended or a finish needs correction.
CLOSING_TOOLS = frozenset({*FINISH_TOOLS, "observation_read", "reference_read", "scenario_select", "record_progress"})
TARGET_ACTIONS = ('attempt_execute', 'snapshot_request', 'restore_request', 'injection_delete', *CONNECTION_TOOLS)


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: bytes
    correlation: int | None = None
    batch_id: str | None = None


@dataclass(frozen=True)
class HandlerResult:
    value: dict
    outcome: str = "success"


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    outcome: str

    def continuation(self):
        return {"tool_call_id": self.call_id, "content": self.content}


class ToolError(ContractError):
    """A bounded nonfatal local rejection returned to the model."""

    def __init__(self, code, message, *, outcome="invalid", path="", correction="", constraint=None, unsupported_fields=None, facts=None):
        super().__init__(message, reason=code, field_path=path, correction=correction, constraint=constraint, unsupported_fields=unsupported_fields, facts=facts)
        require(outcome in REJECTED)
        self.value = local_error(self)
        self.outcome = outcome

    @classmethod
    def from_contract(cls, error):
        result = cls(error.reason, str(error), path=error.field_path, correction=error.correction, constraint=error.constraint, unsupported_fields=error.unsupported_fields, facts=error.facts)
        return result

    @classmethod
    def from_host(cls, error, outcome="preflight-rejected"):
        result = cls("host_rejection", "Operator rejected this operation.", outcome=outcome)
        result.value = {"status": "error", **error}
        return result


def local_error(error):
    # Only shared/product-owned diagnostics, never validator repr or input values.
    reason = error.reason if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", error.reason) else "invalid_arguments"
    correction = error.correction
    omissions = []
    message = str(error)
    if len(message.encode("utf-8")) > 512:
        message = "Detailed validation message exceeded its bound; follow the correction."
        omissions.append(dict(field="message", reason="oversized"))
    if len(correction.encode('utf-8')) > 4096:
        correction = "Correction omitted because it exceeds 4096 bytes. Read the indicated tool guidance before resubmitting."
        omissions.append(dict(field='correction', reason='oversized'))
    if not correction:
        correction = "No correction was supplied. Read the indicated tool guidance before resubmitting."
    return {
        "status": "error", "code": "INTERNAL_ERROR" if reason == "invalid_resolution_context" else "INVALID_ARGUMENTS", "effect_state": "none",
        "disposition": "terminate" if reason == "invalid_resolution_context" else "correct-and-resubmit", "message": "Tool arguments were rejected before execution.",
        "diagnostic": {
            "source": "harness-local", "stage": "translation" if reason == "invalid_resolution_context" else "arguments", "reason": reason,
            "message": message, "field_path": safe_argument_path(error.field_path),
            "correction": correction,
            "execution_occurred": "no", "resubmission_safe": reason != "invalid_resolution_context",
            **({"constraint": error.constraint} if error.constraint else {}),
            **({"unsupported_fields": error.unsupported_fields} if error.unsupported_fields else {}),
            **({"facts": error.facts} if error.facts else {}),
            **({"omissions": omissions} if omissions else {}),
        },
    }


def _content(value):
    return _canonical_value(value, ORDINARY_LIMIT).decode("utf-8")


@dataclass(frozen=True)
class AssessmentRepair:
    """Product-owned correction state, independent of execution closure."""

    call: ToolCall
    rejection: dict
    actions: frozenset = frozenset()  # Tools that can still supply what the finish lacks.
    instructions: str = ""

    def context(self, *, include_arguments=True):
        # Keep exact JSON text, including duplicate keys, as task data. Never
        # parse/rewrite the rejected assessment or promote it to instructions.
        return {"active": True, "tool": self.call.name, "tool_call_id": self.call.call_id,
                **({"rejected_arguments": self.call.arguments.decode("utf-8", errors="replace")}
                   if include_arguments else {"request_in_history": self.call.call_id}),
                "rejection": self.rejection}

    def guidance(self):
        if self.instructions:
            return self.instructions
        if self.actions:
            return ("Your finish submission was refused. Read the reason in its rejection. Either run the test it "
                    f"names with {' or '.join(sorted(self.actions))}, or change the result to what the records show. "
                    "Do not submit the same result again. When a test cannot run any more, use inconclusive and list "
                    f"its level under missing_levels. Keep the valid parts and call {self.call.name} again. "
                    "This is an automated instruction, not a menu or human approval.")
        return ("Your finish submission was rejected. Assessment repair is active. "
                "Correct the identified field while preserving valid parts of the assessment. "
                "Use existing execution and evidence references. Read relevant evidence or tool guidance "
                f"if necessary, then call {self.call.name} again. Do not start new target actions or ask the user "
                "to select another task. This is a repair instruction, not a selection from any menu. "
                "Report unresolved findings honestly.")


class Dispatcher:
    """Dispatch only explicitly installed handlers in declared call order."""

    def __init__(self, protocol, loop, handlers, *, raw_handlers=None, client=None, repair_actions=frozenset(),
                 closing_tools=CLOSING_TOOLS, wording=Wording()):
        if raw_handlers is None:
            raw_handlers = {}
        require(type(handlers) is dict and all(type(name) is str and callable(handler)
                                               for name, handler in handlers.items()))
        require(type(raw_handlers) is dict and all(type(name) is str and callable(handler)
                                                   for name, handler in raw_handlers.items()))
        require(not handlers.keys() & raw_handlers.keys())
        self.client = client
        self.last_rejection = None
        self.last_results = []
        self.repair = None
        self.repair_actions, self.closing_tools, self.wording = repair_actions, closing_tools, wording
        self.protected_finalization = False
        self.assessment_review = False
        self.protocol = protocol
        self.loop = loop
        self._handlers = dict(handlers)
        self._raw_handlers = dict(raw_handlers)
        # Installed handlers are the admitted subset of the shared catalog.
        # Descriptions are product-owned; model-supplied names never select a guide.
        self._tool_choices = [
            {"name": name, "purpose": json.loads(tool_guidance(protocol, name))["description"].split(". ", 1)[0]}
            for name in sorted(handlers.keys() | raw_handlers.keys())
        ]

    def _name_error(self, call):
        if call.name in self._handlers or call.name in self._raw_handlers:
            return None
        reason = ("unknown_tool" if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", call.name)
                  else "invalid_tool_name")
        # Quote untrusted data, bound it, and keep it out of trusted identity
        # fields. The original response remains in the native exchange record.
        quoted = json.dumps(call.name, ensure_ascii=True)
        shown = quoted[:160] + (" (truncated)" if len(quoted) > 160 else "")
        error = ToolError(reason,
            f"Invalid or unavailable tool name (untrusted JSON text): {shown}. No target operation was executed.",
            path="/name", correction="Submit a new call using an exact name from available_tools and its documented arguments. Do not infer or repair a name.")
        error.value["available_tools"] = self._tool_choices
        return error

    def _check_repair_action(self, call):
        if (self.repair is None and not self.protected_finalization and not self.assessment_review) or call.name in self.closing_tools:
            return
        if call.name == "artifact_publish":
            try:
                arguments = self.protocol.validate_tool_arguments(call.name, call.arguments)
            except ContractError as error:
                raise ToolError.from_contract(error) from None
            if arguments["purpose"] == "conclusion":
                return
        closed = self.protected_finalization or self.assessment_review
        if not closed and call.name in self.repair.actions:
            return
        if self.repair is None or closed and self.repair.actions:
            raise ToolError("finalization_action_blocked",
                "Assessment review is active. This action was not executed." if self.assessment_review else
                "Protected finalization is active. This action was not executed.",
                correction=self.wording.blocked)
        raise ToolError("assessment_repair_active",
            "Assessment repair is active. This action was not executed.",
            correction="Correct the rejected finish submission using retained evidence; read observations or tool guidance if needed.")

    def protect_finalization(self):
        if self.protected_finalization:
            return
        self.protected_finalization = True
        if self.client is not None:
            self.client.request("engine.diagnostic_report", {'diagnostic': {
                'source': 'harness-local', 'stage': 'dispatch', 'reason': 'finalization_capacity_protected',
                'message': 'Exploration ended to preserve capacity for assessment and correction.',
                'execution_occurred': 'no', 'resubmission_safe': False,
            }}, operation_id=self.client.operation_id('protected-finalization'))

    def report_unresolved_repair(self, budget, now):
        if self.repair is None or self.client is None:
            return
        diagnostic = deepcopy(self.repair.rejection.get("diagnostic", {}))
        reason = diagnostic.get("reason", self.repair.rejection.get("code", "finish_rejected"))
        diagnostic.update(source="harness-local", stage="termination",
            reason="finish_repair_unresolved",
            message=f"{self.wording.unresolved} Last rejection: {reason}."[:512],
            execution_occurred="no", resubmission_safe=False)
        budget.charge("diagnostic", 0, now)
        self.client.request("engine.diagnostic_report", {"tool_name": self.repair.call.name, "diagnostic": diagnostic},
                            operation_id=self.client.operation_id("unresolved-finish"))

    def _report(self, call, value):
        diagnostic = value.get("diagnostic", {})
        if diagnostic.get("source") != "harness-local":
            return
        report = {"diagnostic": diagnostic}
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", call.name):
            report["tool_name"] = call.name
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", call.call_id):
            report["tool_call_id"] = call.call_id
        self.last_rejection = report
        if self.client is not None:
            self.client.request("engine.diagnostic_report", report,
                                operation_id=self.client.operation_id("diagnostic-report"))

    def report_refusal(self, facts):
        """Record a declined request as history; it is not the campaign's failure."""
        if self.client is not None:
            self.client.request("engine.diagnostic_report", {"diagnostic": {
                "source": "harness-local", "stage": "model", "reason": "model_refusal",
                "message": "The model declined a request. The campaign continues without it.",
                "execution_occurred": "no", "resubmission_safe": False, "facts": facts,
            }}, operation_id=self.client.operation_id("diagnostic-report"))

    def report_stopping(self, condition, observed=None, limit=None, budget=None, now=None,
                        *, model_budget=None, model_facts=None, context_failure=None, message=None, facts=None):
        previous = None  # Earlier rejections remain separate retained events, never the stopping cause.
        report = dict(previous or {
            "diagnostic": local_error(ContractError("Harness exploration stopped.",
                reason=condition, correction="Inspect campaign limits and retained diagnostics before starting new work."))["diagnostic"]})
        if model_budget is not None:
            report = {'diagnostic': {
                'source': 'harness-local', 'stage': 'termination',
                'reason': 'model_reservation_unavailable',
                'message': 'Cannot reserve another model request.',
                'execution_occurred': 'no', 'resubmission_safe': False,
            }, 'stopping': {'condition': 'budget-limit', 'budget': dict(model_budget)}}
            if model_facts is not None:
                report['diagnostic']['facts'] = deepcopy(model_facts)
        elif model_facts is not None:
            report = {'diagnostic': {
                'source': 'harness-local', 'stage': 'termination',
                'reason': 'model_token_budget_exhausted',
                'message': 'Validated model usage exhausted the campaign token allowance. No further model request was made.',
                'execution_occurred': 'no', 'resubmission_safe': False,
                'facts': deepcopy(model_facts),
            }}
        elif message is not None or condition in ('no-progress-limit', 'invalid-call-limit', 'rejected-output-limit'):
            report = {'diagnostic': {
                'source':'harness-local','stage':'termination','reason':condition.replace('-', '_'),
                'message':message or ('Invalid tool calls reached the configured limit.' if condition == 'invalid-call-limit'
                    else 'Refused versions of the files reached the configured limit.' if condition == 'rejected-output-limit'
                    else 'Consecutive turns without recognized progress reached the configured limit.'),
                'execution_occurred':'no','resubmission_safe':False,
            },'stopping':{'condition':condition,'observed_count':observed,'configured_limit':limit}}
            if facts:
                report['diagnostic']['facts'] = deepcopy(facts)
        elif condition in ('context-limit', 'model-turn-limit'):
            report = {'diagnostic': {
                'source': 'harness-local', 'stage': 'termination',
                'reason': 'context_limit' if condition == 'context-limit' else 'model_call_limit',
                'message': 'Mandatory context cannot fit safely.' if condition == 'context-limit' else 'No model calls remain.',
                'execution_occurred': 'no', 'resubmission_safe': False,
            }}
            # The count-form stopping schema requires genuine observed/limit
            # values. The stable reason identifies context/call exhaustion when
            # those counts are unavailable; do not invent zero counters.
            if observed is not None and limit is not None:
                report['stopping'] = {'condition': condition, 'observed_count': observed, 'configured_limit': limit}
        elif observed is not None and limit is not None:
            report["stopping"] = {"condition": condition, "observed_count": observed,
                                  "configured_limit": limit}
        elif "stopping" not in report:
            report["diagnostic"] = dict(report["diagnostic"], stage="exploration-stop", reason=condition)
        if condition == 'context-limit' and context_failure is not None:
            report['diagnostic'].update({key: context_failure[key]
                                        for key in ('message', 'correction', 'field_path')})
            if context_failure['observed'] is not None:
                report['stopping'] = dict(condition='context-limit',
                    observed_count=context_failure['observed'], configured_limit=context_failure['limit'])
        if self.client is not None:
            if budget is not None:
                budget.charge("diagnostic", 0, now)
            self.client.request("engine.diagnostic_report", report,
                                operation_id=self.client.operation_id("diagnostic-report"))

    @staticmethod
    def _skipped(call, transition):
        value = {
            "status": "not_executed",
            "code": "TARGET_REVISION_CHANGED",
            "effect_state": "none",
            "message": "Not executed: target revision changed. Choose the next action using the restore result.",
            "previous_run_revision": transition["previous_run_revision"],
            "run_revision": transition["run_revision"],
            "transition_receipt": transition["transition_receipt"],
        }
        return ToolResult(call.call_id, call.name, _content(value), "not-executed")

    @staticmethod
    def _closed(call):
        return ToolResult(call.call_id, call.name, _content({
            "status": "not_executed", "code": "EXPLORATION_CLOSED", "effect_state": "none",
            "message": "Not executed: campaign exploration has stopped; inspect its stopping or finish result.",
        }), "not-executed")

    def dispatch(self, calls):
        """Process one already validated complete native model response.

        The caller invokes ``HarnessLoop.begin_model`` before this method.  No
        handler or argument decoder runs for calls skipped after restore.
        """
        require(type(calls) is list and all(type(call) is ToolCall for call in calls))
        ids = [call.call_id for call in calls]
        require(len(ids) == len(set(ids)))
        results = []
        self.last_results = results
        try:
            self.loop.accept_response(len(calls))
            for index, call in enumerate(calls):
                name_error = self._name_error(call)
                # This label accounts for a rejected submission only. It is
                # never used for handler lookup, execution, or provider correlation.
                # Keep the shared loop's trusted-identity/state assertions intact.
                self.loop.start_tool("rejected_tool_call" if name_error else call.name)
                handler = self._handlers.get(call.name)
                raw_handler = self._raw_handlers.get(call.name)
                try:
                    if name_error is not None:
                        raise name_error
                    if len(call.arguments) > ARGUMENT_LIMIT:
                        raise ToolError("argument_limit", "Tool arguments exceed the ordinary frame safety ceiling.",
                            correction="Reduce this call's size; use bounded artifact publication for reusable content.")
                    self._check_repair_action(call)
                    if raw_handler is not None:
                        handled = raw_handler(call)
                    else:
                        try:
                            arguments = self.protocol.validate_tool_arguments(call.name, call.arguments)
                        except ContractError as error:
                            raise ToolError.from_contract(error) from None
                        handled = handler(arguments)
                    require(type(handled) is HandlerResult)
                    require(handled.outcome in ("success", "failed", "restored", *REJECTED))
                except ToolError as error:
                    handled = HandlerResult(error.value, error.outcome)
                except ContractError as error:
                    # Shared sizing checks run before any send. Do not turn a
                    # transport failure or malformed host response into a retry.
                    if isinstance(error, RuntimeStopped) or error.reason != "configured_size_exceeded":
                        raise
                    handled = HandlerResult(local_error(error), "invalid")
                if call.name in FINISH_TOOLS:
                    if (handled.outcome in REJECTED and
                            handled.value.get("disposition") == "correct-and-resubmit"):
                        self.repair = AssessmentRepair(call, deepcopy(handled.value), self.repair_actions, self.wording.refused)
                    elif handled.outcome == "success" and handled.value.get("status") == "accepted":
                        self.repair = None
                if handled.outcome == "invalid":
                    self._report(call, handled.value)
                    if handled.value.get('disposition') == 'terminate':
                        if self.client is not None: self.client.fail('internal-tool-resolution-failed')
                        raise RuntimeStopped('internal-tool-resolution-failed')
                value = handled.value
                if self.repair is not None and call.name in FINISH_TOOLS:
                    value = dict(value, repair_guidance=self.repair.guidance())
                result = ToolResult(call.call_id, call.name, _content(value), handled.outcome)
                self.loop.finish_tool(handled.outcome)
                results.append(result)
                if handled.outcome == "restored":
                    transition = handled.value
                    for skipped in calls[index + 1:]:
                        results.append(self._skipped(skipped, transition))
                    break
                if self.loop.snapshot()["mode"] != "exploring":
                    results.extend(self._closed(skipped) for skipped in calls[index + 1:])
                    break
            self.loop.end_turn()
            return results
        except RuntimeStopped:
            self.loop.hard_stop()
            raise
        except LoopStopped:
            results.extend(self._closed(call) for call in calls[len(results):])
            state = self.loop.snapshot()
            if state["phase"] == "batch" and state["active_tool"] and not state["reserved_read_bytes"]:
                self.loop.finish_tool("preflight-rejected")
                state = self.loop.snapshot()
            if (state["phase"] == "batch" and not state["active_tool"] and
                    not state["queued_calls"]):
                self.loop.end_turn()
            raise
        except ContractError:
            self.loop.hard_stop()
            raise
