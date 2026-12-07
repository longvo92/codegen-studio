"""Which front end an argv selects. Qt-free: only the argument parser runs,
so this passes on a headless box with no PySide6 installed.

The rule matters twice -- ``main`` uses it to pick the front end and the
frozen entry point uses it to decide whether to hide the console window -- so
it is tested once, here.
"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from compare_tool.main import main, viewer_requested
from compare_tool.textreport import diagnostic_lines


def quiet(fn, *a):
    """Run something that makes argparse print a usage error, without the
    usage text landing in the test output."""
    with redirect_stderr(io.StringIO()):
        return fn(*a)


class TestViewerRequested(unittest.TestCase):
    def test_no_arguments_opens_the_viewer(self):
        # double-clicking the exe lands here
        self.assertTrue(viewer_requested([]))

    def test_both_folders_run_the_terminal_compare(self):
        self.assertFalse(viewer_requested(['old', 'new']))

    def test_qt_flag_views_folders_given_on_the_command_line(self):
        self.assertTrue(viewer_requested(['--qt', 'old', 'new']))
        self.assertTrue(viewer_requested(['--viewer', 'old', 'new']))

    def test_one_folder_opens_the_viewer_waiting_for_the_other(self):
        self.assertTrue(viewer_requested(['old']))

    def test_cli_flags_do_not_count_as_folders(self):
        self.assertTrue(viewer_requested(['--arxml-only']))
        self.assertTrue(viewer_requested(['--report', 'out.html']))
        self.assertFalse(viewer_requested(['old', 'new', '--arxml-only']))

    def test_consistency_flag_is_cli_only_and_keeps_the_console(self):
        self.assertFalse(viewer_requested(['--check-consistency']))
        self.assertFalse(viewer_requested(['--qt', '--check-consistency']))

    def test_help_and_bad_usage_keep_the_console(self):
        # both print to stdout; hiding the console would swallow the message
        self.assertFalse(viewer_requested(['--help']))
        self.assertFalse(viewer_requested(['-h']))
        self.assertFalse(quiet(viewer_requested, ['--no-such-flag']))


class TestThemeFlag(unittest.TestCase):
    def _parse(self, argv):
        from compare_tool.main import _parser
        return _parser().parse_args(argv)

    def test_cli_html_defaults_to_dark(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old, new = root / 'old', root / 'new'
            old.mkdir()
            new.mkdir()
            for folder in (old, new):
                (folder / 'sample.c').write_text('int value = 0;\n', encoding='utf-8')
            out = root / 'report.html'
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(old), str(new), '--report', str(out)]), 0)
            self.assertIn('<html data-theme="dark">', out.read_text(encoding='utf-8'))

    def test_light_is_accepted(self):
        self.assertEqual(self._parse(['old', 'new', '--theme', 'light']).theme,
                         'light')

    def test_an_unknown_scheme_is_a_usage_error_not_a_silent_fallback(self):
        # on the command line a typo should be told, not guessed at; the
        # fallback in theme.normalize is for values read back from a file
        with self.assertRaises(SystemExit):
            quiet(self._parse, ['old', 'new', '--theme', 'puce'])

    def test_the_flag_does_not_count_as_a_folder(self):
        self.assertTrue(viewer_requested(['--theme', 'light']))
        self.assertFalse(viewer_requested(['old', 'new', '--theme', 'light']))


class TestSideNameFlags(unittest.TestCase):
    """``--baseline-name`` / ``--current-name``.

    A pipeline stages the previous codegen into a fixed scratch directory, so
    the report header reads `BASELINE cg_temp` -- the name of the mechanism,
    not of the build being compared.
    """

    def _parse(self, argv):
        from compare_tool.main import _parser
        return _parser().parse_args(argv)

    def test_both_default_to_none_so_the_folder_name_is_used(self):
        args = self._parse(['old', 'new'])
        self.assertIsNone(args.baseline_name)
        self.assertIsNone(args.current_name)

    def test_the_names_are_read_off_the_command_line(self):
        args = self._parse(['old', 'new', '--baseline-name', 'build 4821',
                            '--current-name', 'PR 312'])
        self.assertEqual(args.baseline_name, 'build 4821')
        self.assertEqual(args.current_name, 'PR 312')

    def test_a_name_does_not_count_as_a_folder(self):
        # the value follows the flag, so argv still holds two positionals only
        # when two folders were really given
        self.assertTrue(viewer_requested(['--baseline-name', 'x']))
        self.assertFalse(viewer_requested(['old', 'new', '--baseline-name', 'x']))


class TestZipArguments(unittest.TestCase):
    """A ``.zip`` may stand in for either folder: it is unpacked, compared and
    the temp copy removed, all transparently."""

    def _zip(self, root, name, files):
        import zipfile
        path = root / name
        with zipfile.ZipFile(path, 'w') as zf:
            for arc, text in files.items():
                zf.writestr(arc, text)
        return path

    def test_two_zips_compare_and_label_by_file_name(self):
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        old = self._zip(tmp, 'baseline.zip',
                        {'gen/m.c': 'void f(void)\n{\n  x = 1;\n}\n'})
        new = self._zip(tmp, 'current.zip',
                        {'gen/m.c': 'void f(void)\n{\n  x = 2;\n}\n'})
        report = tmp / 'out.html'
        with redirect_stdout(io.StringIO()):
            code = main([str(old), str(new), '--report', str(report)])
        self.assertEqual(code, 1)  # a real change was found
        page = report.read_text(encoding='utf-8')
        # the header names the zips, not the temp folder they were unpacked to
        self.assertIn('baseline.zip', page)
        self.assertIn('current.zip', page)

    def test_temp_extraction_is_cleaned_up(self):
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        old = self._zip(tmp, 'a.zip', {'gen/m.c': 'int a;\n'})
        new = self._zip(tmp, 'b.zip', {'gen/m.c': 'int a;\n'})
        made = tmp / 'extract_here'
        made.mkdir()
        with mock.patch('compare_tool.main.tempfile.mkdtemp',
                        return_value=str(made)):
            with redirect_stdout(io.StringIO()):
                main([str(old), str(new), '--report', str(tmp / 'o.html')])
        self.assertFalse(made.exists(), 'zip extraction temp dir was left behind')

    def test_the_viewer_gets_zip_paths_and_refuses_a_missing_folder(self):
        # the window unpacks sources itself: the launch hands over the paths
        import tempfile
        from pathlib import Path
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        old = self._zip(tmp, 'a.zip', {'gen/m.c': 'int a;\n'})
        new = self._zip(tmp, 'b.zip', {'gen/m.c': 'int b;\n'})
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            self.assertEqual(main(['--qt', str(old), str(new)]), 0)
        self.assertEqual(launch.call_args.args[:2], (str(old), str(new)))
        self.assertNotIn('temporary_root', launch.call_args.kwargs)
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            with self.assertRaises(SystemExit) as caught:
                quiet(main, ['--qt', str(tmp / 'missing'), str(new)])
        self.assertEqual(caught.exception.code, 2)
        launch.assert_not_called()

    def test_an_unreadable_zip_is_a_fatal_usage_error(self):
        # a valid but empty archive: recognised as a zip, but nothing to
        # compare -- must exit loudly, never fall through to an empty folder
        import tempfile
        import zipfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        empty = tmp / 'empty.zip'
        with zipfile.ZipFile(empty, 'w'):
            pass
        with self.assertRaises(SystemExit):
            quiet(main, [str(empty), str(tmp), '--report', str(tmp / 'o.html')])


class TestNoReport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = self.root / 'old'
        self.new = self.root / 'new'
        self.old.mkdir()
        self.new.mkdir()

    def _file(self, root, rel, text):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def _run(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(self.old), str(self.new), '--no-report', *flags])
        return code, out.getvalue(), err.getvalue()

    def test_no_report_generation_or_existing_report_changes(self):
        stale = self.root / 'compare_report.html'
        stale.write_text('existing report', encoding='utf-8')
        for side in (self.old, self.new):
            self._file(side, 'same.c', 'int value = 1;\n')
        before = sorted(self.root.rglob('*'))
        with mock.patch('compare_tool.main.default_report_name', return_value=str(stale)), \
                mock.patch('compare_tool.main.write_report') as report:
            code, output, errors = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(errors, '')
        self.assertIn('Diagnostics:', output)
        self.assertIn('File summary:', output)
        self.assertIn('(no differences or compare errors)', output)
        self.assertNotIn('same.c [identical]', output)
        self.assertIn('No extracted AUTOSAR/A2L changes.', output)
        self.assertNotIn('Report written:', output)
        self.assertEqual(stale.read_text(encoding='utf-8'), 'existing report')
        self.assertEqual(sorted(self.root.rglob('*')), before)
        report.assert_not_called()

    def test_file_summary_includes_non_identical_verdicts_without_hunk_details(self):
        pairs = {
            'model/changed.c': ('int value = 1;\n', 'int value = 2;\n'),
            'model/same.h': ('int same;\n', 'int same;\n'),
            'comment.c': ('int c; // old\n', 'int c; // new\n'),
            'noise.c': ('int n;\n', 'int  n;\n'),
        }
        for rel, (old, new) in pairs.items():
            self._file(self.old, rel, old)
            self._file(self.new, rel, new)
        self._file(self.old, 'removed.txt', 'removed')
        self._file(self.new, 'added.txt', 'new')
        (self.new / 'bad.txt').write_bytes(b'\xff\xfe\x41')
        code, output, _ = self._run()
        self.assertEqual(code, 2)
        for name, status in (('changed.c', 'real-change'),
                             ('comment.c', 'comment-only'), ('noise.c', 'ignorable-only'),
                             ('removed.txt', 'deleted'), ('added.txt', 'added'),
                             ('bad.txt', 'error')):
            self.assertIn('{} [{}]'.format(name, status), output)
        self.assertNotIn('same.h [identical]', output)
        self.assertNotIn('Folder tree:', output)
        self.assertIn('COMPARE INCOMPLETE', output)
        self.assertNotIn('int value', output)
        self.assertNotIn('hunk 1:', output)
        self.assertNotIn('BASELINE line', output)

    def test_autosar_and_a2l_summaries_use_the_scan(self):
        from compare_tool.textreport import summary_lines
        from compare_tool.scanner import scan, summarize
        fixture = Path(__file__).parent / 'fixtures' / 'demo'
        self.old, self.new = fixture / 'old', fixture / 'new'
        results = scan(self.old, self.new)
        code, output, _ = self._run()
        self.assertEqual(code, 1)
        for heading in ('ARXML interfaces:', 'AUTOSAR behavior:',
                        'RTE access points:', 'A2L objects:'):
            self.assertIn(heading, output)
        self.assertIn('Overview:', output)
        self.assertIn('Model / SWC', output)
        self.assertIn('Files', output)
        self.assertIn('AUTOSAR changes', output)
        expected_rows = (
            'Ctrl            2 Modified             +1 Port | ~1 Event | +1 RTE',
            'NoiseDemo       4 Modified  1 Deleted  '
            '+1/-1 Interface | -1 Characteristic | +1 Measurement',
            'PedalMap        3 Modified             +1 Port | +1 Characteristic',
            'SpeedCtrl       1 Modified  1 Added    -',
            'StaleGen        2 Modified             +1 Port | +1 Characteristic',
            'TorqueLimiter   2 Modified             -',
            'Shared / other  No functional change   -',
        )
        for row in expected_rows:
            self.assertIn(row, output)
        self.assertLess(output.index('Overview:'), output.index('Diagnostics:'))
        for line in summary_lines(results, summarize(results)):
            if not line.startswith('  MODIFIED'):
                self.assertIn(line, output)

    def test_flat_scan_has_no_model_overview_or_folder_tree(self):
        for side in (self.old, self.new):
            self._file(side, 'same.c', 'int same;\n')
        code, output, _ = self._run()
        self.assertEqual(code, 0)
        self.assertNotIn('Overview:', output)
        self.assertNotIn('Folder tree:', output)
        self.assertIn('Diagnostics:', output)

    def test_report_consistency_warnings_remain_visible_in_terminal(self):
        from compare_tool.report import consistency_advisories
        from compare_tool.scanner import scan
        fixture = Path(__file__).parent / 'fixtures' / 'demo'
        self.old, self.new = fixture / 'old', fixture / 'new'
        advisories = consistency_advisories(scan(self.old, self.new))
        code, output, _ = self._run()
        self.assertEqual(code, 1)
        self.assertTrue(any('generated C did not' in msg for _, msg in advisories))
        self.assertTrue(any('review dependencies and generation records' in msg for _, msg in advisories))
        for model, message in advisories:
            self.assertIn('!! {}: {}'.format(model, message), output)

    def test_current_tree_check_is_opt_in_and_fail_always_sets_exit_one(self):
        c_text = '''void Step(void)
{
  (void)Rte_Read_Speed_Value();
}
'''
        arxml = '''<AUTOSAR><RUNNABLE-ENTITY>
<SHORT-NAME>Step</SHORT-NAME>
<DATA-READ-ACCESSS><VARIABLE-ACCESS>
<PORT-PROTOTYPE-REF>/Ports/Speed</PORT-PROTOTYPE-REF>
<TARGET-DATA-PROTOTYPE-REF>/Data/Value</TARGET-DATA-PROTOTYPE-REF>
</VARIABLE-ACCESS></DATA-READ-ACCESSS>
</RUNNABLE-ENTITY></AUTOSAR>'''
        for side in (self.old, self.new):
            self._file(side, 'Step.c', c_text)
            self._file(side, 'Step.arxml', arxml)
        code, output, errors = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(errors, '')
        self.assertNotIn('Current tree:', output)
        code, output, errors = self._run('--check-consistency')
        self.assertEqual(code, 1)
        self.assertEqual(errors, '')
        self.assertIn('Consistency check:', output)
        self.assertIn('[FAIL] ACCESS_MODE_MISMATCH Step.c:3', output)
        self.assertIn('FAIL findings set exit code 1', output)

    def test_consistency_scan_error_sets_exit_two(self):
        for side in (self.old, self.new):
            self._file(side, 'Step.c', 'void Step(void)\n{\n}\n')
            self._file(side, 'Step.arxml', '<AUTOSAR>')
        code, output, errors = self._run('--check-consistency')
        self.assertEqual(code, 2)
        self.assertEqual(errors, '')
        self.assertIn('[FAIL] CONSISTENCY_SCAN_ERROR Step.arxml', output)

    def test_invalid_consistency_regex_is_a_usage_error(self):
        for side in (self.old, self.new):
            self._file(side, 'Step.c', 'void Step(void)\n{\n}\n')
        with self.assertRaises(SystemExit) as raised:
            quiet(main, [str(self.old), str(self.new), '--no-report',
                         '--check-consistency',
                         '--ignore-access-port-regex', '['])
        self.assertEqual(raised.exception.code, 2)

    def test_consistency_options_require_the_enable_flag(self):
        config = self.root / 'consistency.yaml'
        config.write_text('rules:\n  orphan_access: warn\n', encoding='utf-8')
        for option in (('--consistency-config', str(config)),
                       ('--ignore-access-port-regex', '^Bsw_')):
            with self.subTest(option=option), self.assertRaises(SystemExit) as raised:
                quiet(main, [str(self.old), str(self.new), '--no-report', *option])
            self.assertEqual(raised.exception.code, 2)

    def test_filters_and_no_report_work_together(self):
        self._file(self.old, 'model.c', 'int value = 1;\n')
        self._file(self.new, 'model.c', 'int value = 2;\n')
        self._file(self.new, 'model.arxml', '<AUTOSAR/>\n')
        self._file(self.new, 'skip.a2l', '/begin PROJECT P ""\n/end PROJECT\n')
        code, output, _ = self._run('--arxml-only', '--exclude', 'skip.a2l')
        self.assertEqual(code, 1)
        self.assertIn('model.arxml [added]', output)
        self.assertNotIn('model.c', output)
        self.assertNotIn('skip.a2l [', output)
        self.assertIn('Excludes: skip.a2l', output)
        self.assertNotIn('report written', output)

    def test_exit_codes_are_clean_real_change_and_incomplete(self):
        self.assertEqual(self._run()[0], 0)
        self._file(self.new, 'added.txt', 'new')
        self.assertEqual(self._run()[0], 1)
        (self.new / 'bad.txt').write_bytes(b'\xff\xfe\x41')
        self.assertEqual(self._run()[0], 2)

    def test_removed_flags_are_usage_errors(self):
        for flag in ('--exit-zero', '--skip-var-renames', '--no-exit-zero',
                     '--no-skip-var-renames'):
            with self.subTest(flag=flag):
                with self.assertRaises(SystemExit) as raised:
                    quiet(main, ['old', 'new', '--no-report', flag])
                self.assertEqual(raised.exception.code, 2)

    def test_empty_scan_is_explicit(self):
        code, output, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn('Paths: 0 scanned', output)
        self.assertIn('(no differences or compare errors)', output)
        self.assertIn('Summary: 0 modified', output)

    def test_json_and_sarif_remain_opt_in(self):
        self._file(self.new, 'added.txt', 'new')
        json_path, sarif_path = self.root / 'scan.json', self.root / 'scan.sarif'
        code, _, _ = self._run('--json', str(json_path), '--sarif', str(sarif_path))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(json_path.read_text(encoding='utf-8'))['exit_code'], code)
        self.assertEqual(json.loads(sarif_path.read_text(encoding='utf-8'))['version'], '2.1.0')
        self.assertEqual(list(self.root.glob('*.html')), [])

    def test_no_report_always_includes_diagnostics_without_hunk_details(self):
        self._file(self.old, 'model.c', 'int value = 1;\n')
        self._file(self.new, 'model.c', 'int value = 2;\n')
        code, output, errors = self._run('--exclude', '*.tmp')
        self.assertEqual(code, 1)
        self.assertEqual(errors, '')
        self.assertIn('Diagnostics:', output)
        self.assertIn('Scope: all matched files', output)
        self.assertIn('Excludes: *.tmp', output)
        self.assertIn('Hunk classification:', output)
        self.assertIn('real: 1', output)
        self.assertIn('model.c [real-change] ruleset=c; text; '
                      '1 hunk(s): real=1', output)
        self.assertNotIn('hunk 1:', output)
        self.assertNotIn('int value =', output)

    def test_rules_are_applied_and_variable_swaps_stay_real(self):
        # the removed rename quick check used to fold this hunk
        self._file(self.old, 'model.cpp', 'out = input_a;\n')
        self._file(self.new, 'model.cpp', 'out = input_b;\n')
        code, output, _ = self._run()
        self.assertEqual(code, 1)
        self.assertIn('model.cpp [real-change]', output)
        self._file(self.old, 'stamp.txt', 'Build 100\n')
        self._file(self.new, 'stamp.txt', 'Build 101\n')
        rules = self.root / 'rules.json'
        rules.write_text(json.dumps([{'name': 'build-stamp', 'pattern': r'Build \d+',
                                      'extensions': ['.txt']}]), encoding='utf-8')
        code, output, _ = self._run('--rules', str(rules))
        self.assertIn('stamp.txt [ignorable-only]', output)

    def test_invalid_combinations_keep_console_and_raise_usage_error(self):
        for argv in (['--no-report'], ['old', '--no-report'],
                     ['old', 'new', '--no-report', '--qt'],
                     ['old', 'new', '--no-report', '--report', 'out.html'],
                     ['--diagnostics'], ['old', '--diagnostics'],
                     ['old', 'new', '--diagnostics', '--qt']):
            with self.subTest(argv=argv):
                self.assertFalse(quiet(viewer_requested, argv))
                with self.assertRaises(SystemExit) as raised:
                    quiet(main, argv)
                self.assertEqual(raised.exception.code, 2)

    def test_zip_sources_and_side_labels(self):
        import zipfile
        for name in ('baseline.zip', 'current.zip'):
            with zipfile.ZipFile(self.root / name, 'w') as archive:
                archive.writestr('gen/same.c', 'int same;\n')
        self.old, self.new = self.root / 'baseline.zip', self.root / 'current.zip'
        code, output, _ = self._run('--baseline-name', 'build 100', '--current-name', 'build 101')
        self.assertEqual(code, 0)
        self.assertIn('BASELINE: build 100', output)
        self.assertIn('CURRENT:  build 101', output)
        self.assertIn('Sources: BASELINE zip; CURRENT zip', output)
        self.assertNotIn('same.c [identical]', output)


def _formats(*formats):
    return {'version': 2, 'file_formats': list(formats)}


class TestCustomRulesCli(unittest.TestCase):
    """`--config` (personal settings) and `--rules` (project file) add up."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old, self.new = self.root / 'old', self.root / 'new'
        self.old.mkdir()
        self.new.mkdir()

    def _file(self, root, rel, text):
        (root / rel).write_text(text, encoding='utf-8')

    def _rules(self, document, name='rules.json'):
        path = self.root / name
        path.write_text(json.dumps(document), encoding='utf-8')
        return str(path)

    def _run(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(self.old), str(self.new), '--no-report', *flags])
        return code, out.getvalue(), err.getvalue()

    def _settings(self, formats, name='settings.yaml'):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest('PyYAML not installed')
        from compare_tool import config
        value = config.defaults()
        value['compare']['file_formats'] = formats
        path = self.root / name
        config.save(path, value)
        return str(path)

    def test_global_and_project_rules_both_apply(self):
        for root, stamp, tool in ((self.old, 'Build 100', 'T-1'), (self.new, 'Build 101', 'T-2')):
            self._file(root, 'stamp.txt', stamp + '\n')
            self._file(root, 'tool.log', 'id ' + tool + '\n')
        settings = self._settings([{'name': 'text', 'masks': ['*.txt'],
                                    'rules': [{'name': 'build', 'pattern': r'Build \d+'}]}])
        rules = self._rules(_formats({'name': 'logs', 'masks': ['*.log'], 'rules': [
            {'name': 'tool-id', 'pattern': r'T-\d'}]}))
        code, output, errors = self._run('--config', settings, '--rules', rules)
        self.assertEqual((code, errors), (0, ''))
        self.assertIn('stamp.txt [ignorable-only]', output)
        self.assertIn('tool.log [ignorable-only]', output)
        self.assertIn('Custom noise rules: build, tool-id', output)
        self.assertIn('Custom rules: build 1 hunk(s) in 1 file(s); tool-id 1 hunk(s) in 1 file(s)',
                      output)
        self.assertIn('custom (build): 1', output)
        self.assertIn('stamp.txt [ignorable-only] ruleset=plain; text; 1 hunk(s): custom (build)=1',
                      output)
        code, _, _ = self._run('--config', settings)
        self.assertEqual(code, 1)   # without the project file tool.log is a real change

    def test_a_conflicting_name_warns_and_the_project_noise_stays_real(self):
        self._file(self.old, 'a.txt', 'Build 1\n')
        self._file(self.new, 'a.txt', 'Build 2\n')
        self._file(self.old, 'b.log', 'id T-1\n')
        self._file(self.new, 'b.log', 'id T-2\n')
        settings = self._settings([{'name': 'text', 'masks': ['*.txt'],
                                    'rules': [{'name': 'stamp', 'pattern': r'Build \d+'}]}])
        rules = self._rules(_formats({'name': 'logs', 'masks': ['*.log'], 'rules': [
            {'name': 'stamp', 'pattern': r'T-\d'}]}))
        code, output, errors = self._run('--config', settings, '--rules', rules)
        self.assertEqual(code, 1)
        self.assertIn("!! custom rules: rule 'stamp' from", errors)
        self.assertIn('the name is already used by settings', errors)
        self.assertIn('b.log [real-change]', output)
        self.assertIn('a.txt [ignorable-only]', output)

    def test_an_identical_rule_in_both_layers_is_not_a_conflict(self):
        document = _formats({'name': 'text', 'masks': ['*.txt'],
                             'rules': [{'name': 'stamp', 'pattern': r'Build \d+'}]})
        self._file(self.old, 'a.txt', 'Build 1\n')
        self._file(self.new, 'a.txt', 'Build 2\n')
        settings = self._settings(document['file_formats'])
        code, _, errors = self._run('--config', settings, '--rules', self._rules(document))
        self.assertEqual((code, errors), (0, ''))

    def test_an_unterminated_block_is_a_visible_note_and_never_a_verdict(self):
        self._file(self.old, 'm.c', 'int a;\n// BEGIN\nx\n// END\nint b;\n')
        self._file(self.new, 'm.c', 'int a;\n// BEGIN\ny\nint b;\n')
        rules = self._rules(_formats({'name': 'c', 'masks': ['*.c'], 'rules': [
            {'name': 'tool', 'type': 'block', 'start': 'BEGIN', 'end': 'END'}]}))
        out_json = self.root / 'out.json'
        code, output, _ = self._run('--rules', rules, '--json', str(out_json))
        self.assertEqual(code, 1)
        self.assertIn('Custom rules not applied:', output)
        self.assertIn('!! m.c (CURRENT): tool -- ', output)
        doc = json.loads(out_json.read_text(encoding='utf-8'))
        entry = next(f for f in doc['files'] if f['path'] == 'm.c')
        self.assertEqual([(s['rule'], s['side']) for s in entry['rule_skips']],
                         [('tool', 'CURRENT')])
        self.assertTrue(entry['rule_skips'][0]['reason'])
        self.assertEqual(doc['exit_code'], code)

    def test_json_describes_rules_and_tags_custom_hunks(self):
        self._file(self.old, 'a.txt', 'Build 1\n')
        self._file(self.new, 'a.txt', 'Build 2\n')
        rules = self._rules(_formats({'name': 'text', 'masks': ['*.txt', '*.log'], 'rules': [
            {'name': 'stamp', 'pattern': r'Build \d+', 'replacement': 'Build'}]}))
        out_json = self.root / 'out.json'
        self.assertEqual(self._run('--rules', rules, '--json', str(out_json))[0], 0)
        doc = json.loads(out_json.read_text(encoding='utf-8'))
        self.assertEqual(doc['settings']['custom_rules'], [{
            'name': 'stamp', 'type': 'replace', 'format': 'text', 'masks': ['*.txt', '*.log'],
            'source': 'project', 'pattern': r'Build \d+', 'replacement': 'Build'}])
        hunks = doc['files'][0]['hunks']
        self.assertEqual([(h['kind'], h['rule']) for h in hunks], [('custom', 'stamp')])
        self.assertNotIn('rule_skips', doc['files'][0])

    def test_a_bad_rules_file_is_a_usage_error_but_a_bad_item_is_a_warning(self):
        broken = self.root / 'broken.json'
        broken.write_text('{not json', encoding='utf-8')
        for content in ('{not json', '{"version": 3, "file_formats": []}', '"text"'):
            broken.write_text(content, encoding='utf-8')
            with self.subTest(content=content), self.assertRaises(SystemExit) as raised:
                self._run('--rules', str(broken))
            self.assertEqual(raised.exception.code, 2)
        with self.assertRaises(SystemExit):
            self._run('--rules', str(self.root / 'missing.json'))
        rules = self._rules(_formats({'name': 'c', 'masks': ['*.c'], 'rules': [
            {'name': 'bad', 'pattern': '('}, {'name': 'good', 'pattern': 'x1'}]}))
        code, output, errors = self._run('--rules', rules)
        self.assertEqual(code, 0)
        self.assertIn("!! custom rules: rule 'bad'", errors)
        self.assertIn('Custom noise rules: good', output)

    def test_export_config_merges_settings_and_project_formats(self):
        settings = self._settings([{'name': 'text', 'masks': ['*.txt'],
                                    'rules': [{'name': 'stamp', 'pattern': r'Build \d+'}]}])
        rules = self._rules(_formats({'name': 'text', 'masks': ['*.log'], 'rules': [
            {'name': 'tool-id', 'pattern': r'T-\d'}]}))
        out = self.root / 'resolved.yaml'
        self.assertEqual(main(['--config', settings, '--rules', rules,
                               '--export-config', str(out)]), 0)
        from compare_tool import config
        formats = config.load(out)['compare']['file_formats']
        self.assertEqual([(f['name'], f['masks']) for f in formats],
                         [('text', ['*.txt']), ('text (project)', ['*.log'])])
        clash = self._rules(_formats({'name': 'logs', 'masks': ['*.log'], 'rules': [
            {'name': 'stamp', 'pattern': r'T-\d'}]}), 'clash.json')
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            main(['--config', settings, '--rules', clash, '--export-config', str(self.root / 'x.yaml')])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('--rules cannot be exported', err.getvalue())
        self.assertFalse((self.root / 'x.yaml').exists())

    def test_export_keeps_a_rule_enabled_in_the_project_that_is_disabled_in_the_settings(self):
        settings = self._settings([{'name': 'text', 'masks': ['*.txt'], 'enabled': False,
                                    'rules': [{'name': 'stamp', 'pattern': r'Build \d+'}]}])
        rules = self._rules(_formats({'name': 'text', 'masks': ['*.txt'], 'rules': [
            {'name': 'stamp', 'pattern': r'Build \d+'}]}))
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            main(['--config', settings, '--rules', rules,
                  '--export-config', str(self.root / 'x.yaml')])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('--rules cannot be exported', err.getvalue())

    def test_a_legacy_rules_file_loses_nothing(self):
        # unknown fields were ignored and a repeated name applied both rules
        for root, text in ((self.old, 'Build 1 T-1\n'), (self.new, 'Build 2 T-2\n')):
            (root / 'a.txt').write_text(text, encoding='utf-8')
        rules = self._rules([{'name': 'r', 'pattern': r'Build \d', 'comment': 'stamps'},
                             {'name': 'r', 'pattern': r'T-\d'}])
        code, output, _ = self._run('--rules', rules)
        self.assertEqual(code, 0)
        self.assertIn('Custom noise rules: r, r (2)', output)

    def test_the_viewer_gets_the_project_layer_and_its_warnings(self):
        rules = self._rules(_formats({'name': 'c', 'masks': ['*.c'], 'rules': [
            {'name': 'bad', 'pattern': '('}, {'name': 'good', 'pattern': 'x1'}]}))
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch, \
                redirect_stderr(io.StringIO()):
            self.assertEqual(main(['--qt', '--rules', rules]), 0)
        kwargs = launch.call_args.kwargs
        self.assertEqual(kwargs['project_rules'].source, 'project')
        self.assertEqual([r.name for f in kwargs['project_rules'].formats for r in f.rules], ['good'])
        self.assertEqual(len(kwargs['rules_warnings']), 1)
        self.assertNotIn('user_rules', kwargs)
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            self.assertEqual(main(['--qt']), 0)
        self.assertIsNone(launch.call_args.kwargs['project_rules'])


