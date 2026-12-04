"""Controlled host accounting and native Harness dispatch, not a tokenizer."""
from copy import deepcopy
import json
import os
from pathlib import Path
import unittest

from operator_contracts import Protocol, ContractError
from operator_contracts.canonical import _canonical_value
from reservation_fixture import model_denial
import test_finalization_capacity as capacity
from test_vertical_slice import Reply


class EstimatedHost(capacity.BudgetHost):
    provider_calls = 0

    def request(self, operation, body, *, operation_id):
        if operation != 'engine.model_generate':
            return super().request(operation, body, operation_id=operation_id)
        step = self.steps[self.model_turn]
        if step.get('denied'):
            self.events.append((operation, deepcopy(body), operation_id))
            self.model_requests.append(deepcopy(body))
            self.model_turn += 1
            result = Reply({})
            result.error = model_denial(self.tokens, required=200000)
            return result
        self.provider_calls += 1
        result = super().request(operation, body, operation_id=operation_id)
        budget = result.result['context_budget']
        reservation = dict(method='cl100k-json-4k-v1', estimated_input_tokens=500,
                           buffer_tokens=100, input_tokens=600)
        if step.get('fallback'):
            reservation = dict(method='maximum-input-fallback', estimated_input_tokens=0,
                buffer_tokens=0, input_tokens=self.maximum_prompt, fallback_reason='counting_timeout')
        budget.update(reservation=reservation, reserved_tokens=reservation['input_tokens']+4096,
            remaining_model_tokens=max(0,self.tokens), budget_overrun_tokens=max(0,-self.tokens),
            remaining_prompt_tokens=self.maximum_prompt-budget['input_tokens'],
            near_prompt_limit=budget['input_tokens'] >= self.maximum_prompt*4//5)
        return result


class EstimatedReservationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        cls.protocol = Protocol(cls.root)

    def campaign(self, tokens, steps, **kwargs):
        fixture = capacity.FinalizationCapacityTest()
        fixture.protocol = self.protocol
        return fixture.run_campaign(tokens,20,steps,host_class=EstimatedHost,**kwargs)

    def test_shared_reservation_vectors_are_consumed_unchanged(self):
        for case in json.loads((self.root/'fixtures/model-reservations.json').read_text()):
            with self.subTest(case=case['name']):
                args = [json.dumps(case[k]).encode() for k in ('model','request','result')]
                if case['valid']:
                    self.protocol.validate_model_exchange(*args)
                else:
                    with self.assertRaises(ContractError):
                        self.protocol.validate_model_exchange(*args)

    def test_large_profile_small_workflow_and_usage_above_and_below_estimate(self):
        draft = dict(capacity.FINISH, summary='Observed response; objective remains inconclusive.',
            objectives=[dict(objective_id='objective-marker',outcome='inconclusive',
                summary='Only external evidence inspected.',attempts=['execution-1'],observations=['observation-1'])])
        host, _, c, result, _ = self.campaign(200000,[
            dict(calls=[('invoke','attempt_execute',capacity.ATTEMPT)],usage=(6000,100)),
            dict(calls=[('read','observation_read',dict(observation='observation-1'))]),
            dict(calls=[('finish','finish',draft)]),
        ],maximum_prompt=500000)
        self.assertEqual(len(host.attempt_ids),1)
        self.assertEqual(host.provider_calls,3)
        self.assertEqual(result['assessment_state'],'committed')
        self.assertFalse(c._finalizing)
        self.assertEqual(c._remaining['model_tokens'],200000-6100-240)
        self.assertEqual(c._budget['reserved_tokens'],4696)

    def test_denial_retains_host_facts_and_prior_repair_without_retry(self):
        host, dispatcher, c, result, _ = self.campaign(120000,[
            dict(calls=[('invoke','attempt_execute',capacity.ATTEMPT)]),
            dict(calls=[('read','observation_read',dict(observation='observation-1'))]),
            dict(calls=[('bad','finish',dict(capacity.FINISH,observations=[]))]),
            dict(denied=True),
        ])
        self.assertEqual(host.provider_calls,3)
        self.assertEqual(len(host.model_requests),4)
        self.assertEqual(len(host.attempt_ids),1)
        self.assertEqual(result['assessment_state'],'unavailable')
        self.assertIsNotNone(dispatcher.repair)
        reports=[body for op,body,_ in host.events if op=='engine.diagnostic_report']
        self.assertEqual(reports[-2]['diagnostic']['reason'],'finish_repair_unresolved')
        terminal=reports[-1]
        self.assertEqual(terminal['diagnostic']['facts'],c.model_admission_facts)
        self.assertEqual(terminal['stopping']['budget'],c.model_admission_failure)
        self.assertNotIn('tool_call_id',terminal)
        self.assertNotIn('field_path',terminal['diagnostic'])
        self.assertFalse(c.can_fund_model())

    def test_exhaustion_keeps_valid_finish_or_closes_without_more_generation(self):
        for usage in ((5880,120),(10000,20)):
            for finish in (False,True):
                with self.subTest(usage=usage,finish=finish):
                    calls = [('finish','finish',capacity.FINISH)] if finish else [('blocked','attempt_execute',capacity.ATTEMPT)]
                    host, _, c, result, _ = self.campaign(6000,[dict(calls=calls,usage=usage)],max_calls=1)
                    self.assertEqual(host.provider_calls,1)
                    self.assertEqual(len(host.attempt_ids),0)
                    self.assertEqual(c._remaining['model_tokens'],0)
                    self.assertEqual(c._budget['budget_overrun_tokens'],max(0,sum(usage)-6000))
                    self.assertEqual(result['assessment_state'],'committed' if finish else 'unavailable')
                    if not finish:
                        terminal=[b for op,b,_ in host.events if op=='engine.diagnostic_report'][-1]
                        self.assertEqual(terminal['diagnostic']['reason'],'model_token_budget_exhausted')
                        self.assertEqual(terminal['diagnostic']['facts']['consumed'],524288-6000+sum(usage))
                        self.assertNotIn('stopping',terminal)  # No invented next-request reservation.

    def test_counting_fallback_is_retained_as_unavailable_estimate(self):
        host, _, c, result, _ = self.campaign(120000,[dict(calls=[('finish','finish',capacity.FINISH)],fallback=True)])
        self.assertEqual(result['assessment_state'],'committed')
        self.assertEqual(c._budget['reservation']['fallback_reason'],'counting_timeout')
        self.assertEqual(c._budget['reserved_tokens'],36864)
        self.assertEqual(c._remaining['model_tokens'],119880)
        self.assertGreater(c.model_reservation(),4096)
