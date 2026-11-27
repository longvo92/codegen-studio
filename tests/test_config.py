"""Portable config and CLI behavior across the optional YAML boundary."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from compare_tool import config
from compare_tool.main import main

try:
    import yaml  # noqa: F401
except ImportError:
    yaml = None


LEGACY = "schema_version: 1\ncompare:\n  skip_var_renames: true\n  exit_zero: true\n  exclude: ['*.bak']\n"


@unittest.skipUnless(yaml, 'PyYAML not installed')
class TestConfig(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'settings.yaml'

    def test_roundtrip_and_atomic_rejection(self):
        value = config.defaults()
        value['appearance']['language'] = 'vi'
        value['compare']['exclude'] = ['*.bak']
        value['compare']['file_formats'] = [{'name': 'C', 'masks': ['*.c', '*.h'], 'rules': [
            {'name': 'example', 'type': 'replace', 'pattern': 'abc'},
            {'name': 'banner', 'type': 'line', 'pattern': '^// gen'},
            {'name': 'tool', 'type': 'block', 'start': 'BEGIN', 'end': 'END'}]}]
        value['display']['muted_rules'] = ['example']
        value['code_check']['policy']['exceptions'] = [
            {'rule': 'orphan_access', 'reason': 'Đã kiểm tra', 'file': 'a.c'}]
        config.save(self.path, value)
        self.assertEqual(config.load(self.path), value)
        old = self.path.read_bytes()
        value['report']['max_diff_lines'] = -1
        with self.assertRaises(ValueError):
            config.save(self.path, value)
        self.assertEqual(self.path.read_bytes(), old)

    def test_repair_section_defaults_types_and_example(self):
        self.assertEqual(config.defaults()['repair'], {'codegen_root': '', 'xsd': ''})
        value = config.defaults()
        value['repair'].update(codegen_root='../work/codegen', xsd='C:/schema/AUTOSAR_00047.xsd')
        config.save(self.path, value)
        self.assertEqual(config.load(self.path)['repair'], value['repair'])
        for bad in ({'codegen_root': 3}, {'xsd': None}, {'unknown': ''}):
            with self.subTest(bad=bad):
                candidate = config.defaults()
                candidate['repair'] = dict(candidate['repair'], **bad)
                with self.assertRaises(ValueError):
                    config.validate(candidate)
        example = Path(__file__).resolve().parents[1] / 'examples' / 'app-settings.yaml'
        self.assertEqual(config.load(example)['repair'], config.defaults()['repair'])

    def test_bad_schema_duplicate_and_unknown_fields(self):
        for content in ('schema_version: 3\n', 'schema_version: 1\nschema_version: 1\n',
                        'schema_version: 1\nunknown: true\n', 'schema_version: 2\nunknown: true\n'):
            with self.subTest(content=content):
                self.path.write_text(content, encoding='utf-8')
                with self.assertRaises(ValueError):
                    config.load(self.path)

    def test_retired_keys_load_silently_and_are_dropped_on_save(self):
        self.path.write_text(LEGACY, encoding='utf-8')
        loaded = config.load(self.path)
        self.assertEqual(loaded['compare']['exclude'], ['*.bak'])
        self.assertNotIn('skip_var_renames', loaded['compare'])
        self.assertNotIn('exit_zero', loaded['compare'])
        config.save(self.path, loaded)
        text = self.path.read_text(encoding='utf-8')
        self.assertNotIn('skip_var_renames', text)
        self.assertNotIn('exit_zero', text)
        self.assertEqual(config.load(self.path), loaded)

    def test_retired_key_only_counts_in_its_own_section(self):
        for content in ('schema_version: 1\nexit_zero: true\n',
                        'schema_version: 1\nreport:\n  exit_zero: true\n',
                        'schema_version: 1\ncompare:\n  skip_var_rename: true\n'):
            with self.subTest(content=content):
                self.path.write_text(content, encoding='utf-8')
                with self.assertRaises(ValueError):
                    config.load(self.path)

    def test_retired_keys_are_errors_in_a_schema_2_file(self):
        for content in ('schema_version: 2\ncompare:\n  exit_zero: true\n',
                        'schema_version: 2\ncompare:\n  skip_var_renames: true\n',
                        'schema_version: 2\ncompare:\n  custom_rules: []\n'):
            with self.subTest(content=content):
                self.path.write_text(content, encoding='utf-8')
                with self.assertRaises(ValueError):
                    config.load(self.path)

    def test_schema_1_custom_rules_upgrade_to_file_formats(self):
        self.path.write_text(
            "schema_version: 1\ncompare:\n  custom_rules:\n"
            "    - {name: a, pattern: 'X[0-9]', extensions: [c, h]}\n"
            "    - {name: b, pattern: 'Y[0-9]', replacement: Y, extensions: [c, h]}\n"
            "    - {name: c, pattern: 'Z[0-9]'}\n", encoding='utf-8')
        loaded = config.load(self.path)
        self.assertEqual(loaded['schema_version'], 2)
        self.assertNotIn('custom_rules', loaded['compare'])
        formats = loaded['compare']['file_formats']
        self.assertEqual([f['masks'] for f in formats], [['*.c', '*.h'], ['*']])
        self.assertEqual([[r['name'] for r in f['rules']] for f in formats], [['a', 'b'], ['c']])
        config.save(self.path, loaded)
        text = self.path.read_text(encoding='utf-8')
        self.assertIn('schema_version: 2', text)
        self.assertNotIn('custom_rules', text)
        self.assertEqual(config.load(self.path), loaded)

    def test_a_file_without_a_version_is_schema_1(self):
        self.path.write_text(
            "compare:\n  exit_zero: true\n  custom_rules:\n"
            "    - {name: a, pattern: 'X[0-9]'}\n    - {name: a, pattern: 'Y[0-9]'}\n",
            encoding='utf-8')
        loaded = config.load(self.path)
        self.assertEqual(loaded['schema_version'], 2)
        # a repeated name used to be accepted: both rules keep applying
        rules = loaded['compare']['file_formats'][0]['rules']
        self.assertEqual([r['name'] for r in rules], ['a', 'a (2)'])
        self.assertEqual([r['pattern'] for r in rules], ['X[0-9]', 'Y[0-9]'])
        self.path.write_text('compare:\n  bogus: 1\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            config.load(self.path)

    def test_save_section_upgrades_a_schema_1_file(self):
        self.path.write_text("schema_version: 1\ncompare:\n  custom_rules:\n"
                             "    - {name: a, pattern: 'X[0-9]'}\n", encoding='utf-8')
        store = config.SettingsStore(self.path)
        self.assertTrue(store.save_section('display', {'muted_rules': ['a']}))
        text = self.path.read_text(encoding='utf-8')
        self.assertIn('schema_version: 2', text)
        self.assertNotIn('custom_rules', text)
        saved = config.load(self.path)
        self.assertEqual(saved['display']['muted_rules'], ['a'])
        self.assertEqual(saved['compare']['file_formats'][0]['rules'][0]['name'], 'a')

    def test_invalid_rules_are_rejected(self):
        legacy = "schema_version: 1\ncompare:\n  custom_rules:\n    - ITEM\n"
        for item in ("{name: a, pattern: '('}", "{name: a, pattern: 'x*'}", "{name: a}",
                     "{name: a, pattern: x1, bogus: 1}", "{pattern: x1}"):
            with self.subTest(item=item):
                self.path.write_text(legacy.replace('ITEM', item), encoding='utf-8')
                with self.assertRaises(ValueError):
                    config.load(self.path)
        bad = config.defaults()
        for formats in ('x', [{'name': 'C', 'masks': []}], [{'name': 'C', 'masks': ['a/b']}],
                        [{'name': 'C', 'masks': ['*'], 'rules': [
                            {'name': 'a', 'type': 'block', 'start': 'S'}]}],
                        [{'name': 'C', 'masks': ['*'], 'rules': [
                            {'name': 'a', 'pattern': 'x1'}, {'name': 'a', 'pattern': 'y1'}]}]):
            with self.subTest(formats=formats):
                bad['compare']['file_formats'] = formats
                with self.assertRaises(ValueError):
                    config.validate(bad)
        for muted in ('a', [''], [1]):
            with self.subTest(muted=muted):
                bad = config.defaults()
                bad['display']['muted_rules'] = muted
                with self.assertRaises(ValueError):
                    config.validate(bad)

    def test_settings_layer_and_example_files(self):
        root = Path(__file__).resolve().parents[1] / 'examples'
        value = config.defaults()
        value['compare']['file_formats'] = [{'name': 'C', 'masks': ['*.c'], 'rules': [
            {'name': 'a', 'pattern': 'x1'}]}]
        layer = config.settings_layer(config.validate(value))
        self.assertEqual((layer.source, layer.label), ('settings', 'settings'))
        self.assertEqual(layer.formats[0].rules[0].name, 'a')
        self.assertEqual(config.settings_layer(config.defaults()).formats, ())
        from compare_tool import userrules
        formats, warnings = userrules.load(root / 'rules.json', strict=True)
        self.assertEqual(warnings, [])
        self.assertEqual({r.type for f in formats for r in f.rules}, {'replace', 'line', 'block'})
        self.assertEqual(config.load(root / 'app-settings.yaml')['compare']['file_formats'], [])

    def test_store_loads_defaults_and_rejects_an_invalid_file(self):
        self.assertEqual(config.SettingsStore(self.path).config, config.defaults())
        self.path.write_text('schema_version: 1\nbogus: 1\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            config.SettingsStore(self.path)

    def test_store_recovering_refuses_save_until_recovered(self):
        self.path.write_text('schema_version: 1\nbogus: 1\n', encoding='utf-8')
        store = config.SettingsStore(self.path, recovering=True)
        self.assertEqual(store.config, config.defaults())
        value = config.defaults()
        value['appearance']['language'] = 'vi'
        with self.assertRaises(ValueError):
            store.save(value)
        self.assertFalse(store.save_section('display', {'comment': False}))
        self.assertIn('bogus', self.path.read_text(encoding='utf-8'))
        store.save(value, recover=True)
        self.assertFalse(store.recovering)
        self.assertEqual(config.load(self.path)['appearance']['language'], 'vi')
        self.assertEqual(store.config['appearance']['language'], 'vi')

    def test_store_save_section_writes_only_that_section(self):
        value = config.defaults()
        value['compare']['exclude'] = ['*.bak']
        config.save(self.path, value)
        store = config.SettingsStore(self.path)
        store.config['compare']['exclude'] = ['launch-override']   # --exclude
        self.assertTrue(store.save_section('display', {'comment': False}))
        self.assertEqual(store.config['compare']['exclude'], ['launch-override'])
        self.assertFalse(store.config['display']['comment'])
        saved = config.load(self.path)
        self.assertEqual(saved['compare']['exclude'], ['*.bak'])
        self.assertFalse(saved['display']['comment'])

    def test_store_stored_ignores_launch_overrides(self):
        self.assertEqual(config.SettingsStore(self.path).stored(), config.defaults())
        value = config.defaults()
        value['compare']['arxml_only'] = True
        config.save(self.path, value)
        store = config.SettingsStore(self.path)
        store.config['compare']['arxml_only'] = False   # a launch override
        self.assertTrue(store.stored()['compare']['arxml_only'])
        self.path.write_text('schema_version: 1\nbogus: 1\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            store.stored()
        store.recovering = True
        self.assertEqual(store.stored(), config.defaults())

    def test_store_failed_write_leaves_the_settings_in_use(self):
        store = config.SettingsStore(self.path)
        before = config.defaults()
        changed = config.defaults()
        changed['appearance']['language'] = 'vi'
        with mock.patch.object(config, 'save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                store.save(changed)
            self.assertFalse(store.save_section('appearance', {'language': 'vi'}))
        self.assertEqual(store.config, before)

    def test_cli_loads_retired_keys_silently(self):
        self.path.write_text(LEGACY, encoding='utf-8')
        output = Path(self.temp.name) / 'resolved.yaml'
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(main(['--config', str(self.path), '--export-config', str(output)]), 0)
        self.assertEqual(err.getvalue(), '')
        written = output.read_text(encoding='utf-8')
        self.assertNotIn('exit_zero', written)
        self.assertNotIn('skip_var_renames', written)

    def test_unquoted_off_remains_policy_severity(self):
        self.path.write_text('schema_version: 1\ncode_check:\n  policy:\n'
                             '    rules:\n      orphan_access: off\n', encoding='utf-8')
        self.assertEqual(config.load(self.path)['code_check']['policy']['rules']['orphan_access'], 'off')

    def test_cli_precedence_and_export(self):
        value = config.defaults()
        value['compare']['exclude'] = ['*.c']
        value['compare']['arxml_only'] = True
        config.save(self.path, value)
        output = Path(self.temp.name) / 'resolved.yaml'
        self.assertEqual(main(['--config', str(self.path), '--exclude', '*.h',
                               '--no-arxml-only', '--export-config', str(output)]), 0)
        result = config.load(output)
        self.assertEqual(result['compare']['exclude'], ['*.h'])
        self.assertFalse(result['compare']['arxml_only'])
        self.assertEqual(main(['--config', str(self.path), '--clear-exclude',
                               '--export-config', str(output)]), 0)
        self.assertEqual(config.load(output)['compare']['exclude'], [])

    def test_viewer_ignores_cli_only_compare_setting(self):
        value = config.defaults()
        value['compare']['check_consistency'] = True
        config.save(self.path, value)
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            self.assertEqual(main(['--qt', '--config', str(self.path)]), 0)
        self.assertTrue(launch.call_args.kwargs['app_config']['compare']['check_consistency'])

    def test_current_ignores_saved_report_limit_but_rejects_explicit_limit(self):
        value = config.defaults()
        value['report']['max_diff_lines'] = 50
        value['code_check']['policy']['no_rte_expected'] = 'Standalone C source'
        config.save(self.path, value)
        current = Path(self.temp.name) / 'current'
        current.mkdir()
        (current / 'standalone.c').write_text('int a;\n', encoding='utf-8')
        args = ['--check-current', str(current), '--config', str(self.path)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0)
        self.assertIn('CURRENT:', output.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as exc:
            main(args + ['--max-diff-lines', '50'])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn('--check-current cannot be combined with --max-diff-lines', errors.getvalue())

    def test_export_resolves_both_supported_rules_file_shapes(self):
        config.save(self.path, config.defaults())
        source = Path(self.temp.name) / 'rules.json'
        output = Path(self.temp.name) / 'resolved.yaml'
        rules = [{'name': 'build stamp', 'pattern': 'STAMP_[0-9]+'}]
        for payload in (rules, {'rules': rules}):
            with self.subTest(payload=payload):
                source.write_text(json.dumps(payload), encoding='utf-8')
                self.assertEqual(main(['--config', str(self.path), '--rules', str(source),
                                       '--export-config', str(output)]), 0)
                formats = config.load(output)['compare']['file_formats']
                self.assertEqual(formats, [{'name': 'All files', 'masks': ['*'], 'rules': [
                    {'name': 'build stamp', 'type': 'replace', 'pattern': 'STAMP_[0-9]+'}]}])

    def test_plain_cli_never_reads_personal_settings(self):
        old = Path(self.temp.name) / 'old'
        new = Path(self.temp.name) / 'new'
        old.mkdir()
        new.mkdir()
        (old / 'a.c').write_text('int a;\n', encoding='utf-8')
        (new / 'a.c').write_text('int a;\n', encoding='utf-8')
        with mock.patch('compare_tool.config.settings_path', side_effect=AssertionError('personal settings read')):
            self.assertEqual(main([str(old), str(new), '--no-report']), 0)


if __name__ == '__main__':
    unittest.main()