class TestVersionFlag(unittest.TestCase):
    def test_version_prints_the_package_version_and_exits_zero(self):
        from compare_tool import __version__
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(out):
            main(['--version'])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn(__version__, out.getvalue())


class TestDiagnosticLines(unittest.TestCase):
    def test_reports_settings_hunks_moves_renames_and_errors(self):
        class Rule:
            name = 'build-stamp'

        results = {
            'a.c': {
                'status': 'real-change', 'binary': False,
                'hunks': [
                    {'kind': 'real', 'old_range': [1, 2], 'new_range': [1, 2]},
                    {'kind': 'moved', 'old_range': [5, 7], 'new_range': [5, 5],
                     'moved_to': 20},
                ],
                'renames': {'old_name': 'new_name'},
                'notes': ['review this file'],
            },
            'moved/new.c': {
                'status': 'added', 'binary': False, 'hunks': [], 'renames': {},
                'notes': [], 'moved_from': 'old/new.c',
                'move_similarity': 0.925, 'move_status': 'comment-only',
            },
            'bad.arxml': {
                'status': 'error', 'binary': False, 'hunks': [], 'renames': {},
                'notes': ['compare failed: PermissionError'],
            },
            'same.h': {
                'status': 'identical', 'binary': False, 'hunks': [],
                'renames': {}, 'notes': [],
            },
        }
        text = '\n'.join(diagnostic_lines(
            results, arxml_only=True, exclude=('generated/*',),
            user_rules=(Rule(),),
            source_kinds=('zip', 'folder')))
        self.assertIn('Sources: BASELINE zip; CURRENT folder', text)
        self.assertIn('Scope: ARXML/XML/A2L only', text)
        self.assertIn('Custom noise rules: build-stamp', text)
        self.assertNotIn('quick check', text)
        self.assertIn('Paths: 4 scanned; 2 with differences; 1 not compared', text)
        self.assertIn('Hunk classification: 2 total', text)
        self.assertIn('moved: 1', text)
        self.assertIn('a.c [real-change] ruleset=c; text; '
                      '2 hunk(s): real=1, moved=1; 1 rename(s); '
                      'notes: review this file', text)
        self.assertIn('move from BASELINE old/new.c (92.5%, comment-only)', text)
        self.assertIn('notes: compare failed: PermissionError', text)
        self.assertNotIn('hunk 1:', text)
        self.assertNotIn('same.h', text)


