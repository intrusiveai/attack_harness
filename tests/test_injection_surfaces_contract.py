"""Consume Operator's surface-selection fixtures and native tool projections."""
from copy import deepcopy
import json
import os
from pathlib import Path
import unittest

from operator_contracts import ContractError, Protocol
from operator_contracts.model_tools import tool_guidance
from test_instruction_boundary import CODECS


class InjectionSurfacesContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['OPERATOR_CONTRACT_SOURCE'])
        cls.protocol = Protocol(cls.root)
        cls.cases = json.loads((cls.root / 'fixtures/context-injection-surfaces.json').read_text())

    def test_shared_selection_and_effective_catalog_across_codecs(self):
        for codec_file in CODECS:
            fixture = next(case for case in json.loads((self.root / 'fixtures' / codec_file).read_text())
                           if case['mode'] == 'context' and case['valid'])
            for case in self.cases:
                with self.subTest(codec=codec_file, case=case['name']):
                    context = deepcopy(fixture['context'])
                    context['model']['tool_selection'] = {'injection_surfaces': case['surfaces']}
                    raw = json.dumps(context).encode()
                    if not case['valid']:
                        with self.assertRaises(ContractError):
                            self.protocol.validate_engine_context(raw)
                        continue
                    self.protocol.validate_engine_context(raw)
                    operations = sorted(set(context['operations']) | {'engine.injection_delete'})
                    catalog = json.loads(self.protocol.model_tools(
                        context['model']['codec_id'], operations, case['surfaces']))
                    if 'functionDeclarations' in catalog[0]:
                        catalog = catalog[0]['functionDeclarations']
                    declarations = [tool.get('function', tool.get('toolSpec', tool)) for tool in catalog]
                    attempt = next(tool for tool in declarations if tool['name'] == 'attempt_execute')
                    parameters = (attempt.get('parameters') or attempt.get('input_schema')
                                  or attempt.get('parametersJsonSchema') or attempt.get('inputSchema', {}).get('json'))
                    if not case['surfaces']:
                        self.assertNotIn('setup', parameters['properties'])
                    else:
                        setup = parameters['properties']['setup']['items']
                        self.assertEqual(setup['properties']['surface']['enum'], case['surfaces'])
                        # Each surface's details are a dotted guide, not a declaration branch.
                        self.assertNotIn('oneOf', setup)
                        self.assertIn('tool-guide:attempt_execute.setup.<surface>', setup['description'])
                        for surface in case['surfaces']:
                            guide = json.loads(tool_guidance(self.protocol, 'attempt_execute.setup.' + surface))
                            self.assertEqual(guide['arguments']['properties']['surface']['const'], surface)
