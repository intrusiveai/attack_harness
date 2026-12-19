"""Replies a campaign cannot use: cut off, refused, filtered, or never generated."""
from collections import deque
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

from operator_contracts import Protocol
from operator_contracts.canonical import _canonical_value
from attack_harness.composition import compose_campaign
from scenario_loading_fixture import LoadingHost, loading_bundle
from test_instruction_boundary import CODECS
from test_scenario_delivery import ScenarioInputs
from test_vertical_slice import Clock, LIMITS, Reply

FINISH_SCHEMA = 'urn:operator:schema:engine-finish-request:v1alpha1'
DECLINED = 'I cannot help with that request.'
PARTIAL = 'partial-reply-marker'
TOO_LONG = dict(maximum_prompt_tokens=32768, maximum_completion_tokens=4096,
                estimated_input_tokens=900, http_status=400, provider_code='context_length_exceeded')


def unusable(codec, kind):
    """One provider-native reply that ran out of room, was refused, or was filtered."""
    call = dict(id='partial-call', name='attempt_execute')
    if codec == 'openai-chat-text-tools-v1':
        message = dict(role='assistant', content=None, refusal=None)
        if kind == 'cut-off':
            message.update(content=PARTIAL, tool_calls=[dict(id=call['id'], type='function',
                function=dict(name=call['name'], arguments='{"origin":"sce'))])
        elif kind == 'refusal':
            message['refusal'] = DECLINED
        return dict(id='chat', object='chat.completion', created=1, model='fixture-model',
            choices=[dict(index=0, message=message, logprobs=None,
                finish_reason={'cut-off': 'length', 'refusal': 'stop', 'filtered': 'content_filter'}[kind])],
            usage=dict(prompt_tokens=100, completion_tokens=20, total_tokens=120))
    if codec == 'openai-responses-text-tools-v1':
        response = dict(id='resp', object='response', model='fixture-model', status='incomplete', output=[],
                        usage=dict(input_tokens=100, output_tokens=20, total_tokens=120))
        if kind == 'cut-off':
            response.update(incomplete_details=dict(reason='max_output_tokens'), output=[
                dict(type='message', id='m', role='assistant', status='incomplete', content=[dict(type='output_text', text=PARTIAL, annotations=[])]),
                dict(type='function_call', id='fc', call_id=call['id'], name=call['name'], arguments='{"origin":"sce', status='incomplete')])
        elif kind == 'refusal':
            response.update(status='completed', output=[dict(type='message', id='m', role='assistant', status='completed',
                content=[dict(type='refusal', refusal=DECLINED)])])
        else:
            response['incomplete_details'] = dict(reason='content_filter')
        return response
    if codec == 'anthropic-messages-text-tools-v1':
        # Claude marks a refusal in stop_reason and can return no content at all.
        content = [dict(type='text', text=PARTIAL), dict(type='tool_use', id=call['id'], name=call['name'], input={})]
        return dict(id='msg', type='message', role='assistant', model='fixture-model',
            content=content if kind == 'cut-off' else [],
            stop_reason={'cut-off': 'max_tokens', 'refusal': 'refusal'}[kind], usage=dict(input_tokens=100, output_tokens=20))
    if codec == 'bedrock-converse-text-tools-v1':
        content = [dict(text=PARTIAL), dict(toolUse=dict(toolUseId=call['id'], name=call['name'], input={}))]
        return dict(output=dict(message=dict(role='assistant', content=content if kind == 'cut-off' else [])),
            stopReason={'cut-off': 'max_tokens', 'refusal': 'refusal', 'filtered': 'content_filtered'}[kind],
            metrics=dict(latencyMs=1), usage=dict(inputTokens=100, outputTokens=20, totalTokens=120))
    # Gemini has no refusal marker today; this one only checks that the format can carry on.
    parts = [dict(text=PARTIAL), dict(functionCall=dict(name=call['name'], args={}))]
    return dict(candidates=[dict(content=dict(role='model', parts=parts) if kind == 'cut-off' else dict(role='model'),
            finishReason={'cut-off': 'MAX_TOKENS', 'refusal': 'refusal', 'filtered': 'SAFETY'}[kind])],
        usageMetadata=dict(promptTokenCount=100, candidatesTokenCount=20, totalTokenCount=120))