class TestTkinterPanelIsGone(unittest.TestCase):
    def test_gui_flag_is_rejected(self):
        self.assertFalse(quiet(viewer_requested, ['--gui']))
        with self.assertRaises(SystemExit):
            quiet(main, ['--gui'])

    def test_the_module_is_not_shipped(self):
        with self.assertRaises(ImportError):
            __import__('compare_tool.gui')

    def test_removed_diagnostics_flag_is_rejected(self):
        self.assertFalse(quiet(viewer_requested, ['--diagnostics']))
        with self.assertRaises(SystemExit):
            quiet(main, ['old', 'new', '--diagnostics'])


DEMO_NEW = Path(__file__).parent / 'fixtures' / 'demo' / 'new'


def _run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:  # argparse usage error
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _terminal_counts(text):
    return {tag: sum(1 for line in text.splitlines()
                     if line.startswith('  !! [{}]'.format(tag)))
            for tag in ('FAIL', 'WARN', 'UNCHECKED')}


class TestCurrentMachineOutputAgreement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.json = self.tmp / 'out.json'
        self.sarif = self.tmp / 'out.sarif'

    def _check_current(self, root=DEMO_NEW):
        return _run_cli('--check-current', str(root), '--json', str(self.json),
                        '--sarif', str(self.sarif))

    def test_check_current_accepts_json_and_sarif(self):
        code, out, _ = self._check_current()
        self.assertEqual(code, 1)
        doc = json.loads(self.json.read_text(encoding='utf-8'))
        self.assertEqual(doc['kind'], 'current-check')
        self.assertEqual(doc['schema'], 1)
        self.assertEqual(doc['exit_code'], code)
        self.assertEqual(doc['current_check']['exit_code'], code)
        self.assertEqual(doc['current_check']['status'], 'FAIL')
        self.assertTrue(doc['settings']['check_consistency'])
        self.assertIn('JSON written', out)
        self.assertIn('SARIF written', out)

    def test_terminal_counts_equal_json_counts_and_sarif_results(self):
        _, out, _ = self._check_current()
        block = json.loads(self.json.read_text(encoding='utf-8'))['current_check']
        terminal = _terminal_counts(out)
        self.assertEqual(terminal['FAIL'], 3)
        by_severity = {}
        for item in block['findings']:
            by_severity[item['severity']] = by_severity.get(item['severity'], 0) + 1
        self.assertEqual(terminal['FAIL'], by_severity.get('fail', 0))
        self.assertEqual(terminal['WARN'], by_severity.get('warn', 0))
        self.assertEqual(terminal['UNCHECKED'], len(block['unchecked']))
        self.assertEqual(terminal['UNCHECKED'], block['coverage']['unchecked'])
        results = json.loads(self.sarif.read_text(encoding='utf-8'))['runs'][0]['results']
        self.assertEqual(len(results), len(block['findings']) + len(block['unchecked']))
        for result in results:
            self.assertEqual(result['ruleId'], 'current/NO_MATCHING_PORT_DATAELEMENT')
            self.assertEqual(result['level'], 'error')
            self.assertIsInstance(
                result['locations'][0]['physicalLocation']['region']['startLine'], int)

    def test_missing_current_exits_2_and_writes_no_json(self):
        code, _, _ = _run_cli('--check-current', str(self.tmp / 'nope'),
                              '--json', str(self.json), '--sarif', str(self.sarif))
        self.assertEqual(code, 2)
        self.assertFalse(self.json.exists())
        self.assertFalse(self.sarif.exists())

    def test_empty_current_is_not_reported_clean(self):
        empty = self.tmp / 'empty'
        empty.mkdir()
        code, _, _ = self._check_current(empty)
        self.assertEqual(code, 2)
        doc = json.loads(self.json.read_text(encoding='utf-8'))
        self.assertEqual(doc['exit_code'], 2)
        self.assertNotEqual(doc['current_check']['status'], 'PASS')

    def test_unwritable_json_path_exits_2(self):
        directory = self.tmp / 'adir'
        directory.mkdir()
        code, _, err = _run_cli('--check-current', str(DEMO_NEW), '--json', str(directory))
        self.assertEqual(code, 2)
        self.assertIn('MACHINE OUTPUT NOT WRITTEN', err)

    def test_comparison_unwritable_json_path_exits_2(self):
        directory = self.tmp / 'adir'
        directory.mkdir()
        old = self.tmp / 'o'
        new = self.tmp / 'n'
        for d in (old, new):
            d.mkdir()
            (d / 'm.c').write_text('int x;\n', encoding='utf-8')
        code, _, _ = _run_cli(str(old), str(new), '--no-report', '--json', str(directory))
        self.assertEqual(code, 2)


