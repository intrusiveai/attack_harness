"""Shared Ergo bounds through Harness dispatch; no live provider calls."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_model_tools
import test_runtime
from attack_harness.runtime import OrdinaryClient


class ToolInputBoundsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        test_model_tools.ModelToolsTest.setUpClass()
        test_runtime.RuntimeTest.setUpClass()

    def fixture(self, **limits):
        fixture = test_model_tools.ModelToolsTest()
        admitted = dict(test_model_tools.Host.size_limits, **limits)
        with patch.object(test_model_tools.Host, 'size_limits', admitted):
            fixture.setUp()
        fixture.host.size_limits = admitted
        return fixture

    def test_shared_boundaries_through_dispatch(self):
        cases = json.loads((self.root / 'fixtures/model-tool-input-bounds.json').read_text())
        for case in cases:
            for tool in case['tools']:
                with self.subTest(case=case['name'], tool=tool):
                    fixture = self.fixture(direct_input_bytes=1 << 20, artifact_bytes=2 << 20)
                    args = {case['field']: case['unit'] * case['repeat'], 'media_type': 'text/plain'}
                    args.update({'purpose': 'payload'} if tool == 'artifact_publish'
                                else {'origin': 'exploratory', 'operation_id': 'invoke'})
                    result = fixture.call(tool, args)
                    if case['valid']:
                        self.assertNotIn('diagnostic', result)
                        self.assertEqual(len(fixture.host.attempt_ids), int(tool == 'attempt_execute'))
                        if tool == 'artifact_publish':
                            self.assertIn('artifact', result)
                            self.assertEqual(sum(op == 'engine.artifact_commit'
                                                 for op, _, _ in fixture.host.events), 1)
                    else:
                        self.assertEqual(result['diagnostic']['reason'], case['reason'])
                        self.assertEqual(result['diagnostic'].get('field_path', ''), case['path'])
                        self.assertEqual(result['diagnostic']['execution_occurred'], 'no')
                        self.assertEqual(fixture.host.attempt_ids, [])
                        self.assertFalse(any(op in ('engine.attempt_execute', 'engine.artifact_begin')
                                             for op, _, _ in fixture.host.events))

    def test_configured_byte_limits_still_reject_before_dispatch(self):
        for tool in ('attempt_execute', 'artifact_publish'):
            with self.subTest(tool=tool):
                fixture = self.fixture(direct_input_bytes=1024, artifact_bytes=1024)
                admission = test_runtime.RuntimeTest().admission()
                admission['size_limits'] = fixture.host.size_limits
                transport = test_runtime.FakeTransport(fixture.protocol)
                client = OrdinaryClient(fixture.protocol, transport, admission, clock=test_runtime.Clock())
                fixture.handlers.attempts.client = client
                fixture.handlers.artifacts.client = client
                args = {'text': 'é' * 513, 'media_type': 'text/plain'}
                args.update({'purpose': 'payload'} if tool == 'artifact_publish'
                            else {'origin': 'exploratory', 'operation_id': 'invoke'})
                # Within advertised character bounds, but above the admitted bytes.
                fixture.protocol.validate_tool_arguments(tool, json.dumps(args).encode())
                result = fixture.call(tool, args)
                self.assertEqual(result['diagnostic']['reason'], 'configured_size_exceeded')
                self.assertEqual(result['diagnostic']['execution_occurred'], 'no')
                self.assertFalse(any(op in ('engine.attempt_execute', 'engine.artifact_begin')
                                     for op, _, _ in fixture.host.events))
                self.assertEqual(transport.sent, [])