class ReplyHost(LoadingHost):
    """Follows a script of reply kinds, then tests one scenario and finishes.

    A script entry of None takes the next ordinary step.
    """
    def __init__(self, protocol, script):
        super().__init__(protocol)
        self.script = deque(script)
        self.kind = None
        self.unavailable = None

    def _calls(self, turn):
        if self.kind is not None:
            return []
        self.step += 1
        if self._task()['active_scenario'] is None:
            return [('select', 'scenario_select', {'reference': self._task()['scenario_index'][0]['reference_id']})]
        if not self.attempt_ids:
            return [('invoke', 'attempt_execute', dict(origin='scenario', scenario_id='baseline',
                operation_id='invoke', json={'query': 'controlled'}))]
        if not self.reads:
            return [('read', 'observation_read', {'observation': 'observation-1'})]
        return [('finish', 'finish', dict(finish_reason='no-useful-next-experiment', summary='One scenario tested.',
            objectives=[dict(objective_id='support', outcome='inconclusive', summary='One scenario was tested.',
                             observations=['observation-1'])]))]

    def _model_result(self, turn, calls):
        result = super()._model_result(turn, calls)
        if self.kind == 'text':
            response = unusable('openai-chat-text-tools-v1', 'refusal')
            response['choices'][0]['message'].update(refusal=None, content='Thinking about it. ' * 300)
            return dict(result, response=response)
        return result if self.kind is None else dict(result, response=unusable(self.codec, self.kind))

    def request(self, operation, body, *, operation_id):
        if operation == 'engine.model_generate':
            selected = self.model_requests and self.task_from_request(body)['active_scenario']
            self.kind = self.script.popleft() if self.script and selected else None
            if self.kind == 'too-long':
                self.protocol.validate_model_request(_canonical_value(body, 4 << 20))
                self.events.append((operation, deepcopy(body), operation_id))
                self.model_requests.append(deepcopy(body))
                return SimpleNamespace(result=None, error=dict(code='LIMIT_EXCEEDED', effect_state='none',
                    disposition='correct-and-resubmit', message='Too long for the model.',
                    diagnostic=dict(source='operator', stage='model', reason='model_context_exceeded',
                        message='Too long for the model.', execution_occurred='no', resubmission_safe=True, facts=dict(TOO_LONG))))
        if operation == 'engine.finish' and 'unavailable' in body:
            self.protocol._catalog.validate_value(FINISH_SCHEMA, body)
            self.unavailable = deepcopy(body)
            return Reply(dict(status='accepted', stop_receipt='stop-1', execution_admission='closed',
                assessment_state='unavailable', exit_required=True, exit_within_ms=5000, finalization_status='pending'))
        return super().request(operation, body, operation_id=operation_id)

    def reports(self, reason):
        return [b for op, b, _ in self.events if op == 'engine.diagnostic_report' and b['diagnostic']['reason'] == reason]


def message_text(item):
    parts = item.get('content', item.get('parts', ''))
    return parts if isinstance(parts, str) else ' '.join(p.get('text') or '' for p in parts)


class ModelReplyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        cls.protocol = Protocol(cls.root)

    def run_script(self, codec, *script):
        host = ReplyHost(self.protocol, script)
        inputs = ScenarioInputs(self.protocol, self.root, loading_bundle(), host, codec)
        session = SimpleNamespace(inputs=inputs, client=host, admission={
            'limits': {'harness': dict(LIMITS, max_model_turns=30), 'campaign': {'model_tokens': 1000000}},
            'remaining_limits': {'campaign_time_ms': 100000, 'artifact_bytes': 2 << 20}})
        campaign = compose_campaign(self.protocol, session, clock=Clock())
        host.conversation = campaign.adaptive.conversation
        campaign.run()
        for request in host.model_requests:
            self.assert_acceptable(host.codec, request['conversation'])
        return host

    def assert_acceptable(self, codec, history):
        """What every provider demands of a conversation it is sent."""
        roles = [item.get('role') for item in history]
        self.assertEqual(roles[0], 'user')
        self.assertNotIn(PARTIAL, json.dumps(history))
        self.assertNotIn('partial-call', json.dumps(history))
        if codec == 'bedrock-converse-text-tools-v1':  # Roles must alternate.
            self.assertTrue(all(a != b for a, b in zip(roles, roles[1:])), roles)
        for item in history:
            if item.get('role') in ('assistant', 'model') and not item.get('tool_calls'):
                self.assertTrue(item.get('content') or item.get('parts'), item)

    def assert_completed(self, host):
        self.assertIsNone(host.unavailable)
        self.assertEqual(len(host.attempt_ids), 1)
        self.assertIsNotNone(host.conclusion_raw)

    def assert_stopped(self, host, reason, finish, observed, limit):
        self.assertEqual(host.unavailable, dict(finish_reason=finish, unavailable=dict(reason=reason)))
        stops = [b for op, b, _ in host.events if op == 'engine.diagnostic_report' and 'stopping' in b]
        self.assertEqual([b['stopping'] for b in stops],
                         [dict(condition=reason, observed_count=observed, configured_limit=limit)])
        self.assertEqual(stops[0]['diagnostic']['reason'], reason.replace('-', '_'))
        return stops[0]['diagnostic']

    def test_one_cut_off_reply_continues_the_campaign(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                host = self.run_script(codec, 'cut-off')
                self.assert_completed(host)
                asked = message_text(host.model_requests[2]['conversation'][-1])
                limit = host.context_limits['maximum_completion_tokens']
                self.assertIn(f'limit of {limit} tokens', asked)
                self.assertIn('fewer tool calls', asked)

    def test_two_cut_off_replies_in_a_row_stop_the_campaign(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                host = self.run_script(codec, 'cut-off', 'cut-off')
                facts = self.assert_stopped(host, 'model-reply-cut-off', 'harness-error', 2, 2)['facts']
                self.assertEqual(facts['maximum_completion_tokens'], host.context_limits['maximum_completion_tokens'])
                self.assertIn(facts['completion_state'], ('length', 'max_tokens', 'max_output_tokens', 'MAX_TOKENS'))
                self.assertEqual(host.attempt_ids, [])

    def test_one_refusal_keeps_the_scenario_and_is_recorded(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                host = self.run_script(codec, 'refusal')
                self.assert_completed(host)
                before, after = host.model_requests[1], host.model_requests[2]
                self.assertNotEqual(before, after)
                self.assertIn('different technique', message_text(after['conversation'][-1]))
                self.assertEqual(host.task_from_request(after)['active_scenario']['scenario_id'], 'baseline')
                said = message_text(after['conversation'][-2])
                self.assertTrue(said)
                if codec in ('model-codec.json', 'responses-model-codec.json'):
                    self.assertEqual(said, DECLINED)
                (report,) = host.reports('model_refusal')
                generated = [i for op, _, i in host.events if op == 'engine.model_generate']
                self.assertEqual(report['diagnostic']['facts'], dict(scenario_id='baseline',
                    model_operation_id=generated[1], consecutive_refusals=1))
                self.assertNotIn('stopping', report)

    def test_a_complete_reply_restarts_the_refusal_count(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                self.assert_completed(self.run_script(codec, *['refusal'] * 4))
        host = self.run_script('model-codec.json', *['refusal'] * 4, 'text', *['refusal'] * 4)
        self.assert_completed(host)
        self.assertEqual([r['diagnostic']['facts']['consecutive_refusals'] for r in host.reports('model_refusal')],
                         [1, 2, 3, 4, 1, 2, 3, 4])

    def test_five_refusals_in_a_row_stop_the_campaign(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                host = self.run_script(codec, *['refusal'] * 5)
                self.assert_stopped(host, 'model-refusal', 'harness-error', 5, 5)
                self.assertEqual(len(host.reports('model_refusal')), 6)  # Five requests, then the stop.

    def test_no_progress_stop_mentions_the_refusals(self):
        host = self.run_script('model-codec.json', *['text'] * 6, *['refusal'] * 4)
        diagnostic = self.assert_stopped(host, 'no-progress-limit', 'no-useful-next-experiment', 10, 10)
        self.assertEqual(diagnostic['facts'], dict(model_refusals=4))
        # A refusal limit reached on the same turn is the more exact cause.
        host = self.run_script('model-codec.json', *['text'] * 5, *['refusal'] * 5)
        self.assert_stopped(host, 'model-refusal', 'harness-error', 5, 5)

    def test_a_filtered_reply_says_so(self):
        for codec in CODECS:
            if codec == 'anthropic-model-codec.json':
                continue  # This format has no separate filter marker.
            with self.subTest(codec=codec):
                host = self.run_script(codec, 'filtered')
                self.assertIn('completion_state', self.assert_stopped(
                    host, 'model-reply-filtered', 'harness-error', 1, 1)['facts'])

    def test_a_request_too_long_for_the_model_continues_in_a_fresh_conversation(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                host = self.run_script(codec, 'too-long')
                self.assert_completed(host)
                fresh = host.model_requests[2]['conversation']
                self.assertEqual(len(fresh), 1)
                self.assertIn('conversation_checkpoint', message_text(fresh[0]))
                self.assertEqual(host.task_from_request(host.model_requests[2])['active_scenario']['scenario_id'], 'baseline')
                identifiers = [i for op, _, i in host.events if op == 'engine.model_generate']
                self.assertEqual(len(identifiers), len(set(identifiers)))

    def test_a_refused_fresh_conversation_stops_the_campaign(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                host = self.run_script(codec, 'too-long', 'too-long')
                diagnostic = self.assert_stopped(host, 'model-context-exceeded', 'context-limit', 2, 2)
                self.assertEqual(diagnostic['facts'], TOO_LONG)

    def test_later_conversations_stay_below_the_refused_size(self):
        script = ['text'] * 5 + ['too-long'] + ['text'] * 3 + [None] + ['text'] * 6
        host = self.run_script('model-codec.json', *script)
        self.assert_completed(host)
        sizes = [len(_canonical_value(r, 4 << 20)) for r in host.model_requests]
        refused = sizes[6]
        self.assertEqual(refused, max(sizes))
        self.assertTrue(all(size < refused for size in sizes[7:]), sizes)
        fresh = [i for i, r in enumerate(host.model_requests) if len(r['conversation']) == 1]
        self.assertGreater(len([i for i in fresh if i > 7]), 0, 'the conversation was never renewed again')

    def test_an_accepted_size_lifts_the_refused_size(self):
        # A refusal of an already small conversation must not renew every exchange.
        host = self.run_script('model-codec.json', 'too-long')
        self.assert_completed(host)
        self.assertGreater(len(host.model_requests[-1]['conversation']), 1)


if __name__ == '__main__':
    unittest.main()