class TestComparisonMachineOutputSettings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.json = self.tmp / 'out.json'
        self.sarif = self.tmp / 'out.sarif'

    def test_compare_json_has_kind_and_settings(self):
        code, _, _ = _run_cli(str(DEMO_NEW), str(DEMO_NEW), '--no-report',
                              '--json', str(self.json), '--exclude', '*.a2l',
                              '--arxml-only')
        doc = json.loads(self.json.read_text(encoding='utf-8'))
        self.assertEqual(doc['kind'], 'compare')
        self.assertEqual(doc['exit_code'], code)
        settings = doc['settings']
        for key in ('arxml_only', 'exclude', 'custom_rules',
                    'check_consistency', 'consistency_config',
                    'ignore_access_port_regex', 'config'):
            self.assertIn(key, settings)
        for key in ('skip_var_renames', 'exit_zero'):
            self.assertNotIn(key, settings)
        self.assertTrue(settings['arxml_only'])
        self.assertEqual(settings['exclude'], ['*.a2l'])
        self.assertEqual(settings['custom_rules'], [])
        self.assertFalse(settings['check_consistency'])
        self.assertNotIn('current_check', doc)
        self.assertIn('summary', doc)
        self.assertIn('files', doc)

    def test_check_consistency_adds_current_check_to_json_and_sarif(self):
        code, out, _ = _run_cli(str(DEMO_NEW), str(DEMO_NEW), '--no-report',
                                '--check-consistency', '--json', str(self.json),
                                '--sarif', str(self.sarif))
        self.assertEqual(code, 1)
        doc = json.loads(self.json.read_text(encoding='utf-8'))
        self.assertEqual(doc['kind'], 'compare')
        self.assertEqual(doc['exit_code'], code)
        self.assertTrue(doc['settings']['check_consistency'])
        self.assertEqual(len(doc['current_check']['findings']), _terminal_counts(out)['FAIL'])
        rules = {r['ruleId'] for r in
                 json.loads(self.sarif.read_text(encoding='utf-8'))['runs'][0]['results']}
        self.assertIn('current/NO_MATCHING_PORT_DATAELEMENT', rules)


if __name__ == '__main__':
    unittest.main()
