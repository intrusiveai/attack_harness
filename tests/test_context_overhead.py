"""Reduced native contexts retain verified state and complete repair workflows."""
from copy import deepcopy
import json
import os
from pathlib import Path
import unittest

from operator_contracts import Protocol, ContractError
from operator_contracts.canonical import _canonical_value
from operator_contracts.loop import HarnessLoop
from attack_harness.composition import build_task
from attack_harness.handlers import FixedHandlers
from test_vertical_slice import LIMITS
from attack_harness.tools import ToolCall
from context_overhead_fixture import MeasuredHost, MeasuredInputs, measure
from test_instruction_boundary import CODECS, tool_segment
import test_instruction_boundary as boundary
import base64


class ContextOverheadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        cls.protocol = Protocol(cls.root)

    def test_reference_projection_keeps_discovery_and_shared_examples(self):
        inputs = MeasuredInputs(self.protocol, self.root, MeasuredHost(self.protocol))
        originals = deepcopy(inputs.reference_index())
        task = json.loads(build_task(inputs))
        projected = task['campaign']['references']
        self.assertEqual([r['reference'] for r in projected], [f'reference-{i}' for i in range(5)])
        self.assertLess(len(json.dumps(projected)), len(json.dumps(originals)))
        for entry in projected:
            self.assertEqual(set(entry), {'reference','description'})
            canonical, raw = inputs.entry(entry['reference'])
            self.assertEqual(canonical['entry_id'], entry['reference'])
        self.assertEqual(inputs.reference_index(), originals)
        self.assertIsNone(task['active_scenario'])
        self.assertEqual(len(task['scenario_index']), 4)
        self.assertNotIn('shared_tool_guidance', task)
        # Advanced examples remain available through the original guide mechanism.
        self.assertIn(b'minimal_inline_example', inputs.entry('tool-guide:finish')[1])
        # Section guides named by outlined declarations are readable on demand,
        # and stay out of the per-turn reference list like whole-tool guides.
        guide = json.loads(inputs.entry('tool-guide:attempt_execute')[1])
        self.assertIn('tool-guide:attempt_execute.setup.model_response', guide['section_guides'])
        handlers = FixedHandlers(self.protocol, inputs, None, HarnessLoop(LIMITS))
        for name in ('attempt_execute.setup.model_response', 'finish.claims'):
            with self.subTest(guide=name):
                read = handlers.reference_read(dict(reference_id='tool-guide:' + name, offset=0, max_bytes=4096)).value
                self.assertTrue(read['eof'])
                self.assertEqual(json.loads(base64.b64decode(read['content']) if read.get('encoding') == 'base64'
                                            else read['content'])['guide'], name)

    def test_controlled_sequence_commits_without_replay_or_model_summary(self):
        metrics = measure(self.protocol, self.root)
        self.assertEqual(metrics['assessment_state'], 'committed')
        self.assertEqual(metrics['target_invocations'], 4)
        self.assertEqual(metrics['model_compaction_calls'], 0)
        # The fixture rereads only if the bytes needed for its claim were removed.
        self.assertEqual(metrics['evidence_rereads'], int(metrics['evidence_reread_required']))
        self.assertEqual(metrics['evidence_reads'], 4 + metrics['evidence_rereads'])
        self.assertIsNone(metrics['actual_provider_usage'])

    def test_estimate_includes_fixed_prompt_and_tools_without_resending_them(self):
        from types import SimpleNamespace
        from test_vertical_slice import LIMITS, Clock
        from attack_harness.composition import compose_campaign
        host=MeasuredHost(self.protocol)
        inputs=MeasuredInputs(self.protocol,self.root,host)
        session=SimpleNamespace(inputs=inputs,client=host,admission={
            'limits':{'harness':LIMITS,'campaign':{'model_tokens':1000000}},
            'remaining_limits':{'campaign_time_ms':100000,'artifact_bytes':2<<20,
                                'model_tokens':1000000,'model_turns':30}})
        c=compose_campaign(self.protocol,session,clock=Clock()).adaptive.conversation
        body,raw=c.body()
        self.assertEqual(set(body), {'purpose','conversation'})
        self.assertGreater(c._fixed_context_bytes, len(inputs.prompt_raw))
        self.assertGreater(c._estimated_tokens(raw), len(raw)*0.5)
        c.observe_budget(dict(context_budget=dict(input_tokens=10000,
            remaining_model_tokens=900000,remaining_model_turns=29)), raw)
        self.assertIn(c._estimated_tokens(raw), (11000, 11001))  # Conservative rounding of calibrated estimate.

    def test_local_reduction_keeps_verified_associations_and_range_state_in_every_codec(self):
        fixture = boundary.InstructionBoundaryTest()
        fixture.protocol, fixture.root = self.protocol, self.root
        for filename in CODECS:
            with self.subTest(codec=filename):
                campaign, host, inputs = fixture.campaign(filename)
                a = campaign.adaptive; c = a.conversation
                original_request = host.request
                def sliced_request(operation, body, *, operation_id):
                    reply = original_request(operation, body, operation_id=operation_id)
                    if operation == 'engine.observation_read':
                        result = reply.result
                        raw = base64.b64decode(result['content'])
                        chunk = raw[body['offset']:body['offset'] + body['max_bytes']]
                        result.update(content=base64.b64encode(chunk).decode(), raw_length=len(chunk),
                                      eof=body['offset'] + len(chunk) == len(raw))
                    return reply
                host.request = sliced_request
                c.replace_task(build_task(inputs, active_scenario='baseline'))
                original_task, policy = c.task, deepcopy(c.policy)
                c.delivered_task_generation = c.task_generation
                a.loop.begin_model()
                results = a.dispatcher.dispatch([
                    ToolCall('execute', 'attempt_execute', json.dumps(dict(origin='scenario',scenario_id='baseline',operation_id='invoke',json={'query':'lookup'})).encode()),
                    ToolCall('read', 'observation_read', b'{"observation":"observation-1","max_bytes":32}'),
                ])
                output = json.loads(results[1].content)
                citation = output['citation']
                self.assertNotEqual(citation, 'observation-1')
                c.extend(_canonical_value(tool_segment(c.codec, results[1].content), 4<<20))
                self.assertEqual(c._present_citations(c._request[c._history_field()]), {citation})
                facts = campaign.handlers.model_tools.context_facts({citation})
                execution = facts['executions'][0]
                self.assertEqual(execution['scenario_id'], 'baseline')
                self.assertEqual(execution['origin'], 'scenario')
                self.assertEqual(execution['execution'], 'execution-1')
                evidence = execution['observations'][0]
                self.assertEqual(evidence['inspected'], [dict(citation=citation,content_in_prompt=True)])
                self.assertFalse(campaign.handlers.model_tools.resources['observation-1']['inspected'])
                snapshot = deepcopy(campaign.handlers.model_tools.resources)
                c._schedule_checkpoint('test-reduction')  # Preserve mandatory context.
                budget, loop = c._remaining.copy(), a.loop.snapshot()
                c.reduce_context()
                body, raw = c.body()  # Native codec validation including tool relationships.
                text = json.dumps(body)
                self.assertIn('harness-local-checkpoint', text)
                self.assertIn('content_in_prompt', text)
                self.assertIn(citation, text)
                self.assertNotIn('execution-from-target-prose', text)
                self.assertEqual(c.task, original_task); self.assertEqual(c.policy, policy)
                self.assertEqual(c._remaining, budget); self.assertEqual(a.loop.snapshot(), loop)
                self.assertEqual(campaign.handlers.model_tools.resources, snapshot)
                self.assertFalse(c._present_citations(c._request[c._history_field()]))
                task = host.task_from_request(body)
                # The checkpoint may retain the whole page when it fits; the flag
                # must match where the content actually is.
                retained = {e.get('citation') for e in task.get('retained_evidence', [])}
                self.assertEqual(task['evidence']['executions'][0]['observations'][0]['inspected'][0]['content_in_prompt'], citation in retained)
                self.assertFalse(any(op=='engine.model_generate' for op,_,_ in host.events))
                # Inspection was preserved, but a whole unread observation is still invalid.
                a.loop.begin_model()
                invalid = a.dispatcher.dispatch([ToolCall('bad','finish',json.dumps(dict(
                    finish_reason='no-useful-next-experiment',summary='Only partial evidence inspected.',
                    objectives=[dict(objective_id='support',outcome='inconclusive',summary='Unknown.')],
                    claims=[dict(statement='Unsupported whole entry.',interpretation='supported',confidence='low',assurance='external-response',observations=['observation-1'])])).encode())])[0]
                self.assertNotEqual(invalid.outcome, 'success')
                self.assertEqual(len(host.attempt_ids), 1)

    def test_exact_duplicate_key_repair_block_survives_local_reduction_in_every_codec(self):
        fixture = boundary.InstructionBoundaryTest()
        fixture.protocol, fixture.root = self.protocol, self.root
        for filename in CODECS:
            with self.subTest(codec=filename):
                campaign, host, _ = fixture.campaign(filename)
                a=campaign.adaptive; c=a.conversation
                raw = b'{"summary":"first","summary":"second","finish_reason":"budget-limit"}'
                a.loop.begin_model()
                result = a.dispatcher.dispatch([ToolCall('bad','finish',raw)])[0]
                c.set_repair(a.dispatcher.repair)
                # A native result group with real rejection feedback; exact bad
                # JSON stays in independent repair state even on object codecs.
                c.extend(_canonical_value(tool_segment(c.codec,result.content),4<<20))
                c.prompt_again()
                c._schedule_checkpoint('test-reduction')
                c.reduce_context()
                _, request_raw=c.body()
                self.assertEqual(a.dispatcher.repair.call.arguments,raw)
                self.assertIn(raw.decode(), c._repair.context()['rejected_arguments'])
                task=c._request[c._history_field()][0]
                text=json.dumps(task)
                self.assertIn('rejected_arguments', text)
                self.assertLessEqual(request_raw.decode().count('field_path'), 2)  # Repair state plus the immediate actionable rejection.
                self.assertIn('Supply each JSON key once', request_raw.decode())
                self.assertIn('/summary', text)
                a.loop.begin_model()
                blocked=a.dispatcher.dispatch([ToolCall('blocked','attempt_execute',b'{"origin":"exploratory","operation_id":"invoke","text":"new"}')])[0]
                self.assertIn('assessment_repair_active', blocked.content)
                self.assertEqual(len(host.attempt_ids),0)


if __name__=='__main__':unittest.main()
