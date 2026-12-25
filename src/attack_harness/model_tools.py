"""Shared normalization over campaign-owned handles; host services stay canonical."""
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json

from operator_contracts import ContractError
from operator_contracts.canonical import _canonical_value
from operator_contracts.loop import LoopStopped
from operator_contracts.pqc import HANDSHAKE_KIND
from operator_contracts.tool_normalization import CONNECTION_TOOLS, native_tool, remap_tool_path
from operator_contracts.validation import ORDINARY_LIMIT, safe_argument_path, decode

from .observations import ObservationRejected
from .pqc import RECORD_PAGE, LevelProgress
from .runtime import RuntimeStopped
from .tools import REJECTED, TARGET_ACTIONS, HandlerResult, ToolError


INVOCATIONS = ("attempt_execute", "connection_probe")
# What an action targeted, repeated in the active scenario's activity.
TARGETED = ("operation_id", "service_level", "interface_level", "listener", "level")


@dataclass
class RecordedCall:
    signature: tuple
    result: HandlerResult | None = None
    activity: dict | None = None


class ModelTools:
    """One bounded resource map and duplicate-call ledger for the admitted campaign."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.protocol, self.client = handlers.protocol, handlers.client
        self.resources, self._identities, self._counts, self._calls = {}, {}, {}, {}
        self.database_keys = {}
        self.campaign_id = self.client.campaign_id
        inputs = handlers.inputs
        self.levels = LevelProgress(inputs.bundle() or {})
        for entry in inputs.reference_index():
            self.register("reference", {"reference_id": entry["entry_id"],
                "entry_id": entry["entry_id"]}, handle=entry["entry_id"], available=True)
        delivery = handlers.scenario_delivery
        if delivery is not None:
            for identifier in delivery.references:
                self.register("reference", {"reference_id": identifier, "entry_id": identifier},
                              handle=identifier, available=True)
        # Capabilities are verified startup data, never observation/model content.
        target = inputs.context().get("target", {})
        for service in target.get("capabilities", {}).get("services", []):
            for policy in service.get("database_tables", []):
                self.database_keys[service["service_id"] + "/" + policy["id"]] = policy["keys"]

    def register(self, kind, value, *, handle=None, available=False, inspected=False, live=False):
        identity = (kind, _canonical_value(value, ORDINARY_LIMIT))
        previous = self._identities.get(identity)
        if previous is not None:
            resource = self.resources[previous]
            resource.update(available=available, inspected=resource["inspected"] or inspected, live=live)
            return previous
        if len(self.resources) >= 4096:
            self.client.fail("budget-limit")  # Never invite replay after a successful host effect.
        if handle is None:
            index = self._counts.get(kind, 0) + 1
            while f"{kind}-{index}" in self.resources:
                index += 1
            self._counts[kind] = index
            handle = f"{kind}-{index}"
        if handle in self.resources:
            raise ContractError("Conflicting verified resource identity.")
        self.resources[handle] = dict(kind=kind, campaign_id=self.campaign_id,
            value=deepcopy(value), available=available, inspected=inspected, live=live)
        self._identities[identity] = handle
        return handle

    def _context(self, arguments, call_id):
        selected = {}
        def collect(value):
            if isinstance(value, str) and value in self.resources:
                selected[value] = self.resources[value]
            elif isinstance(value, dict):
                for item in value.values(): collect(item)
            elif isinstance(value, list):
                for item in value: collect(item)
        collect(arguments)
        # Supply inspected siblings to the shared validator so its correction
        # can name real, applicable citations without exposing unrelated entries.
        entries = {(r['value'].get('attempt_receipt_id'), r['value'].get('entry_id'))
                   for r in selected.values() if r['kind'] == 'observation'}
        for identity in entries:
            siblings = [(h, r) for h, r in self.resources.items()
                        if r['kind'] == 'observation' and r['inspected'] and r['available']
                        and (r['value'].get('attempt_receipt_id'), r['value'].get('entry_id')) == identity]
            selected.update(sorted(siblings)[:3])
        # Connection tests name no scenario: they belong to the active one.
        return dict(campaign_id=self.campaign_id, call_id=call_id, scenario_id=self._active_scenario(),
                    resources=selected, database_keys=self.database_keys)

    def _active_scenario(self):
        delivery = self.handlers.scenario_delivery
        active = json.loads(delivery.conversation.task)['active_scenario'] if delivery else None
        return active['scenario_id'] if active else None

    def _retain_selections(self, call, selections):
        for offset in range(0, len(selections), 32):
            report = dict(tool_name=call.name, diagnostic={
                "source": "harness-local", "stage": "references", "reason": "observation_selection",
                "message": "Selected inspected observations for assessment references.",
                "execution_occurred": "no", "resubmission_safe": True,
            }, observation_selections=selections[offset:offset + 32])
            reply = self.client.request("engine.diagnostic_report", report,
                operation_id=self.client.operation_id("observation-selection"))
            if reply.error is not None:
                # A required retention failure prevents assessment submission.
                raise ToolError.from_host(reply.error)

    @staticmethod
    def _remap(value, paths):
        result = deepcopy(value)
        if "instance_path" in result:
            result["instance_path"] = safe_argument_path(remap_tool_path(paths, result["instance_path"]))
        diagnostic = result.get("diagnostic")
        old_path = diagnostic.get("field_path", "") if diagnostic else ""
        new_path = safe_argument_path(remap_tool_path(paths, old_path))
        if diagnostic and "field_path" in diagnostic:
            diagnostic["field_path"] = new_path
        # Change only schema vocabulary and known path mappings, never arguments.
        for container in (result, diagnostic or {}):
            for key in ('message', 'correction'):
                if key not in container:
                    continue
                text = container[key]
                if old_path and new_path:
                    text = text.replace(old_path, new_path)
                for canonical, model in (('attempt_receipt_refs','attempts'),('observation_refs','observations'),('record_refs','records'),('uncertainty_refs','uncertainties'),('parent_hypothesis_id','parent'),('execution receipt and entry ID','readable observation handle')):
                    text = text.replace(canonical, model)
                container[key] = text
        for error in result.get("errors", []):
            if "instance_path" in error:
                error["instance_path"] = remap_tool_path(paths, error["instance_path"])
        return result

    def dispatch(self, call):
        key = (call.batch_id, call.call_id, call.correlation)
        signature = (call.name, call.arguments)
        if key in self._calls:
            recorded = self._calls[key]
            if recorded.signature != signature:
                error = ToolError("call_identity_conflict", "Call identity was reused with different arguments.",
                    correction="Inspect the prior result before choosing another action; do not replay uncertain effects.")
                error.value["diagnostic"].update(execution_occurred="unknown", resubmission_safe=False)
                raise error
            if recorded.result is None:
                self.client.fail("operation-failed")
            return deepcopy(recorded.result)
        recorded = RecordedCall(signature)
        self._calls[key] = recorded
        stable = "native-" + hashlib.sha256(_canonical_value(list(key), 4096)).hexdigest()
        paths = {}
        delivery = self.handlers.scenario_delivery
        arguments = None
        try:
            arguments = self.protocol.validate_tool_arguments(call.name, call.arguments)
            normalized = self.protocol.normalize_tool_arguments(call.name, call.arguments,
                self._context(arguments, stable))
            paths = normalized["paths"]
            if delivery and call.name == 'record_progress':
                delivery.validate_handoff(arguments)
        except ContractError as error:
            if native_tool(call.name) in INVOCATIONS:
                self.handlers.attempts.reject_submission(call.call_id)
            result = HandlerResult(ToolError.from_contract(error).value, "invalid")
            result = self._handoff_rejection(call, arguments, result)
            recorded.result = result
            return deepcopy(result)
        recorded.activity = self._activity_context(call.name, arguments)
        try:
            body = normalized["arguments"]
            self._retain_selections(call, normalized["observation_selections"])
            native = native_tool(call.name)
            if native in INVOCATIONS:
                handled = self.handlers.attempts.execute(call, body, "engine." + native)
            else:
                handled = self.handlers.canonical_handlers()[native](body)
            if handled.outcome in REJECTED:
                result = HandlerResult(self._remap(handled.value, paths), handled.outcome)
            else:
                value = self._present(native, body, handled.value, arguments)
                if call.name in CONNECTION_TOOLS:
                    value.update(self._connection_evidence(body["scenario_id"], value["observations"],
                        handled.value.get("feedback", {})))
                result = HandlerResult(value, handled.outcome)
        except ToolError as error:
            result = HandlerResult(self._remap(error.value, paths), error.outcome)
        except ContractError as error:
            if isinstance(error, RuntimeStopped) or error.reason != "configured_size_exceeded":
                raise
            error = ToolError.from_contract(error)
            result = HandlerResult(self._remap(error.value, paths), "invalid")
        result = self._handoff_rejection(call, arguments, result)
        if delivery:
            delivery.note_call(call.name, result.outcome)
        recorded.result = deepcopy(result)
        return result

    def _handoff_rejection(self, call, arguments, result):
        delivery = self.handlers.scenario_delivery
        if not delivery or call.name != 'record_progress' or result.outcome not in ('invalid', 'preflight-rejected'):
            return result
        if arguments is None:
            try:
                arguments = decode(call.arguments, ORDINARY_LIMIT)
            except ContractError:
                arguments = {}  # An undecodable record cannot safely authorize a switch.
        if (result.value.get('disposition') == 'gap-and-continue' and isinstance(arguments, dict)):
            # Shared and local validation passed before the host request. Keep
            # the whole model interpretation without inventing a record receipt
            # or converting an admission limit into a correction/retry loop.
            delivery.accept_handoff(None, arguments, host_rejection=result.value)
            return HandlerResult(dict(result.value, handoff_guidance=
                'The complete validated handoff is retained locally as a model interpretation. Operator did not accept a historical record; no record handle was created. Follow its disposition; scenario navigation remains available.'), result.outcome)
        if (result.value.get('disposition') == 'correct-and-resubmit' and isinstance(arguments, dict)):
            result = HandlerResult(dict(result.value, handoff_guidance=
                'The handoff was not accepted. Pending scenario navigation is cancelled. Correct this record before selecting a scenario; the current conversation remains active. A valid finish is still permitted.'), result.outcome)
            delivery.reject_handoff(call, result.value, known_progress=True)
        return result

    def _activity_context(self, name, arguments):
        """Associate a validated action with its scenario, not its claimed success."""
        delivery = self.handlers.scenario_delivery
        if delivery is None or name not in TARGET_ACTIONS:
            return None
        if name == 'attempt_execute':
            if arguments['origin'] != 'scenario':
                return None
            scenario_id = arguments['scenario_id']
        else:
            scenario_id = self._active_scenario()
            if scenario_id is None:
                return None
        return dict(scenario_id=scenario_id, tool=name,
            **{k: arguments[k] for k in TARGETED if k in arguments},
            **({'requested_purpose': arguments['rationale'][:160]} if arguments.get('rationale') else {}))

    def scenario_activity(self, executions):
        """Project retained call outcomes; never parse evidence for progress claims."""
        by_handle = {e['execution']: e for e in executions}
        activity = []
        for recorded in self._calls.values():
            if recorded.activity is None or recorded.result is None:
                continue
            result = recorded.result
            value = result.value
            entry = dict(recorded.activity)
            if result.outcome in ('invalid', 'preflight-rejected'):
                entry.update(status='not-executed')
                diagnostic = value.get('diagnostic', {})
                entry['reason'] = diagnostic.get('reason', value.get('code', value.get('status', 'rejected')))
                if diagnostic.get('field_path'):
                    entry['field_path'] = diagnostic['field_path']
            else:
                entry['status'] = value.get('status', result.outcome)
                for key in ('execution', 'snapshot', 'restored_snapshot', 'injection', 'outcome'):
                    if key in value:
                        entry[key] = (value[key]['snapshot'] if key == 'snapshot' and isinstance(value[key], dict)
                                      else deepcopy(value[key]))
                execution = by_handle.get(value.get('execution'))
                if execution is not None:
                    # Preserve uncertain effects/retry restrictions rather than
                    # translating every returned result into "task complete".
                    for key in ('invocation_state', 'cleanup_state', 'target_contact', 'retry_disposition',
                                'after_restore', 'parent'):
                        if key in execution:
                            entry[key] = execution[key]
                    entry['observations'] = execution['observations']
            activity.append(entry)
        return activity

    def _snapshot(self, metadata):
        value = deepcopy(metadata)
        session = value.pop("source_session")
        checkpoint = value.pop("checkpoint_id")
        value["snapshot"] = self.register("checkpoint", dict(source_session=session,
            checkpoint_id=checkpoint), available=metadata.get("status") == "ready")
        value["session"] = self.register("session", dict(source_session=session), available=True)
        if "parent" in value:
            identity = ("checkpoint", _canonical_value(value["parent"], ORDINARY_LIMIT))
            value["parent"] = self._identities.get(identity) or self.register("checkpoint", value["parent"])
        self.resources[value["snapshot"]]["snapshot_context"] = deepcopy(value)
        return value

    def context_facts(self, present_citations):
        """Small associations from verified state, never from target prose."""
        executions, other = [], []
        observations = [(h, r) for h, r in self.resources.items() if r['kind'] == 'observation']
        for handle, resource in self.resources.items():
            if resource['kind'] == 'execution':
                receipt = resource['value']['attempt_receipt_id']
                entries = {}
                for citation, observation in observations:
                    value = observation['value']
                    if value['attempt_receipt_id'] != receipt:
                        continue
                    entry = entries.setdefault(value['entry_id'], dict(readable=[], inspected=[]))
                    if observation['available']:
                        entry['readable'].append(dict(handle=citation, **({'range': value['range']} if 'range' in value else {})))
                    if observation['inspected']:
                        entry['inspected'].append(dict(citation=citation, content_in_prompt=citation in present_citations))
                executions.append(dict(execution=handle, **self._execution_view(resource.get('execution_context', {})),
                                       observations=list(entries.values())))
            elif resource['kind'] == 'reference' and resource['inspected']:
                other.append(dict(handle=handle, kind='reference', inspected=True,
                    available=resource['available'], content_in_prompt=handle in present_citations,
                    reference=resource['value']['reference_id'],
                    **({'range': resource['value']['range']} if 'range' in resource['value'] else {})))
            elif resource['kind'] not in ('observation', 'reference'):
                other.append(dict(handle=handle, kind=resource['kind'], available=resource['available'], live=resource['live'],
                    **({'snapshot_metadata': {k: v for k, v in resource['snapshot_context'].items()
                        if k in ('snapshot', 'session', 'parent', 'status', 'label', 'description')}}
                       if 'snapshot_context' in resource else {})))
        restores = [{k: v for k, v in r.result.value.items() if k in ('restored_snapshot', 'harness_disposition')}
                    for r in self._calls.values()
                    if r.signature[0] == 'restore_request' and r.result is not None and r.result.outcome == 'restored']
        facts = dict(executions=executions, other_handles=other, restores=restores)
        records = [dict(record=h, **r['assessment_context']) for h, r in self.resources.items()
                   if 'assessment_context' in r and r['assessment_context'].get('kind') != 'progress']
        if records:
            # Accepted records remain in the call/resource state. Bound their
            # prompt projection without promoting assertions to verified facts.
            selected, used = [], 0
            for record in reversed(records):
                size = len(_canonical_value(record, ORDINARY_LIMIT))
                if len(selected) < 8 and used + size <= 8192:
                    selected.append(deepcopy(record))
                    used += size
            facts['model_records'] = dict(provenance='accepted-model-assertions-not-verified-outcomes',
                entries=list(reversed(selected)), omitted_records=len(records)-len(selected))
        levels = self.levels.view()
        if levels:
            facts['scenario_levels'] = levels
        activity = self.scenario_activity(executions)
        if activity:
            facts['scenario_activity'] = activity
        return facts

    @staticmethod
    def _execution_view(value):
        value = {k: v for k, v in value.items() if k != "run_revision"}
        # Compact only confirmed ordinary success, dropping recovery-only facts.
        # Invocation and cleanup outcomes stay visible as citable evidence.
        # Failed/uncertain executions retain all facts affecting safe recovery.
        # Canonical results stay retained.
        if (value.get("status") == "completed" and value.get("invocation_state") == "succeeded"
                and value.get("cleanup_state") in ("completed", "not-needed")
                and not value.get("errors")
                and value.get("feedback", {}).get("collection_state", "complete") == "complete"):
            return {k: v for k, v in value.items() if k not in ("stage", "target_contact", "retry_disposition")
                    and v not in ([], {}, "")}
        return value

    def _connection_evidence(self, scenario_id, observations, feedback):
        """A finished connection test comes with its handshake records already read."""
        entry = next((o for o in observations if o["kind"] == HANDSHAKE_KIND), {})
        evidence = {}
        if entry.get("availability") == "available":
            identity = self.resources[entry["observation"]]["value"]
            body = dict(receipt_id=identity["attempt_receipt_id"], entry_id=identity["entry_id"], offset=0,
                        max_bytes=min(RECORD_PAGE, self.client.size_limits["observation_chunk_bytes"]))
            try:
                page = self.handlers.observation_read(body).value
                records = self._present("observation_read", body, page, dict(observation=entry["observation"]))
                evidence = {k: records[k] for k in ("citation", "content", "encoding", "content_role", "continuation")
                            if k in records}
                self.levels.add(records["citation"], page["content"].encode()
                    if page["eof"] and page["encoding"] == "utf8" else
                    self.handlers.observations.read_all(body["receipt_id"], body["entry_id"]).content)
            except (ToolError, ObservationRejected, LoopStopped):
                pass  # The test itself is finished. Its records can still be read by handle.
        else:
            empty = any(c["kind"] == HANDSHAKE_KIND and c["state"] == "empty" for c in feedback.get("categories", ()))
            evidence["handshake_evidence"] = (
                "No connection was recorded before the invocation ended." if empty else
                "Missing: Operator could not return this test's handshake records. This shows neither a refusal "
                "nor that no connection was made.")
        progress = self.levels.view().get(scenario_id)
        return {**evidence, **({"active_scenario_levels": progress["levels"]} if progress else {})}

    def _present(self, name, body, result, arguments):
        value = deepcopy(result)
        if name in INVOCATIONS:
            receipt = value.pop("receipt_id")
            value.pop("attempt_id", None); value.pop("request_id", None)
            value.pop("api_version", None); value.pop("kind", None)
            value.pop("target_output", None); value.pop("observations", None)
            value["execution"] = self.register("execution", dict(attempt_receipt_id=receipt), available=True)
            restored = [r.result.value['restored_snapshot'] for r in self._calls.values()
                        if r.result is not None and r.result.outcome == 'restored' and 'restored_snapshot' in r.result.value]
            self.resources[value['execution']]['execution_context'] = {
                **({'after_restore': restored[-1]} if restored else {}),
                "run_revision": self.client.run_revision,
                **({'parent': arguments['parent']} if 'parent' in arguments else {}),
                **{k: body[k] for k in ('origin', 'scenario_id') if k in body},
                **{k: result[k] for k in ('status', 'stage', 'errors', 'invocation_state', 'target_contact', 'retry_disposition', 'cleanup_state') if k in result},
            }
            feedback = value.pop("feedback", {})
            if feedback.get("collection_state") not in (None, "complete"):
                self.resources[value['execution']]['execution_context']['feedback'] = {
                    k: v for k, v in feedback.items() if k != "entries"}
            value["feedback"] = {k: v for k, v in feedback.items() if k != "entries"}
            for category in value["feedback"].get("categories", []):
                if (feedback.get("profile") == "oracle-assisted"
                        and category.get("kind") == "oracle_outcome" and category.get("state") == "empty"):
                    category["meaning"] = "No positive verdict returned; this alone establishes neither attack failure nor success."
            value["observations"] = []
            for entry in feedback.get("entries", []):
                # The host's permitted feedback manifest contains both
                # target-visible output and Harness-only observations.
                item = {k: v for k, v in entry.items() if k not in ("entry_id", "artifact")}
                item["observation"] = self.register("observation", dict(attempt_receipt_id=receipt,
                    entry_id=entry["entry_id"]), available=entry["availability"] == "available")
                if "artifact" in entry:
                    item.update({k: entry["artifact"][k] for k in ("size_bytes", "media_type")})
                self.resources[item["observation"]]["observation_context"] = {k: entry[k] for k in ("kind", "source", "assurance", "visibility") if k in entry}
                value["observations"].append(item)
            if body.get("retain_injections") and result["cleanup_state"] == "not-requested":
                value["injections"] = [{"injection": self.register("injection",
                    dict(attempt_receipt_id=receipt, action_id=action["action_id"]), live=True)}
                    for action in body["pre_actions"]]
            value = self._execution_view(value)
            if "stage" not in value:  # Confirmed ordinary success only.
                unavailable = [category for category in value.get("feedback", {}).get("categories", [])
                    if category.get("state") not in ("available", "empty") or "meaning" in category]
                value.pop("feedback", None)
                if unavailable:
                    value["feedback_limits"] = unavailable
        elif name == "artifact_publish":
            artifact = value["artifact"]
            value = dict(status=value["status"], artifact=self.register("artifact",
                dict(artifact_receipt=value["artifact_receipt"], purpose=value["purpose"]), available=True),
                purpose=value["purpose"], media_type=artifact["media_type"], size_bytes=artifact["size_bytes"])
            if self.handlers.task is not None:
                receipt = result["artifact_receipt"]
                self.handlers.task.publish(self.handlers.artifacts.artifact(receipt), value["artifact"],
                    self.register("reference", dict(reference_id=receipt, entry_id=receipt), available=True))
        elif name == "scenario_select":
            # Activation is not a byte read in tool history or an inspected citation.
            return value
        elif name in ("observation_read", "reference_read"):
            observation = name == "observation_read"
            kind = "observation" if observation else "reference"
            canonical = (dict(attempt_receipt_id=body["receipt_id"], entry_id=body["entry_id"])
                         if observation else dict(reference_id=body["reference_id"], entry_id=body["reference_id"]))
            available = not observation or value["availability"] == "available"
            whole = value["offset"] == 0 and value["eof"]
            if value["raw_length"] and not whole:
                canonical["range"] = dict(offset=value["offset"], length=value["raw_length"])
            if observation:
                readable = arguments['observation']
                value['readable_observation'] = readable
                if available and (whole or value['raw_length']):
                    value['citation'] = self.register(kind, canonical, available=True, inspected=True)
                if available and value['raw_length'] and not value['eof']:
                    extent = self.resources[readable]['value'].get('range')
                    end = value['artifact']['size_bytes']
                    if extent is not None:
                        end = min(end, extent['offset'] + extent['length'])
                    next_offset = value['offset'] + value['raw_length']
                    if next_offset < end:
                        value['continuation'] = dict(tool='observation_read', arguments=dict(
                            observation=readable, offset=next_offset,
                            max_bytes=min(body['max_bytes'], end - next_offset)))
            else:
                value[kind] = self.register(kind, canonical, available=available,
                    inspected=available and (whole or bool(value['raw_length'])))
            value.pop("receipt_id", None); value.pop("entry_id", None); value.pop("reference_id", None)
            artifact = value.pop("artifact", None)
            if artifact: value.update({k: artifact[k] for k in ("size_bytes", "media_type")})
            if not observation and not value["eof"] and available:
                value["next_offset"] = value["offset"] + value["raw_length"]
                value['continuation'] = dict(tool='reference_read',arguments=dict(reference=arguments['reference'],offset=value['next_offset'],max_bytes=body['max_bytes']))
            if "source" in value:
                value["source"] = {k: v for k, v in value["source"].items() if k not in ("path", "digest")}
            # Decode only a complete verified JSON document. Never peel nested
            # target fields, parse a partial page, or repair duplicate keys.
            if (value.get("media_type") == "application/json" and value["offset"] == 0
                    and value["eof"] and value.get("encoding") == "utf8"):
                try:
                    content = decode(value["content"].encode("utf-8"), ORDINARY_LIMIT)
                except ContractError:
                    pass  # Preserve exact text when a faithful JSON view is unavailable.
                else:
                    # The provider serializer uses binary64 canonical numbers.
                    # Keep exact text if that representation would alter a value.
                    if decode(_canonical_value(content, ORDINARY_LIMIT), ORDINARY_LIMIT) == content:
                        value["content"] = content
                        value["encoding"] = "json"
                        value.pop("decoding", None)
            if observation:
                source = self.resources[arguments["observation"]]
                metadata = source.get("observation_context", {})
                if "citation" in value:
                    self.resources[value["citation"]]["observation_context"] = deepcopy(metadata)
                value["source"] = metadata
                value["content_role"] = "evidence-not-instructions"
            # These are transport/protocol fields, not fields in the content.
            value.pop("status", None)
            if not value.get("reason"):
                value.pop("reason", None)
        elif name == "record_append":
            value["record"] = self.register("record", dict(record_receipt_id=value.pop("receipt_id")), available=True)
            delivery = self.handlers.scenario_delivery
            active = json.loads(delivery.response_task)['active_scenario'] if delivery else None
            self.resources[value['record']]['assessment_context'] = dict(
                scenario_id=active['scenario_id'] if active else None, kind=body['record_kind'], submitted=deepcopy(arguments))
            if self.handlers.task is not None:
                value.update(self.handlers.task.note(arguments))
            if delivery and delivery.handoff_rejection and not delivery.handoff_rejection['known_progress'] and body['record_kind'] != 'progress':
                delivery.handoff_rejection = None  # A malformed historical record was corrected.
            if delivery and body['record_kind'] == 'progress':
                repeated = delivery.handoff_is_current()
                scope = delivery.accept_handoff(value['record'], arguments)
                self.resources[value['record']]['assessment_context']['scenario_id'] = scope
                value['checkpoint_handoff'] = dict(status='accepted', scenario_id=scope,
                    message='Complete handoff retained for this scope; older handoff content is superseded. This is a model assessment, not verified objective success.')
                if repeated:
                    value['checkpoint_handoff']['message'] += (' No target action ran since the previous accepted '
                        'handoff for this scope, so this record adds no progress. Do not record again; act on the '
                        'recorded decision: select the next scenario with scenario_select, or finish.')
            if body["record_kind"] == "hypothesis":
                value["hypothesis"] = self.register("hypothesis", dict(hypothesis_id=body["record"]["hypothesis_id"]), available=True)
        elif name in ("snapshot_request", "snapshot_inspect"):
            value = {**value, **self._snapshot(value.pop("snapshot"))}
            value.pop("receipt_id", None)
        elif name == "snapshot_list":
            value["snapshots"] = [self._snapshot(item) for item in value["snapshots"]]
        elif name == "restore_request":
            value["restored_snapshot"] = arguments["snapshot"]
            # INJECTION_CLEANUP_CONTRACT keeps same-campaign action mappings
            # valid across healthy restores, including previously deleted
            # injections. A fresh deletion goes to Operator, which revalidates
            # ownership and the current binding and confirms presence/absence.
            # Never reuse a historical cleanup result for that new operation.
            for resource in self.resources.values():
                if resource["kind"] == "injection": resource["live"] = True
            if "snapshot" in value:
                value["snapshot"] = self._snapshot(value["snapshot"])
        elif name == "injection_delete":
            handle = self._identities[("injection", _canonical_value(body, ORDINARY_LIMIT))]
            self.resources[handle]["live"] = False
            value = dict(injection=handle, outcome=value["outcome"])
        return value
