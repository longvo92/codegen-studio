"""Code Check status model and finding categories (codegen error / rule violation)."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from compare_tool import consistency, serialize
from compare_tool.main import main
from tests.test_delivery_consistency import arxml, component, runnable

CODEGEN_RULES = {'no_matching_port_dataelement', 'missing_access_point_in_arxml',
                 'inconsistent_arxml_access_mode', 'access_mode_mismatch', 'orphan_access'}
POLICY_RULES = {'forbidden_rte_api', 'forbidden_function', 'nvm_package', 'dem_package'}


class TestRuleCategory(unittest.TestCase):
    def test_every_checker_rule_has_exactly_one_category(self):
        self.assertEqual(set(consistency.RULE_CATEGORY), set(consistency._CHECKER_RULES))
        self.assertEqual(set(consistency.RULE_CATEGORY),
                         set(consistency.load_checker_config(None)['rules']))
        self.assertEqual({r for r, c in consistency.RULE_CATEGORY.items()
                          if c == consistency.CODEGEN}, CODEGEN_RULES)
        self.assertEqual({r for r, c in consistency.RULE_CATEGORY.items()
                          if c == consistency.RULE}, POLICY_RULES)

    def test_scan_and_input_findings_are_neither_category(self):
        for reason in ('CONSISTENCY_SCAN_ERROR', 'CONSISTENCY_INPUT_INCOMPLETE'):
            self.assertEqual(consistency.finding_category({'reason': reason}), consistency.INPUT)

    def test_unknown_reason_is_an_error_not_a_guess(self):
        with self.assertRaises(KeyError):
            consistency.finding_category({'reason': 'SOMETHING_NEW'})


class TestStatusAndCategory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'current'
        self.root.mkdir()

    def write(self, name, text):
        (self.root / name).write_text(text, encoding='utf-8')

    def fixture(self, code='void Ctrl_Step(void) { Rte_Read_Speed_Value(); }', body=None):
        self.write('Ctrl.c', code)
        self.write('Ctrl.arxml', arxml(body or component('Ctrl', runnable())))

    def check(self, config=None, **kwargs):
        return consistency.current_tree_check(self.root, config, **kwargs)

    def test_former_exception_causes_are_a_plain_pass(self):
        # each cause used to give PASS WITH EXCEPTIONS; all are PASS, exit 0,
        # and the cause stays visible on the result
        cases = []
        self.fixture('void helper(void) { Rte_Read_Speed_Value(); }\n'
                     'void Ctrl_Step(void) { Rte_Read_Speed_Value(); helper(); }')
        cases.append(('ignored coverage', self.check(), lambda c: c.ignored_coverage))
        self.fixture()
        cases.append(('ignore regex', self.check(ignore_access_port_regex='^Unused_'),
                      lambda c: c.notes))
        self.fixture('void Ctrl_Step(void) { Rte_Read_Speed_Value(); Rte_Read_Unknown_Value(); }')
        config = consistency.load_checker_config(None)
        config['rules']['no_matching_port_dataelement'] = 'skip'
        cases.append(('skipped rule', self.check(config), lambda c: c.skipped_findings))
        config = consistency.load_checker_config(None)
        config['exceptions'] = [{'rule': 'no_matching_port_dataelement', 'file': 'Ctrl.c',
                                 'reason': 'Reviewed: platform port'}]
        cases.append(('scoped exception', self.check(config), lambda c: c.exemptions))
        for name, check, evidence in cases:
            with self.subTest(cause=name):
                self.assertEqual(check.status, 'PASS')
                self.assertEqual(check.exit_code, 0)
                self.assertTrue(evidence(check))
        skipped = cases[2][1].skipped_findings
        self.assertEqual({f['category'] for f in skipped}, {'codegen'})

    def test_every_finding_carries_its_category(self):
        self.fixture('void Ctrl_Step(void) { Rte_IRead_Ctrl_Step_Speed_Value(); '
                     'Rte_Read_Unknown_Value(); banned(); }')
        config = consistency.load_checker_config(None)
        config['forbidden_rte_prefixes'] = ['Rte_IRead_']
        config['forbidden_functions'] = ['banned']
        check = self.check(config)
        self.assertEqual(check.status, 'FAIL')
        by_reason = {f['reason']: f['category'] for f in check.findings}
        self.assertEqual(by_reason['NO_MATCHING_PORT_DATAELEMENT'], 'codegen')
        self.assertEqual(by_reason['FORBIDDEN_RTE_API'], 'rule')
        self.assertEqual(by_reason['FORBIDDEN_FUNCTION'], 'rule')
        for finding in check.findings:
            self.assertEqual(finding['category'],
                             consistency.RULE_CATEGORY[finding['reason'].lower()])
        self.write('Broken.arxml', '<AUTOSAR>')
        broken = self.check(config)
        self.assertEqual(broken.status, 'INCOMPLETE')
        self.assertIn('input', {f['category'] for f in broken.findings})

    def test_terminal_json_and_sarif_show_the_category(self):
        self.fixture('void Ctrl_Step(void) { Rte_Read_Unknown_Value(); banned(); }')
        policy = self.base / 'policy.json'
        config = consistency.load_checker_config(None)
        config['forbidden_functions'] = ['banned']
        policy.write_text(json.dumps(config), encoding='utf-8')
        out_json, out_sarif = self.base / 'out.json', self.base / 'out.sarif'
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = main(['--check-current', str(self.root), '--consistency-config', str(policy),
                         '--json', str(out_json), '--sarif', str(out_sarif)])
        self.assertEqual(code, 1)
        text = output.getvalue()
        self.assertRegex(text, r'\[FAIL\] NO_MATCHING_PORT_DATAELEMENT Ctrl\.c:1 \(codegen error\)')
        self.assertRegex(text, r'\[FAIL\] FORBIDDEN_FUNCTION Ctrl\.c:1 \(rule violation\)')
        self.assertNotIn('PASS WITH EXCEPTIONS', text)
        block = json.loads(out_json.read_text(encoding='utf-8'))['current_check']
        self.assertEqual(block['schema'], serialize.CURRENT_SCHEMA)
        self.assertEqual({f['rule']: f['category'] for f in block['findings']},
                         {'NO_MATCHING_PORT_DATAELEMENT': 'codegen', 'FORBIDDEN_FUNCTION': 'rule',
                          'ORPHAN_ACCESS': 'codegen'})
        self.assertTrue(all('category' not in f['data'] for f in block['findings']))
        results = json.loads(out_sarif.read_text(encoding='utf-8'))['runs'][0]['results']
        categories = {r['ruleId']: r['properties']['category'] for r in results
                      if r['ruleId'].startswith('current/')}
        self.assertEqual(categories, {'current/NO_MATCHING_PORT_DATAELEMENT': 'codegen',
                                      'current/FORBIDDEN_FUNCTION': 'rule',
                                      'current/ORPHAN_ACCESS': 'codegen'})


    def test_input_findings_are_typed_in_terminal_json_and_sarif(self):
        self.fixture()
        self.write('Broken.arxml', '<AUTOSAR>')
        out_json, out_sarif = self.base / 'out.json', self.base / 'out.sarif'
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = main(['--check-current', str(self.root),
                         '--json', str(out_json), '--sarif', str(out_sarif)])
        self.assertEqual(code, 2)
        self.assertRegex(output.getvalue(),
                         r'\[FAIL\] CONSISTENCY_SCAN_ERROR Broken\.arxml \(input error\)')
        block = json.loads(out_json.read_text(encoding='utf-8'))['current_check']
        self.assertIn({'rule': 'CONSISTENCY_SCAN_ERROR', 'category': 'input'},
                      [{'rule': f['rule'], 'category': f['category']} for f in block['findings']])
        results = json.loads(out_sarif.read_text(encoding='utf-8'))['runs'][0]['results']
        self.assertIn('input', [r['properties']['category'] for r in results
                                if r['ruleId'] == 'current/CONSISTENCY_SCAN_ERROR'])


if __name__ == '__main__':
    unittest.main()
