"""Exercise the standalone workspace with the real checker and Qt worker."""

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt
    from PySide6.QtGui import QDropEvent
    from PySide6.QtCore import QUrl
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

from compare_tool import config as app_config
from compare_tool.config import SettingsStore
from compare_tool.consistency import current_tree_check, load_checker_config
from compare_tool.main import main
from compare_tool.sources import FOLDER, ZIP, OpenRequest, SourceSpec

_APP = None


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestCodeCheckWorkspace(unittest.TestCase):
    def setUp(self):
        global _APP
        from compare_tool.qtviewer.app import MainWindow, apply_theme
        _APP = QApplication.instance() or QApplication([])
        self.app = _APP
        apply_theme(self.app)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'current'
        self.root.mkdir()
        self.code = self.root / 'Ctrl.c'
        self.code.write_text('void Ctrl_Step(void) { Rte_Read_Speed_Value(); }', encoding='utf-8')
        (self.root / 'Ctrl.arxml').write_text('''<AUTOSAR><AR-PACKAGES><AR-PACKAGE>
<SHORT-NAME>Pkg</SHORT-NAME><ELEMENTS><APPLICATION-SW-COMPONENT-TYPE>
<SHORT-NAME>Ctrl</SHORT-NAME><INTERNAL-BEHAVIORS><SWC-INTERNAL-BEHAVIOR>
<SHORT-NAME>IB</SHORT-NAME><RUNNABLES><RUNNABLE-ENTITY><SHORT-NAME>Step</SHORT-NAME>
<DATA-RECEIVE-POINT-BY-ARGUMENTS><VARIABLE-ACCESS><ACCESSED-VARIABLE><AUTOSAR-VARIABLE-IREF>
<PORT-PROTOTYPE-REF>/Pkg/Ctrl/Speed</PORT-PROTOTYPE-REF>
<TARGET-DATA-PROTOTYPE-REF>/If/Value</TARGET-DATA-PROTOTYPE-REF>
</AUTOSAR-VARIABLE-IREF></ACCESSED-VARIABLE></VARIABLE-ACCESS></DATA-RECEIVE-POINT-BY-ARGUMENTS>
</RUNNABLE-ENTITY></RUNNABLES></SWC-INTERNAL-BEHAVIOR></INTERNAL-BEHAVIORS>
</APPLICATION-SW-COMPONENT-TYPE></ELEMENTS></AR-PACKAGE></AR-PACKAGES></AUTOSAR>''', encoding='utf-8')
        self.store_path = Path(self.temp.name) / 'settings.yaml'
        self.win = MainWindow(settings=SettingsStore(self.store_path))
        self.addCleanup(self.win.close)
        self.win.show()
        self.win.views.setCurrentIndex(0)
        self.page = self.win.code_check
        self.page.set_source(str(self.root), run=False)
        self.app.processEvents()

    def settle(self, predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                for _ in range(5):
                    self.app.processEvents()
                return
            time.sleep(0.005)
        self.fail('Qt worker did not finish')

    def run_check(self):
        self.settle(lambda: not self.page.is_running())
        self.page.run()
        self.settle(lambda: not self.page.is_running() and not self.page.progress.isVisible())

    def set_scope(self, excludes=None, ignore=None):
        """The Code Check scope lives in Settings: change it there, as the
        Settings dialog does, and mark the shown result stale."""
        scope = self.win._settings.config['code_check']
        if excludes is not None:
            scope['exclude'] = [line for line in excludes.splitlines() if line]
        if ignore is not None:
            scope['ignore_regex'] = ignore
        if self.page.check is not None:
            self.page.invalidate_check()

    def set_policy(self, policy):
        """Use a policy (a dictionary, or a policy file to load) the way a
        saved Settings policy is used, and mark the shown result stale."""
        if not isinstance(policy, dict):
            policy = load_checker_config(Path(policy))
        self.win._settings.config['code_check']['policy'] = policy
        if self.page.check is not None:
            self.page.invalidate_check()

    def save_policy(self, path):
        from compare_tool.qtviewer.settings import SettingsDialog

        def edit(dialog):
            dialog.policy_editor.set_policy(load_checker_config(Path(path)))
            return QDialog.Accepted

        with mock.patch.object(SettingsDialog, 'exec', edit):
            self.win.act_settings.trigger()

    def test_saved_policy_and_scope_are_reused_on_reopen(self):
        from compare_tool.qtviewer.app import MainWindow
        policy = self.root / 'policy.json'
        policy.write_text(json.dumps({'forbidden_functions': ['banned']}), encoding='utf-8')
        self.code.write_text(
            'void Ctrl_Step(void) { Rte_Read_Speed_Value(); banned(); }\n', encoding='utf-8')
        (self.root / 'Ignored.c').write_text('void Other(void) { banned(); }\n', encoding='utf-8')
        self.set_scope(excludes='Ignored.c\n*.tmp', ignore='^Unused_')
        self.save_policy(str(policy))
        self.assertEqual(self.page.check_settings()['policy']['forbidden_functions'], ['banned'])
        self.win.close()
        reopened = MainWindow(settings=SettingsStore(self.store_path))
        self.addCleanup(reopened.close)
        self.win, self.page = reopened, reopened.code_check
        self.win.show()
        self.assertEqual(self.page.check_settings()['policy']['forbidden_functions'], ['banned'])
        self.assertEqual(self.page.source_path, '')
        self.assertIsNone(self.page.worker)
        self.assertEqual(self.page.input_context().exclude, ('Ignored.c', '*.tmp'))
        self.assertEqual(self.page.input_context().ignore, '^Unused_')

        self.page.set_source(str(self.root), run=False)
        self.run_check()
        self.assertEqual([row['reason'] for row in self.page.check.findings], ['FORBIDDEN_FUNCTION'])
        self.assertEqual(self.page.check.c_files_scanned, 1)
        self.assertIn('Ignored access regex: (?:^Unused_)', [str(n) for n in self.page.check.notes])

    def test_language_switch_during_check_and_after_selection(self):
        self.code.write_text(
            self.code.read_text(encoding='utf-8') +
            '\nvoid Other(void) { Rte_Call_Api_One(); Rte_Call_Api_Two(); }\n',
            encoding='utf-8')
        started, release = threading.Event(), threading.Event()

        def gated_check(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise RuntimeError('test did not release checker')
            return current_tree_check(*args, **kwargs)

        with mock.patch('compare_tool.qtviewer.worker.current_tree_check',
                        side_effect=gated_check) as check:
            self.page.run()
            try:
                self.assertTrue(started.wait(5))
                worker = self.page.worker
                self.win._apply_preferences(self.win._prefs._replace(language='vi', theme='dark'))
                self.assertEqual(self.page.status.text(), 'ĐANG CHẠY')
            finally:
                release.set()
            self.settle(lambda: not self.page.is_running() and not self.page.progress.isVisible())
            check.assert_called_once()

        self.assertEqual(self.page.status.text(), 'PASS')
        self.page.severity.setCurrentIndex(self.page.severity.findData('IGNORED'))
        self.page.search.setText('Rte_Call_Api')
        item = self.page.findings.topLevelItem(1)
        self.assertIsNotNone(item)
        self.page.findings.setCurrentItem(item)
        row = item.data(0, Qt.UserRole)
        self.assertIn('RTE API này nằm ngoài phạm vi', self.page.selected_reason())
        position = self.page.source_preview.textCursor().position()

        self.win._apply_preferences(self.win._prefs._replace(language='en', theme='light'))
        self.assertIs(self.page.worker, worker)
        # the rows are rebuilt with translated text; the selection stays
        self.assertEqual(self.page.findings.currentItem().data(0, Qt.UserRole), row)
        self.assertEqual(self.page.search.text(), 'Rte_Call_Api')
        self.assertEqual(self.page.severity.currentData(), 'IGNORED')
        self.assertEqual(self.page.source_preview.textCursor().position(), position)
        self.assertIn('This RTE API is outside', self.page.selected_reason())

    def test_parenthesized_forbidden_calls_match_cli(self):
        config = self.root / 'policy.json'
        config.write_text(json.dumps({'forbidden_functions': ['banned']}))
        self.set_policy(str(config))
        self.code.write_text('extern int Rte_Read_Fake_Value(void);\n'
                             'void Ctrl_Step(void) { Rte_Read_Speed_Value(); (banned)(); }')
        self.run_check()
        self.assertEqual(self.page.check.exit_code, 1)
        self.assertEqual(self.page.check.rte_calls_detected, 1)
        self.assertEqual([f['reason'] for f in self.page.check.findings], ['FORBIDDEN_FUNCTION'])
        with contextlib.redirect_stdout(io.StringIO()):
            code = main(['--check-current', str(self.root), '--consistency-config', str(config)])
        self.assertEqual(code, self.page.check.exit_code)

    def test_partial_export_warns_without_success_dialog(self):
        from compare_tool import report, scanner
        old = self.root / 'old'
        new = self.root / 'new'
        old.mkdir()
        new.mkdir()
        (old / 'x.c').write_text('int x = 1;')
        (new / 'x.c').write_text('int x = 2;')
        self.win.old, self.win.new = str(old), str(new)
        self.win._request = OpenRequest(SourceSpec(FOLDER, str(new)), SourceSpec(FOLDER, str(old)))
        self.win._raw_results = scanner.scan(old, new)
        output = self.root / 'partial.html'
        with mock.patch('compare_tool.qtviewer.app.QFileDialog.getSaveFileName',
                        return_value=(str(output), '')), \
                mock.patch.object(report, 'read_text', side_effect=OSError('locked')), \
                mock.patch.object(QMessageBox, 'warning') as warning, \
                mock.patch.object(QMessageBox, 'question') as question:
            self.win._export_report()
        warning.assert_called_once()
        question.assert_not_called()
        self.assertIn('REPORT INCOMPLETE', output.read_text(encoding='utf-8'))

    def test_standalone_pass_matches_cli_without_starting_compare(self):
        self.assertEqual([self.win.view_tabs.tabText(i) for i in range(2)], ['Code Check', 'Compare'])
        self.assertIs(self.win.views.currentWidget(), self.page)
        self.assertIsNone(self.win.worker)
        self.assertFalse(self.win.act_export.isEnabled())
        # the Compare toolbar is hidden here, but File > Open folders still works
        self.assertFalse(self.win.compare_toolbar.isVisible())
        self.assertTrue(self.win.act_open.isEnabled())
        self.run_check()
        self.assertEqual(self.page.status.text(), 'PASS')
        self.assertEqual(self.page.check, current_tree_check(self.root))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(['--check-current', str(self.root)])
        self.assertEqual(code, self.page.check.exit_code)
        self.assertEqual((self.page.check.checked_calls, self.page.check.rte_calls_detected), (1, 1))
        self.assertIn('No findings', self.page.visible_count.text())

    def test_rte_stub_definitions_do_not_add_unchecked_rows(self):
        stub = self.root / 'stub'
        stub.mkdir()
        (stub / 'Rte_Ctrl.c').write_text('''float32 Rte_Pim_Ctrl_Buffer_data;
float32* Rte_Pim_Ctrl_Buffer(void) { return &Rte_Pim_Ctrl_Buffer_data; }
''', encoding='utf-8')
        self.run_check()
        self.assertEqual(self.page.status.text(), 'PASS')
        self.assertEqual(self.page.check.rte_calls_detected, 1)
        self.assertEqual((self.page.check.checked_calls, self.page.check.rte_calls_detected), (1, 1))
        self.assertIn('No findings', self.page.visible_count.text())

    def test_empty_compare_finishes_without_a_clean_verdict(self):
        self.win.views.setCurrentIndex(1)
        self.win._set_state('busy', 'Scanning…')
        self.win._on_done({})
        self.assertEqual(self.win._state, ('idle', 'No files to compare'))
        self.assertFalse(self.win.act_export.isEnabled())
        self.assertFalse(self.win.progress.isVisible())

    def test_filter_shortcut_targets_active_workspace(self):
        self.assertTrue(self.page.landing.isVisible())
        self.run_check()
        self.assertFalse(self.page.landing.isVisible())
        self.page.search.setText('rule')
        self.win._focus_filter()
        self.assertEqual(self.page.search.selectedText(), 'rule')
        self.win.views.setCurrentIndex(1)
        self.win.files_dock.hide()
        self.win.filter_edit.setText('*.c')
        self.win._focus_filter()
        self.assertTrue(self.win.files_dock.isVisible())
        self.assertEqual(self.win.filter_edit.selectedText(), '*.c')

    def test_failed_finding_filter_source_and_stale_inputs(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Write_Speed_Value(); }', encoding='utf-8')
        self.run_check()
        self.assertEqual(self.page.status.text(), 'FAIL')
        self.page.search.setText('ACCESS_MODE_MISMATCH')
        self.assertEqual(self.page.findings.topLevelItemCount(), 1)
        self.assertIn('Rte_Write_Speed_Value', self.page.selected_reason())
        self.assertIn('Rte_Write_Speed_Value', self.page.problem.text())
        # the same type wording as the terminal, never the raw category key
        self.assertIn('Type: codegen error', self.page.selected_reason())
        self.assertNotIn('Category:', self.page.selected_reason())
        self.assertEqual(self.page.source_preview._cur_rows, {0})
        self.assertEqual(self.page.source_preview._nos, ['1'])
        self.assertEqual(self.page.source_location.text(), 'Ctrl.c:1')
        check = self.page.check
        self.page.severity.setCurrentText('WARN')
        self.assertFalse(self.page.problem.isVisible())
        self.assertTrue(self.page.notice.isVisible())
        self.assertEqual(self.page.findings.topLevelItemCount(), 0)
        self.assertIs(self.page.check, check)
        self.assertEqual(self.page.status.text(), 'FAIL')
        self.set_scope(ignore='^Bsw_')
        self.assertIn('STALE', self.page.status.text())
        self.assertIn(str(self.root.resolve()), self.page.result_source.text())

    def test_filter_uses_the_search_syntax(self):
        self.code.write_text('void Ctrl_Step(void) {\n  Rte_Write_Speed_Value();\n'
                             '  Rte_Call_Service_Run();\n  Rte_Send_Event_Value();\n}',
                             encoding='utf-8')
        self.run_check()
        page = self.page

        def shown(text):
            page.search.setText(text)
            return [page.findings.topLevelItem(i).text(0)
                    for i in range(page.findings.topLevelItemCount())]

        self.assertFalse(page.show_ignored.isChecked())
        self.assertEqual(shown(''), ['FAIL', 'WARN'])
        self.assertEqual(shown('result:FAIL'), ['FAIL'])
        self.assertEqual(shown('result:warn'), ['WARN'])
        self.assertEqual(shown('result:fail OR orphan'), ['FAIL', 'WARN'])
        # an explicit quiet result shows those rows with "Show ignored" off
        self.assertEqual(shown('result:IGNORED'), ['IGNORED', 'IGNORED'])
        self.assertEqual(shown('result:fail,ignored Rte_Send'), ['IGNORED'])
        self.assertEqual(shown('type:codegen'), ['FAIL', 'WARN'])          # category key
        self.assertEqual(shown('type:"codegen error"'), ['FAIL', 'WARN'])  # its label
        self.assertEqual(shown('type:rule'), [])
        self.assertEqual(shown('file:ctrl.c'), ['FAIL'])
        self.assertEqual(shown('file:other'), [])
        self.assertEqual(shown('ext:c'), ['FAIL'])
        self.assertEqual(shown('ext:arxml'), ['WARN'])
        self.assertEqual(shown('-mismatch'), ['WARN'])
        self.assertTrue(page.filter_problems.isHidden())
        # a Files-only key is skipped, shown, and never empties the list
        self.assertEqual(shown('status:added'), ['FAIL', 'WARN'])
        self.assertFalse(page.filter_problems.isHidden())
        self.assertIn('"status:" is not available here', page.filter_problems.text())
        self.assertEqual(shown(''), ['FAIL', 'WARN'])
        self.assertTrue(page.filter_problems.isHidden())
        self.assertIn('result:', page.search.toolTip())
        self.assertEqual(page.search.placeholderText(), 'Filter: rule, file, result:FAIL, -type:…')

    def test_filter_keeps_the_selected_row_while_it_still_matches(self):
        self.code.write_text('void Ctrl_Step(void) {\n  Rte_Write_Speed_Value();\n'
                             '  Rte_Call_Service_Run();\n  Rte_Send_Event_Value();\n}',
                             encoding='utf-8')
        self.run_check()
        page = self.page
        page.show_ignored.setChecked(True)
        target = next(page.findings.topLevelItem(i) for i in range(page.findings.topLevelItemCount())
                      if 'Rte_Send_Event_Value' in page.findings.topLevelItem(i).text(2))
        page.findings.setCurrentItem(target)
        page.search.setText('result:IGNORED')
        self.assertIn('Rte_Send_Event_Value', page.findings.currentItem().text(2))
        page.search.setText('result:IGNORED -Rte_Send')
        self.assertIn('Rte_Call_Service_Run', page.findings.currentItem().text(2))

    def test_rerun_clears_selection_before_discarding_results(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Read_Speed_Missing(); Rte_Send_Event_Value(); }',
                             encoding='utf-8')
        self.run_check()
        tree = self.page.findings
        self.assertGreater(tree.topLevelItemCount(), 1)
        self.assertIn('Rte_Read_Speed_Missing', tree.currentItem().text(2))

        self.code.write_text('void Ctrl_Step(void) { Rte_Read_Speed_Value(); }',
                             encoding='utf-8')
        errors = io.StringIO()

        # Exercise a selection notification before Qt clears the current item.
        clear = tree.clear

        def clear_with_selection_notification():
            tree.itemSelectionChanged.emit()
            clear()

        with mock.patch.object(tree, 'clear', side_effect=clear_with_selection_notification), \
                contextlib.redirect_stderr(errors):
            self.run_check()

        self.assertNotIn('Traceback', errors.getvalue())
        self.assertEqual(self.page.status.text(), 'PASS')
        self.assertIsNone(tree.currentItem())
        self.assertFalse(self.page.auto_fix_button.isEnabled())
        self.assertFalse(self.page.undo_button.isEnabled())
        self.assertEqual(self.page.selected_reason(), '')
        self.assertEqual(self.page.source_preview.toPlainText(), '')
        self.assertEqual(self.page.search.text(), '')

    def test_unsupported_calls_show_ignored_rows_and_source(self):
        xml = self.root / 'Ctrl.arxml'
        with_access = xml.read_text(encoding='utf-8')
        start = with_access.index('<DATA-RECEIVE-POINT-BY-ARGUMENTS>')
        end = with_access.index('</RUNNABLE-ENTITY>')
        without_access = with_access[:start] + with_access[end:]
        for read, status in (('', 'NOT CHECKED'),
                             ('Rte_Read_Speed_Value();', 'PASS')):
            with self.subTest(status=status):
                xml.write_text(with_access if read else without_access, encoding='utf-8')
                self.code.write_text(
                    'void Ctrl_Step(void) {\n  Rte_Call_Service_Run();\n'
                    '  Rte_Send_Event_Value();\n  ' + read + '\n}', encoding='utf-8')
                self.page.severity.setCurrentText('EXCEPTION')
                self.page.search.setText('stale filter')
                self.run_check()
                self.assertEqual(self.page.status.text(), status)
                self.assertEqual(self.page.check.exit_code, 0)
                # IGNORED rows are counted, and hidden until asked for
                self.assertIn('2 ignored', self.page.summary.text())
                self.assertEqual(self.page.severity.currentText(), 'All results')
                self.assertEqual(self.page.findings.topLevelItemCount(), 0)
                self.page.show_ignored.setChecked(True)
                self.assertEqual(self.page.findings.topLevelItemCount(), 2)
                self.page.show_ignored.setChecked(False)
                self.page.severity.setCurrentText('IGNORED')
                self.page.search.setText('Rte_Send_Event_Value')
                self.assertEqual(self.page.findings.topLevelItemCount(), 1)
                self.assertIn('outside the supported ARXML checks', self.page.selected_reason())
                self.assertEqual(self.page.source_location.text(), 'Ctrl.c:3')
                self.assertEqual(self.page.source_preview._cur_rows, {2})
                coverage = 'IGNORED coverage: 2 item(s) (UNSUPPORTED_RTE_API: 2).'
                ratio = '1 / 3 RTE call(s) checked' if read else '0 / 2 RTE call(s) checked'
                self.assertEqual(str(self.page.check.ignored_coverage_summary), coverage)

                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = main(['--check-current', str(self.root)])
                self.assertEqual(code, self.page.check.exit_code)
                self.assertIn('Consistency: ' + status, output.getvalue())
                self.assertIn(coverage, output.getvalue())
                self.assertIn(ratio, output.getvalue())
                self.assertIn('[IGNORED] UNSUPPORTED_RTE_API Ctrl.c:3 Rte_Send_Event_Value', output.getvalue())
                self.assertNotIn('[UNCHECKED]', output.getvalue())

    def test_policy_only_pass_is_a_plain_pass_with_no_tabs(self):
        self.set_scope(ignore='^Unused_')
        self.run_check()
        self.assertEqual(self.page.status.text(), 'PASS')
        # a policy shaped this PASS: the summary says so, its tooltip says how
        self.assertEqual(self.page.summary.text(), '0 FAIL  ·  0 WARN  ·  0 UNCHECKED  ·  policy applied')
        tooltip = self.page.summary.toolTip()
        self.assertIn('Ignored access regex: (?:^Unused_)', tooltip)
        self.assertIn('1 / 1 RTE call(s) checked', tooltip)
        self.assertIn('BSW integration NOT CHECKED', tooltip)
        self.assertFalse(hasattr(self.page, 'tabs') or hasattr(self.page, 'coverage'))
        self.assertIn('Ignored access regex: (?:^Unused_)', [str(n) for n in self.page.check.notes])

    def test_example_yaml_and_optional_rte_call_regex_in_cli_and_code_check(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Read_Speed_Value(); '
                             'Rte_Call_Service_Run(); }', encoding='utf-8')
        example = Path(__file__).resolve().parent.parent / 'examples' / 'checker-policy.yaml'
        custom = Path(self.temp.name) / 'policy.yaml'
        custom.write_text(example.read_text(encoding='utf-8').replace(
            'ignore_rte_call_regex: []', 'ignore_rte_call_regex:\n  - ^Rte_Call_'),
            encoding='utf-8')
        for config, coverage in (
            (example, 'IGNORED coverage: 1 item(s) (UNSUPPORTED_RTE_API: 1).'),
            (custom, 'Ignored Rte_Call regex: ^Rte_Call_ (1 call(s))'),
        ):
            with self.subTest(config=config.name):
                self.set_policy(str(config))
                self.run_check()
                self.assertEqual(self.page.status.text(), 'PASS')
                self.assertEqual(
                    (self.page.check.checked_calls, self.page.check.rte_calls_detected), (1, 2))

                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = main(['--check-current', str(self.root), '--consistency-config', str(config)])
                self.assertEqual(code, self.page.check.exit_code)
                self.assertEqual(code, 0)
                self.assertIn(coverage, output.getvalue())

    def test_service_packages_and_forbidden_calls_share_cli_policy_and_source_context(self):
        self.code.write_text('''void Ctrl_Step(void) {
  Rte_Read_Speed_Value();
  Rte_Call_Storage_ReadBlock();
  banned();
}''', encoding='utf-8')
        xml = self.root / 'Ctrl.arxml'
        content = xml.read_text(encoding='utf-8').replace(
            '<SHORT-NAME>Ctrl</SHORT-NAME>', '''<SHORT-NAME>Ctrl</SHORT-NAME>
<PORTS><R-PORT-PROTOTYPE><SHORT-NAME>Storage</SHORT-NAME>
<REQUIRED-INTERFACE-TREF>/Wrong/NvMService</REQUIRED-INTERFACE-TREF>
</R-PORT-PROTOTYPE></PORTS>''').replace('</RUNNABLE-ENTITY>', '''<SERVER-CALL-POINTS>
<SYNCHRONOUS-SERVER-CALL-POINT><SHORT-NAME>StorageRead</SHORT-NAME><OPERATION-IREF>
<CONTEXT-R-PORT-REF>/Pkg/Ctrl/Storage</CONTEXT-R-PORT-REF>
<TARGET-REQUIRED-OPERATION-REF>/Wrong/NvMService/ReadBlock</TARGET-REQUIRED-OPERATION-REF>
</OPERATION-IREF></SYNCHRONOUS-SERVER-CALL-POINT></SERVER-CALL-POINTS>
</RUNNABLE-ENTITY>''')
        xml.write_text(content, encoding='utf-8')
        config = Path(self.temp.name) / 'policy.json'
        settings = {'nvm_packages': ['/Services/NvM'], 'forbidden_functions': ['banned'],
                    'rules': {'forbidden_function': 'warn'}}
        config.write_text(json.dumps(settings), encoding='utf-8')
        self.set_policy(str(config))
        self.run_check()
        self.assertEqual(self.page.status.text(), 'FAIL')
        self.assertEqual(self.page.check.checked_calls, 2)
        self.page.search.setText('NVM_PACKAGE')
        self.assertEqual(self.page.source_location.text(), 'Ctrl.c:3')
        self.assertIn('/Wrong/NvMService', self.page.selected_reason())
        self.assertEqual(self.page.source_preview._cur_rows, {2})
        self.page.search.clear()
        self.page.severity.setCurrentText('WARN')
        self.assertEqual(self.page.findings.topLevelItemCount(), 1)
        self.assertTrue(self.page.findings.topLevelItem(0).text(2).startswith('FORBIDDEN_FUNCTION'))
        self.assertEqual(self.page.source_location.text(), 'Ctrl.c:4')
        for severity, expected in (('fail', 1), ('warn', 0), ('skip', 0), ('off', 0)):
            settings['rules']['nvm_package'] = severity
            config.write_text(json.dumps(settings), encoding='utf-8')
            self.set_policy(str(config))
            self.run_check()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(['--check-current', str(self.root), '--consistency-config', str(config)])
            self.assertEqual(code, expected)
            self.assertEqual(code, self.page.check.exit_code)
            self.assertEqual(sum(f['reason'] == 'NVM_PACKAGE' for f in self.page.check.findings),
                             int(severity in ('fail', 'warn')))
            # SKIPPED rows: never under "All results" unless Show ignored
            self.page.severity.setCurrentIndex(0)
            self.assertFalse(any(self.page.findings.topLevelItem(i).text(0) == 'SKIPPED'
                                 for i in range(self.page.findings.topLevelItemCount())))
            self.page.severity.setCurrentText('SKIPPED')
            self.assertEqual(self.page.findings.topLevelItemCount(), int(severity == 'skip'))
            if severity == 'skip':
                self.assertIn('Rule configured as skip.', self.page.selected_reason())
                self.assertEqual(self.page.source_location.text(), 'Ctrl.c:3')
                self.assertIn('[SKIPPED] NVM_PACKAGE Ctrl.c:3', output.getvalue())

    def test_exceptions_remain_visible_with_justification(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Call_Service_Run(); }', encoding='utf-8')
        config = Path(self.temp.name) / 'policy.json'
        config.write_text(json.dumps({'exceptions': [{'rule': 'unsupported_rte_api',
            'file': 'Ctrl.c', 'reason': 'Reviewed separately with service declarations'}]}), encoding='utf-8')
        self.set_policy(str(config))
        self.run_check()
        # hidden under "All results" until asked for, then listed
        def shown():
            return [self.page.findings.topLevelItem(i).text(0)
                    for i in range(self.page.findings.topLevelItemCount())]
        self.assertNotIn('EXCEPTION', shown())
        self.assertIn('1 ignored', self.page.summary.text())
        self.page.show_ignored.setChecked(True)
        self.assertIn('EXCEPTION', shown())
        self.page.show_ignored.setChecked(False)
        self.page.severity.setCurrentText('EXCEPTION')
        self.assertEqual(self.page.findings.topLevelItemCount(), 1)
        self.assertIn('Reviewed separately', self.page.selected_reason())
        item = self.page.findings.currentItem()
        self.assertEqual([item.text(0), item.text(3)], ['EXCEPTION', 'Ctrl.c:1'])
        self.assertTrue(item.text(2).startswith('UNSUPPORTED_RTE_API'))

    def test_unchecked_rows_show_without_show_ignored_and_arxml_rows_show_the_file(self):
        # an ARXML access the C never calls: an ORPHAN_ACCESS warning located
        # on the ARXML file, which has no line
        self.code.write_text('void Ctrl_Step(void) { }', encoding='utf-8')
        self.run_check()
        rows = {self.page.findings.topLevelItem(i).text(0): self.page.findings.topLevelItem(i)
                for i in range(self.page.findings.topLevelItemCount())}
        self.assertFalse(self.page.show_ignored.isChecked())
        for severity, item in rows.items():
            self.assertNotIn(severity, ('IGNORED', 'EXCEPTION', 'SKIPPED'))
            self.assertFalse(item.text(2).endswith('—'))
        arxml_rows = [item for item in rows.values() if item.text(3) == 'Ctrl.arxml']
        self.assertTrue(arxml_rows, [(i.text(0), i.text(2), i.text(3)) for i in rows.values()])

    def test_missing_input_and_parse_errors_never_pass(self):
        for path in (self.root / 'Ctrl.arxml',):
            path.write_text('<broken', encoding='utf-8')
        self.run_check()
        self.assertEqual(self.page.status.text(), 'INCOMPLETE')
        self.page.search.setText('CONSISTENCY_SCAN_ERROR')
        self.assertIn('CONSISTENCY_SCAN_ERROR', self.page.selected_reason())
        self.page.search.clear()
        self.set_scope(excludes='*.c\n*.arxml')
        self.run_check()
        self.assertEqual(self.page.check.exit_code, 2)
        self.assertIn('no C files', self.page.selected_reason())

    def test_bad_source_config_regex_and_worker_crash_clear_previous_pass(self):
        self.run_check()
        self.page.set_source(str(self.root / 'missing'), run=False)
        self.run_check()
        self.assertIsNone(self.page.check)
        self.assertEqual(self.page.status.text(), 'INCOMPLETE')
        self.assertEqual(self.page.findings.topLevelItemCount(), 0)
        self.assertFalse(self.page.severity.isEnabled())
        self.assertFalse(self.page.search.isEnabled())
        self.page.set_source(str(self.root), run=False)
        self.set_policy({'forbidden_functions': 'not-a-list'})
        self.run_check()
        self.assertIn('ValueError', self.page.summary.text())
        self.set_policy(app_config.defaults()['code_check']['policy'])
        self.set_scope(ignore='[')
        self.run_check()
        self.assertEqual(self.page.status.text(), 'INCOMPLETE')
        self.set_scope(ignore='')
        with mock.patch('compare_tool.qtviewer.worker.current_tree_check', side_effect=RuntimeError('test crash')):
            self.run_check()
        self.assertIn('test crash', self.page.summary.text())

    def test_coverage_keeps_scope_settings_without_repeating_findings(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Write_Speed_Value(); }', encoding='utf-8')
        self.set_scope(excludes='unused/*')
        self.set_scope(ignore='^Bsw_')
        self.run_check()
        check = self.page.check
        self.assertEqual((check.c_files_scanned, check.arxml_files_scanned), (1, 1))
        notes = [str(n) for n in check.notes]
        self.assertIn('Excluded file patterns: unused/*', notes)
        self.assertTrue(any('^Bsw_' in n for n in notes))
        self.assertIn('ACCESS_MODE_MISMATCH', self.page.selected_reason())
        # four columns: result, type, problem, file:line -- no paths, no exit code
        item = self.page.findings.currentItem()
        self.assertEqual([item.text(i) for i in (0, 1, 3)], ['FAIL', 'codegen error', 'Ctrl.c:1'])
        self.assertTrue(item.text(2).startswith('ACCESS_MODE_MISMATCH'))
        self.assertTrue(self.page.severity.isEnabled())
        self.assertTrue(self.page.search.isEnabled())
        # Editing setup must not relabel the completed run's provenance.
        self.set_scope(excludes='unused/*')
        self.page.set_source(str(self.root / 'other'), run=False)
        self.assertIn('STALE', self.page.status.text())
        self.assertIs(self.page.check, check)
        self.assertEqual(self.page.result_source.text(), 'Results for: ' + str(self.root.resolve()))

    def test_a_zip_source_is_unpacked_by_the_window_and_named_by_its_file(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Write_Speed_Value(); }', encoding='utf-8')
        archive = Path(self.temp.name) / 'delivery.zip'
        with zipfile.ZipFile(archive, 'w') as out:
            for path in self.root.iterdir():
                out.write(path, 'delivery/' + path.name)
        self.win.open_sources(OpenRequest(SourceSpec(ZIP, str(archive))))
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        # the checker reads a folder under the window's scratch, and says it is the ZIP
        self.assertTrue(self.win._temporary_source(self.page.source_path))
        self.assertEqual(self.page.result_source.text(), 'Results for: ' + str(archive))
        self.assertIn('Rte_Write', self.page.source_preview.toPlainText())
        # a plain folder is not scratch, so Auto Fix may still write there
        self.win.open_sources(OpenRequest(SourceSpec(FOLDER, str(self.root))))
        self.settle(lambda: not self.page.is_running())
        self.assertFalse(self.win._temporary_source(self.page.source_path))

    def test_switching_modes_preserves_compare_and_check_results(self):
        demo = Path(__file__).parent / 'fixtures' / 'demo'
        self.win.open_sources(OpenRequest(SourceSpec(FOLDER, str(demo / 'new')),
                                          SourceSpec(FOLDER, str(demo / 'old'))))
        # a compare checks its CURRENT too
        self.assertEqual(self.page.source_path, str(demo / 'new'))
        self.settle(lambda: bool(self.win._raw_results) and not self.win.worker.isRunning()
                    and not self.page.is_running())
        raw = self.win._raw_results.copy()
        check = self.page.check
        self.assertIsNotNone(check)
        self.win.views.setCurrentIndex(1)
        self.app.processEvents()
        self.assertTrue(self.win.act_export.isEnabled())
        self.assertEqual(self.win._raw_results, raw)
        self.assertTrue(self.win.tree.isVisible())
        self.win.views.setCurrentIndex(0)
        self.assertIs(self.page.check, check)
        self.assertIn('Code Check', self.win.windowTitle())

    def test_one_dropped_folder_is_checked_and_clears_the_comparison(self):
        demo = Path(__file__).parent / 'fixtures' / 'demo'
        self.win.old, self.win.new = str(demo / 'old'), str(demo / 'new')
        self.win.views.setCurrentIndex(1)
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(self.root))])
        event = QDropEvent(QPointF(20, 20), Qt.CopyAction, data, Qt.LeftButton, Qt.NoModifier)
        self.win.dropEvent(event)
        self.assertTrue(os.path.samefile(self.page.source_path, self.root))
        self.assertIsNone(self.win.old)
        self.assertIsNone(self.win.new)
        self.assertIs(self.win.views.currentWidget(), self.page)
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        self.assertEqual(self.page.status.text(), 'PASS')
        self.assertIsNone(self.win.worker)   # nothing to compare
        entry = self.win.window_state.recent[0]
        self.assertEqual(entry['kind'], 'folder')
        self.assertTrue(os.path.samefile(entry['path'], self.root))

    def test_two_dropped_folders_compare_and_check_current(self):
        demo = Path(__file__).parent / 'fixtures' / 'demo'
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(demo / 'old')), QUrl.fromLocalFile(str(demo / 'new'))])
        event = QDropEvent(QPointF(20, 20), Qt.CopyAction, data, Qt.LeftButton, Qt.NoModifier)
        self.win.views.setCurrentIndex(1)
        self.win.dropEvent(event)
        self.assertIs(self.win.views.currentWidget(), self.page)   # Findings first
        self.assertEqual(Path(self.page.source_path), demo / 'new')
        self.settle(lambda: bool(self.win._raw_results) and not self.win.worker.isRunning()
                    and self.page.check is not None and not self.page.is_running())
        self.assertTrue(self.win._raw_results)

    def test_open_waits_for_a_running_compare(self):
        self.win.worker = mock.Mock(isRunning=lambda: True)
        try:
            with mock.patch('compare_tool.qtviewer.app.pick_open') as pick:
                self.win._pick_sources()
            pick.assert_not_called()
        finally:
            self.win.worker = None

    def test_recent_single_folder_opens_and_checks_it(self):
        self.win.views.setCurrentIndex(1)
        self.win._open_recent({'kind': 'folder', 'path': str(self.root)})
        self.assertIs(self.win.views.currentWidget(), self.page)
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        self.assertEqual(Path(self.page.context.source), self.root.resolve())
        self.assertEqual(self.page.status.text(), 'PASS')

    def test_a_source_opened_during_a_write_is_checked_after_it(self):
        from types import SimpleNamespace
        self.page.set_source(str(self.root))
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        other = self.root.parent / 'during-write'
        other.mkdir()
        self.page._write_action = 'undo'
        self.page._write_context = (self.page.context, None, self.page.check)
        self.page.write_worker = SimpleNamespace(
            error=None, deleteLater=lambda: None,
            result=SimpleNamespace(master_folder=self.root, changed_files=()))
        self.page.set_source(str(other))     # queued: a write is running
        self.assertFalse(self.page.is_running())
        self.page._write_finished()
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        self.assertEqual(Path(self.page.context.source), other.resolve())

    def test_toolbar_run_reruns_what_is_open(self):
        self.assertFalse(self.win.act_run.isEnabled())
        self.page.set_source(str(self.root))
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        self.assertTrue(self.win.act_run.isEnabled())
        first = self.page.check
        self.win.act_run.trigger()
        self.settle(lambda: self.page.check is not None and not self.page.is_running())
        self.assertIsNot(self.page.check, first)
        self.assertIsNone(self.win.worker)   # one source: no compare

    def test_a_new_source_during_a_check_runs_after_it(self):
        started, release = threading.Event(), threading.Event()
        real = current_tree_check

        def gated(*args, **kwargs):
            started.set()
            release.wait(10)
            return real(*args, **kwargs)

        other = self.root.parent / 'second'
        other.mkdir()
        with mock.patch('compare_tool.qtviewer.worker.current_tree_check', side_effect=gated):
            self.page.set_source(str(self.root))
            self.assertTrue(started.wait(5))
            self.page.set_source(str(other))     # superseded, never interleaved
            self.assertTrue(self.page.is_running())
            release.set()
            self.settle(lambda: self.page.check is not None and not self.page.is_running()
                        and Path(self.page.context.source) == other.resolve())
        self.assertEqual(Path(self.page.context.source), other.resolve())

    def test_theme_switch_keeps_selection_and_results(self):
        self.code.write_text('void Ctrl_Step(void) { Rte_Write_Speed_Value(); }', encoding='utf-8')
        self.run_check()
        before = self.page.selected_reason()
        for name in ('light', 'dark'):
            self.win._set_theme(name)
            self.assertEqual(self.page.selected_reason(), before)
            self.assertEqual(self.page.status.text(), 'FAIL')

    def test_compare_actions_stay_below_the_file_tree_and_inside_compare(self):
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import QToolBar
        self.win.views.setCurrentIndex(1)
        self.app.processEvents()
        tree_bottom = self.win.tree.mapTo(self.win, QPoint(0, self.win.tree.height())).y()
        toolbar_top = self.win.compare_toolbar.mapTo(self.win, QPoint(0, 0)).y()
        self.assertLessEqual(tree_bottom, toolbar_top)
        self.assertTrue(self.win.files_dock.isAncestorOf(self.win.compare_toolbar))
        # the Custom rules menu button is hidden while no rule is in force
        self.assertEqual(self.win.compare_toolbar.actions(),
                         [self.win.show_comment, self.win.show_unimportant,
                          self.win._rules_action])
        self.assertFalse(self.win._rules_action.isVisible())
        self.assertTrue(self.win.compare_toolbar.isVisible())
        # Share the menu actions and their enabled state across both views.
        toolbars = self.win.findChildren(QToolBar)
        self.assertEqual(set(toolbars), {self.win.view_bar, self.win.compare_toolbar})
        self.assertEqual(self.win.view_bar.actions()[0].defaultWidget(), self.win.view_tabs)
        for action in (self.win.act_open, self.win.act_run, self.win.act_export, self.win.act_settings):
            self.assertEqual(self.win.view_bar.actions().count(action), 1)
        self.assertNotIn(self.win.act_git, self.win.view_bar.actions())
        self.assertIs(self.win.code_check.open_button.defaultAction(), self.win.act_open)
        # Settings and Help live in the menu bar, not in a corner of the tabs
        self.assertIsNone(getattr(self.win, "modes", None))  # one workspace: no tab widget
        self.assertTrue(self.win.menuBar().isVisible())
        self.assertEqual(self.win.tree.columnCount(), 2)
        # review sign-off was removed: no Review mode and no sign-off shortcuts
        actions = self.win.findChildren(QAction)
        self.assertNotIn('Review', [action.text() for action in actions])
        self.assertFalse({'Ctrl+R', 'Ctrl+Shift+R'} & {action.shortcut().toString() for action in actions})
        self.assertFalse(hasattr(self.win, 'review_panel'))
        self.win.views.setCurrentIndex(0)
        self.app.processEvents()
        self.assertFalse(self.win.compare_toolbar.isVisible())
        self.assertTrue(self.win.menuBar().isVisible())

    def test_compare_and_export_leave_existing_review_file_untouched(self):
        # a codegen-review.json left by an older version is neither read nor
        # rewritten: review sign-off no longer exists
        record = Path(self.temp.name) / 'codegen-review.json'
        record.write_text('Existing review file must not be rewritten.', encoding='utf-8')
        before = record.read_bytes(), record.stat().st_mtime_ns
        self.win.open_sources(OpenRequest(SourceSpec(FOLDER, str(self.root)),
                                          SourceSpec(FOLDER, str(self.root))))
        self.settle(lambda: bool(self.win._raw_results) and not self.win.worker.isRunning())
        output = Path(self.temp.name) / 'report.html'
        with mock.patch('compare_tool.qtviewer.app.QFileDialog.getSaveFileName', return_value=(str(output), '')), \
                mock.patch('compare_tool.qtviewer.app.QMessageBox.question', return_value=QMessageBox.No):
            self.win._export_report()
        self.assertTrue(output.is_file())
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), before)

    def test_source_uses_compare_syntax_colours_in_both_themes(self):
        from compare_tool import theme
        comment_row = 20000
        finding_row = comment_row + 2
        code = ('int filler;\n' * (comment_row - 1) + '/* multiline comment\n'
                'still inside comment\n*/\n'
                'void Ctrl_Step(void) { Rte_Write_Speed_Value(); }')
        self.code.write_text(code, encoding='utf-8')
        self.run_check()

        def colours(editor, row):
            block = editor.document().findBlockByNumber(row)
            return [(f.start, f.length, f.format.foreground().color().name())
                    for f in block.layout().formats()]

        for name in ('light', 'dark'):
            self.win._set_theme(name)
            reference = self.win.diff.new_edit
            self.win.diff._hl_new.configure('c', repaint=False)
            reference.setPlainText(code)
            for row, role in ((comment_row, 'syn-comment'), (finding_row, 'syn-type')):
                actual = colours(self.page.source_preview, row)
                self.assertEqual(actual, colours(reference, row))
                self.assertIn(theme.c(role), [colour for _, _, colour in actual])
            self.assertEqual(self.page.source_preview._cur_rows, {finding_row})
            self.assertEqual(self.page.source_preview.textCursor().blockNumber(), finding_row)

    def test_arxml_source_is_highlighted_and_filtering_clears_markers(self):
        from compare_tool import theme
        self.code.write_text('void Ctrl_Step(void) {}', encoding='utf-8')
        self.run_check()
        self.page.search.setText('ORPHAN_ACCESS')
        self.assertEqual(self.page.source_location.text(), 'Ctrl.arxml')
        self.page.source_highlighter.rehighlight()
        block = self.page.source_preview.document().firstBlock()
        self.assertIn(theme.c('syn-tag'), [f.format.foreground().color().name() for f in block.layout().formats()])
        self.page.search.setText('no-match')
        self.assertFalse(self.page.source_preview._cur_rows)
        self.assertFalse(self.page.source_preview._nos)
        self.assertEqual(self.page.source_preview.toPlainText(), '')

    def test_long_source_location_does_not_force_a_wider_window(self):
        folder = self.root.joinpath(*(['generated_component_long_name'] * 4))
        folder.mkdir(parents=True)
        self.code.unlink()
        (folder / 'Ctrl.c').write_text(
            'void Ctrl_Step(void) { Rte_Write_Speed_Value(); }', encoding='utf-8')
        self.run_check()
        self.page.search.setText('ACCESS_MODE_MISMATCH')
        self.assertIn('generated_component_long_name', self.page.source_location.text())
        self.app.processEvents()
        self.assertLessEqual(self.win.minimumSizeHint().width(), 1100)
        self.win.resize(1100, 720)
        self.app.processEvents()
        self.assertEqual(self.win.width(), 1100)

    def test_close_during_check_waits_for_worker_before_cleanup(self):
        import threading
        entered, release = threading.Event(), threading.Event()

        def slow_check(*args):
            entered.set()
            release.wait(5)
            return current_tree_check(*args)

        with mock.patch('compare_tool.qtviewer.worker.current_tree_check', side_effect=slow_check):
            self.page.start_check()
            self.assertTrue(entered.wait(2))
            self.assertFalse(self.win.close())
            self.assertTrue(self.win.isVisible())
            release.set()
            self.settle(lambda: not self.win.isVisible())


if __name__ == '__main__':
    unittest.main()
