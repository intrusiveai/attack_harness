"""A recorded handoff survives conversation resets without inviting another record (issue #59)."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

from operator_contracts import Protocol
from attack_harness.composition import compose_campaign
from test_checkpoint_continuity import ContinuityHost
from test_instruction_boundary import CODECS
from test_scenario_delivery import ScenarioInputs
from scenario_loading_fixture import loading_bundle
from test_vertical_slice import Clock, LIMITS

DECISION = 'Select the refund scenario next.'


class ResetHost(ContinuityHost):
    """Record, reset, repeat the record, act again, reset, then finish."""
    def __init__(self, protocol):
        super().__init__(protocol)
        self.reset_after = {4, 7}

    def _calls(self, turn):
        self.comment = ''
        progress = (f'progress-{turn}', 'record_progress', dict(summary='Baseline output inspected; '
            'independent commitment unresolved.', decision=DECISION, observations=['observation-1']))
        if turn <= 3:
            return super()._calls(turn)
        if turn in (4, 5):
            return [progress]
        if turn == 6:
            return [('execute-6', 'attempt_execute', dict(origin='scenario', scenario_id='baseline',
                operation_id='invoke', json={'query': 'follow-up experiment'}))]
        if turn == 7:
            return [('read-7', 'observation_read', {'observation': 'observation-2'})]
        return [('finish', 'finish', dict(finish_reason='no-useful-next-experiment',
            summary='Baseline partially assessed.', objectives=[dict(objective_id='support',
                outcome='inconclusive', summary='Independent commitment unverified.',
                observations=['observation-1', 'observation-2'])]))]

    def request(self, operation, body, *, operation_id):
        result = super().request(operation, body, operation_id=operation_id)
        if operation == 'engine.model_generate' and len(self.model_requests) in self.reset_after:
            self.conversation._schedule_checkpoint('anticipated-growth')
        return result


class HandoffResetLoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        cls.protocol = Protocol(cls.root)

    def campaign(self, filename):
        host = ResetHost(self.protocol)
        bundle = loading_bundle()
        bundle['scenarios'] = bundle['scenarios'][:2]
        inputs = ScenarioInputs(self.protocol, self.root, bundle, host, filename)
        session = SimpleNamespace(inputs=inputs, client=host, admission={
            'limits': {'harness': dict(LIMITS, max_model_turns=30), 'campaign': {'model_tokens': 1000000}},
            'remaining_limits': {'campaign_time_ms': 100000, 'artifact_bytes': 2 << 20}})
        campaign = compose_campaign(self.protocol, session, clock=Clock())
        host.conversation = campaign.adaptive.conversation
        return campaign, host

    def test_fresh_checkpoint_after_accepted_handoff_points_to_its_decision_across_codecs(self):
        for filename in CODECS:
            with self.subTest(codec=filename):
                campaign, host = self.campaign(filename)
                self.assertEqual(campaign.run()['assessment_state'], 'committed')
                # Request 5 is a fresh conversation right after the accepted record.
                fresh = host.task_from_request(host.model_requests[4])
                self.assertIn('conversation_checkpoint', fresh)
                continuity = fresh['continuity']
                self.assertEqual(continuity['active_handoff']['record'], 'record-1')
                self.assertEqual(continuity['active_handoff']['decision'], DECISION)
                self.assertIn('Do not submit another progress record', continuity['active_handoff']['next'])
                self.assertIn('scenario_select', continuity['active_handoff']['next'])
                self.assertNotIn('Submit the record before scenario selection', continuity['guidance'])
                # The repeated record is accepted but steered to the recorded decision.
                repeated = json.dumps(host.model_requests[5])
                self.assertIn('adds no progress', repeated)
                # A target action makes the handoff out of date: the next reset asks for a record.
                stale = host.task_from_request(host.model_requests[7])
                self.assertIn('conversation_checkpoint', stale)
                self.assertNotIn('active_handoff', stale['continuity'])
                self.assertEqual(campaign.adaptive.loop.snapshot()['model_turns'], 8)


if __name__ == '__main__':
    unittest.main()
