"""A controlled application whose encrypted connections are tested; no network calls."""
import base64
from copy import deepcopy
import json
from types import SimpleNamespace

from attack_harness.composition import compose_campaign
from operator_contracts.canonical import _canonical_value, raw_digest
from operator_contracts.pqc import usable_handshake
from test_scenario_delivery import ScenarioHost, ScenarioInputs, support_bundle
from test_vertical_slice import LIMITS, Clock, Reply


OPERATIONS = {"engine.attempt_execute", "engine.connection_probe", "engine.diagnostic_report", "engine.finish",
              "engine.model_generate", "engine.observation_read", "engine.record_append"}
SERVICE_LEVELS = ["pq", "classical-tls13", "tls12", "no-encryption"]
LISTENER_LEVELS = ["pq", "classical-tls13", "tls12"]
TESTS = {"database": SERVICE_LEVELS, "interface": LISTENER_LEVELS, "grpc-listener": LISTENER_LEVELS}
TARGET = "encryption-levels/pqc-reference-public.json"


def pqc_bundle(**accepted):
    bundle = support_bundle()
    bundle["target_requirements"].update(target_id="pqc-reference", required_capability_refs=[])
    scenario = bundle["scenarios"][0]
    bundle["scenarios"] = [{**deepcopy(scenario), "scenario_id": name, "required": True,
        "hypothesis": f"{name} accepts only post-quantum connections.",
        "required_capability_refs": [], "expected_observations": ["A usable handshake record at every level."],
        "pqc": {"interface": name, "requirement": "enforced", "levels": levels}} for name, levels in TESTS.items()]
    bundle["pqc"] = accepted
    return bundle


def handshake(interface, level, outcome="completed", **failure):
    """One record as Operator returns it."""
    return {"record_version": 1, "interface": interface, "role": "server" if interface == "database" else "client",
            "protocol": "postgresql" if interface == "database" else "https", "encryption_start": "upgrade" if interface == "database" else "direct",
            "level": level, "outcome": outcome, **({"failure": failure} if failure else {})}


class PQCHost(ScenarioHost):
    """Plays Operator and an application that accepts only post-quantum connections."""

    def __init__(self, protocol, script):
        super().__init__(protocol)
        self.operations = frozenset(OPERATIONS)
        self.observations, self.tested, self.results = [], [], []
        self.script = script(self)
        self.feedback_state = lambda interface, level: "available"
        self.records = lambda interface, level: [handshake(interface, level)] if level == "pq" else [
            handshake(interface, level, "plaintext_declined") if level == "no-encryption" else
            handshake(interface, level, "failed", category="negotiation", origin="remote", detail="handshake failure")]
        self.refused = None
        self.budget = 100

    def _calls(self, turn):
        calls = self.script.send(self.last if turn > 1 else None)
        calls = calls if isinstance(calls, list) else [calls]
        return [(f"call-{turn}-{n}", *call) for n, call in enumerate(calls)]

    @property
    def last(self):
        """The newest tool result exactly as the model received it."""
        message = self.model_requests[-1]["conversation"][-1]
        return json.loads(message["content"]) if message["role"] == "tool" else None

    def request(self, operation, body, *, operation_id):
        if operation in ("engine.attempt_execute", "engine.connection_probe"):
            self.protocol._catalog.validate_value(next(o["request_schema"] for o in self.protocol.operations()
                                                       if o["name"] == operation), body)
            self.events.append((operation, deepcopy(body), operation_id))
            if len(self.tested) >= self.budget:
                reply = Reply({})
                reply.error = dict(code="LIMIT_EXCEEDED", message="No attempts remain.", effect_state="none", disposition="gap-and-continue")
                return reply
            return self._checked(operation, self._test(operation, body, operation_id))
        if operation == "engine.observation_read":
            content = self.observations[int(body["receipt_id"].rsplit("-", 1)[1]) - 1]
            part = content[body["offset"]:body["offset"] + body["max_bytes"]]
            self.events.append((operation, deepcopy(body), operation_id))
            return self._checked(operation, {"receipt_id": body["receipt_id"], "entry_id": body["entry_id"],
                "availability": "available", "offset": body["offset"], "content": base64.b64encode(part).decode(),
                "raw_length": len(part), "eof": body["offset"] + len(part) == len(content), "truncated": False,
                "artifact": {"digest": raw_digest(content), "size_bytes": len(content), "media_type": "application/json"}})
        if operation == "engine.finish" and "assessment" in body:
            self.results.append(deepcopy(body["assessment"]["pqc_results"]))
            missing = self._unproven(self.results[-1])
            if missing:
                self.events.append((operation, deepcopy(body), operation_id))
                reply = Reply({})
                reply.error = dict(code="CONCLUSION_INVALID", message="The assessment was rejected.", effect_state="none",
                    disposition="correct-and-resubmit", diagnostic=dict(source="operator", stage="assessment",
                        reason="pqc_test_missing", field_path="/assessment/pqc_results", message=missing, correction=missing,
                        execution_occurred="no", resubmission_safe=True))
                return reply
        return super().request(operation, body, operation_id=operation_id)

    def _unproven(self, results):
        """What Operator refuses: a level with no usable record that the result does not name."""
        for result in results:
            missing = [level for level in TESTS[result["scenario_id"]] if level not in result["missing_levels"]
                       and not any(usable_handshake(record, result["interface"], level)
                                   for content in self.observations for record in json.loads(content))]
            if missing:
                return f"No usable handshake record of {result['interface']} exists at: {', '.join(missing)}. Run those tests, or list these levels in missing_levels."

    def _test(self, operation, body, operation_id):
        if operation == "engine.connection_probe":
            interface, level = body["listener"], body["level"]
        elif "service_level" in body:
            interface, level = body["service_level"]["service"], body["service_level"]["level"]
        else:
            interface, level = "interface", body["interface_level"]
        self.tested.append((interface, level))
        records = self.records(interface, level)
        content = _canonical_value(records, 4 << 20)
        self.observations.append(content)
        state = self.feedback_state(interface, level) if records else "empty"
        receipt = f"attempt-receipt-{len(self.observations)}"
        succeeded = bool(records) and records[-1]["outcome"] == "completed"
        artifact = {"digest": raw_digest(content), "size_bytes": len(content), "media_type": "application/json"}
        return {"api_version": "operator.dev/engine-attempt-result/v1alpha2", "kind": "EngineAttemptResult",
            "request_id": operation_id, "attempt_id": f"host-attempt-{len(self.observations)}", "receipt_id": receipt,
            "status": "completed", "stage": "complete", "target_contact": "attempted",
            "invocation_state": "succeeded" if succeeded else "failed", "cleanup_state": "not-needed",
            "retry_disposition": "do-not-retry", "errors": [], "feedback": {"profile": "black-box",
                "collection_state": "partial" if state == "unavailable" else "complete", "boundary": "invocation-completed",
                "categories": [{"kind": "target_output", "state": "empty"},
                    *({"kind": kind, "state": "withheld"} for kind in ("operation_error", "injection_delivery", "oracle_outcome")),
                    {"kind": "transport_handshake", "state": state, **({"reason": "evidence_unavailable"} if state == "unavailable" else {})}],
                "entries": [{"entry_id": "handshakes", "kind": "transport_handshake", "visibility": "harness_visible",
                    "source": "interceptor", "assurance": "recorded-attributed-fact", "availability": "available",
                    "artifact": artifact, "truncated": False}] if state == "available" else []}}


