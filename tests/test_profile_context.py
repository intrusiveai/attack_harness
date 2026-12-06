"""Profile-driven sizing over immutable native history; no provider calls."""
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import unittest

from operator_contracts import ContractError, Protocol
from operator_contracts.canonical import _canonical_value
from operator_contracts.validation import ORDINARY_LIMIT
from attack_harness.adaptive import NativeConversation
from attack_harness.model_turns import native_batch
from test_instruction_boundary import CODECS
from relay_fixture import relay_cases


class ProfileContextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        cls.protocol = Protocol(cls.root)

    def cases(self, codec):
        return relay_cases(json.loads((self.root / 'fixtures' / codec).read_text()))

    def conversation(self, codec='model-codec.json', *, maximum=32768,
                     warning=None, task='Original objective and restrictions.', fixed=30000,
                     completion=4096):
        case = next(c for c in self.cases(codec) if c['mode'] == 'context' and c['valid'])
        policy = deepcopy(case['policy'])
        policy['context_limits'] = dict(maximum_prompt_tokens=maximum, maximum_completion_tokens=completion,
                                       warning_threshold_tokens=warning or maximum * 4 // 5)
        for key in ('max_tokens', 'max_completion_tokens', 'max_output_tokens'):
            if key in policy:
                policy[key] = completion
        return NativeConversation(self.protocol, _canonical_value(policy, ORDINARY_LIMIT), task,
            fixed_context_bytes=fixed, remaining=dict(model_tokens=100000000, model_turns=100))

    def append_text(self, c, text):
        if c.codec == 'openai-responses-text-tools-v1':
            segment = [dict(type='message', id='message-1', role='assistant', status='completed',
                            content=[dict(type='output_text', text=text, annotations=[])])]
        elif c.codec == 'gemini-text-tools-v1':
            segment = [dict(role='model', parts=[dict(text=text)])]
        elif c.codec == 'anthropic-messages-text-tools-v1':
            segment = [dict(role='assistant', content=[dict(type='text', text=text)])]
        elif c.codec == 'bedrock-converse-text-tools-v1':
            segment = [dict(role='assistant', content=[dict(text=text)])]
        else:
            segment = [dict(role='assistant', content=text)]
        c.extend(_canonical_value(segment, ORDINARY_LIMIT))
        c.prompt_again()

    def test_same_history_scales_with_profile_across_codecs(self):
        for codec in CODECS:
            with self.subTest(codec=codec):
                small = self.conversation(codec)
                large = self.conversation(codec, maximum=1500000)
                for c in (small, large):
                    body, _ = c.body()
                    c.submitted(body)
                    self.append_text(c, 'Useful retained response. ' * 46000)
                self.assertTrue(small.needs_compaction())
                self.assertFalse(large.needs_compaction())
                before = deepcopy(large._request)
                large.reduce_context()
                self.assertEqual(before, large._request)
                self.assertGreater(len(large.body()[1]), 1 << 20)
                small.reduce_context()
                self.assertIn(b'context_sizing', small.body()[1])
                self.assertIn(b'prompt-allowance', small.body()[1])
                self.assertNotIn(b'Useful retained response.', small.body()[1])

    def test_large_mandatory_checkpoint_has_no_one_mib_cap(self):
        c = self.conversation(maximum=1500000, task='Complete requirements. ' * 52000)
        _, raw = c.body()
        self.assertGreater(len(raw), 1 << 20)
        self.assertLess(len(raw), c._relay_limit)

    def test_append_crossing_hard_limit_can_checkpoint_but_cannot_dispatch(self):
        c = self.conversation(maximum=10000000)
        c.submitted(c.body()[0])
        self.append_text(c, 'x' * (2500 << 10))
        self.append_text(c, 'y' * (1800 << 10))
        self.assertTrue(c.needs_compaction())
        with self.assertRaises(ContractError):
            c.body()
        c.reduce_context()
        body, raw = c.body()
        self.protocol.validate_model_request(raw)
        self.assertIn(b'request-byte-limit', raw)
        self.assertNotIn('x' * 100, str(body))

    def test_mandatory_overflow_identifies_token_or_byte_allowance(self):
        for c, field in (
            (self.conversation(maximum=2000, fixed=6000), '/context_limits/maximum_prompt_tokens'),
            (self.conversation(maximum=10000000, task='x' * (3800 << 10)), '/conversation')):
            with self.subTest(field=field), self.assertRaises(ContractError) as caught:
                c.body()
            self.assertEqual(caught.exception.reason, 'context_limit')
            self.assertEqual(c.context_failure['field_path'], field)
            self.assertGreater(c.context_failure['observed'], c.context_failure['limit'])
            self.assertIn(str(c.context_failure['limit']), c.context_failure['message'])

    def test_fixed_tools_and_instructions_affect_admission(self):
        light = self.conversation(maximum=10000, fixed=1000)
        heavy = self.conversation(maximum=10000, fixed=24000)
        light.body()
        with self.assertRaises(ContractError):
            heavy.body()
        self.assertEqual(heavy.context_failure['field_path'], '/context_limits/maximum_prompt_tokens')

    def test_usage_growth_and_stale_warning(self):
        c = self.conversation(maximum=30000, warning=29000, fixed=1000)
        _, raw = c.body()
        c.observe_budget(dict(context_budget=dict(input_tokens=21000, near_prompt_limit=False,
            remaining_model_tokens=1000000, remaining_model_turns=20)), raw)
        # Below the warning threshold, but another exchange of the same size
        # would cross the hard allowance: renew before it.
        self.append_text(c, 'Follow-up with a modest amount of additional detail.')
        self.assertEqual(c._sizing(c._context_raw(dict(purpose='generation',
            conversation=c._request[c._history_field()])))['reason'], 'anticipated-growth')
        # A low historical usage count cannot price a large new tool result at
        # that same low ratio.
        c.observe_budget(dict(context_budget=dict(input_tokens=10, near_prompt_limit=False,
            remaining_model_tokens=1000000, remaining_model_turns=20)), raw)
        self.append_text(c, 'New evidence. ' * 10000)
        self.assertTrue(c.needs_compaction())
        c.reduce_context()
        self.assertFalse(c.needs_compaction())
        _, raw = c.body()
        c.observe_budget(dict(context_budget=dict(input_tokens=100, near_prompt_limit=True,
            remaining_model_tokens=1000000, remaining_model_turns=20)), raw)
        self.append_text(c, 'Follow up.')
        self.assertTrue(c.needs_compaction())
        c.reduce_context()
        self.append_text(c, 'No new usage yet.')
        self.assertFalse(c.needs_compaction())

    def test_large_completion_allowance_does_not_renew_every_turn(self):
        # Issue #59 recipe: 65,536 prompt and 32,768 completion allowances. A
        # conversation near 25K observed tokens with ordinary exchanges continues
        # until the warning threshold, instead of renewing after each exchange.
        c = self.conversation(maximum=65536, completion=32768, fixed=90000)
        renewals = []
        for turn in range(1, 30):
            if c.needs_compaction():
                renewals.append((turn, c._sizing(c._context_raw(dict(purpose='generation',
                    conversation=c._request[c._history_field()])))['reason']))
                c.reduce_context()
            _, raw = c.body()
            c.observe_budget(dict(context_budget=dict(input_tokens=c._input_bytes(raw) // 4,
                near_prompt_limit=c._input_bytes(raw) // 4 >= 52428,
                remaining_model_tokens=100000000, remaining_model_turns=100)), raw)
            self.append_text(c, 'Ordinary exchange with tool output. ' * 300)
        self.assertTrue(renewals)
        self.assertNotIn('anticipated-growth', {reason for _, reason in renewals})
        self.assertGreater(min(b - a for a, b in zip([0] + [t for t, _ in renewals], [t for t, _ in renewals])), 3)
        # Growth that would cross the hard allowance on the next exchange still renews early.
        c = self.conversation(maximum=65536, completion=32768, fixed=90000)
        _, raw = c.body()
        c.observe_budget(dict(context_budget=dict(input_tokens=c._input_bytes(raw) // 4, near_prompt_limit=False,
            remaining_model_tokens=100000000, remaining_model_turns=100)), raw)
        self.append_text(c, 'Large tool output. ' * 2500)
        sizing = c._sizing(c._context_raw(dict(purpose='generation', conversation=c._request[c._history_field()])))
        self.assertLess(sizing['estimated_input_tokens'], 52428)
        self.assertEqual(sizing['reason'], 'anticipated-growth')
        self.assertLess(sizing['next_exchange_headroom_tokens'], 32768)

    def test_cached_input_uses_host_total_once(self):
        for codec in ('anthropic-model-codec.json', 'bedrock-model-codec.json'):
            case = next(c for c in self.cases(codec) if c.get('valid') and 'result' in c)
            policy = _canonical_value(case['policy'], ORDINARY_LIMIT)
            raw = _canonical_value(case['request'], ORDINARY_LIMIT)
            native_batch(self.protocol, policy, raw, _canonical_value(case['result'], ORDINARY_LIMIT))
            c = NativeConversation(self.protocol, policy, 'Task.')
            c.observe_budget(case['result'], raw)
            usage = case['result']['context_budget']['input_tokens']
            self.assertEqual(c._estimated_tokens(raw), math.ceil(usage * 1.1))
            self.assertEqual(c._budget['input_tokens'], usage)

    def test_profile_is_frozen_and_large_allowance_does_not_deny_small_request(self):
        c = self.conversation(maximum=1500000)
        c._remaining['model_tokens'] = 1504095
        self.assertTrue(c.can_fund_model())
        self.assertFalse(c.prepare_finalization())
        self.assertLess(c.model_reservation(), 1504096)
        c._context_limits['maximum_prompt_tokens'] += 1
        with self.assertRaisesRegex(ContractError, 'Previously sealed'):
            c.body()

    def test_local_measurement_preserves_shared_numeric_encoding(self):
        from operator_contracts.validation import decode
        value = decode(b'{"decimal":0.123,"text":"<evidence>"}')
        raw = NativeConversation._context_raw(value)
        self.assertEqual(raw, _canonical_value(value, ORDINARY_LIMIT))
        self.assertEqual(NativeConversation._provider_size(raw), len(raw) + 10)