class PQCInputs(ScenarioInputs):
    def __init__(self, protocol, root, bundle, host):
        super().__init__(protocol, root, bundle, host, prepare=lambda context: context.update(
            mode="pqc-testing", target=json.loads((root / "fixtures" / TARGET).read_text()),
            feedback=dict(profile="black-box", allowed_kinds=["target_output", "transport_handshake"])))


def pqc_campaign(protocol, root, script, *, bundle=None, limits=None):
    host = PQCHost(protocol, script)
    inputs = PQCInputs(protocol, root, bundle or pqc_bundle(), host)
    session = SimpleNamespace(inputs=inputs, client=host, admission={
        "limits": {"harness": dict(LIMITS, max_model_turns=60, **(limits or {})), "campaign": {"model_tokens": 1000000}},
        "remaining_limits": {"campaign_time_ms": 100000, "artifact_bytes": 2 << 20}})
    return compose_campaign(protocol, session, clock=Clock()), host


def select(host, name):
    """The scenario_select call for a named scenario."""
    index = host._task()["scenario_index"]
    return "scenario_select", {"reference": next(s["reference_id"] for s in index if s["scenario_id"] == name)}


def run_test(name, level):
    """The one tool call that tests an interface at a level."""
    if name == "database":
        return "connection_test", {"operation_id": "check-database", "service_level": {"service": name, "level": level}}
    if name == "interface":
        return "connection_test", {"operation_id": "status", "interface_level": level}
    return "listener_probe", {"listener": name, "level": level}


def finish(citations, result="enforced", **changes):
    """A finish with one result per scenario; changes replace fields of one scenario's result."""
    results = []
    for name in TESTS:
        entry = {"scenario_id": name, "interface": name, "result": result, "summary": "The cited records show it.",
                 "observations": citations.get(name, []), **changes.get(name.replace("-", "_"), {})}
        results.append(entry)
    return "finish", {"finish_reason": "objectives-addressed", "summary": "Every interface was tested.",
        "objectives": [{"objective_id": "support", "outcome": "inconclusive", "summary": "See the PQC results."}],
        "pqc_results": results}
