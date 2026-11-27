"""Custom rules in the viewer: layers, per-rule toggles, notes and the Settings editor."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from compare_tool import config as app_config
from compare_tool import userrules
from compare_tool.qtviewer.i18n import Texts

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog
    from compare_tool.config import SettingsStore
    from compare_tool.qtviewer.app import MainWindow
    from compare_tool.qtviewer.formats_editor import (FileFormatDialog, FileFormatsEditor,
                                                      RuleDialog)
    from compare_tool.qtviewer.settings import SettingsDialog
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


def _formats(*formats):
    return list(userrules.validate_formats(list(formats)))


def _layer(source, label, *formats):
    return userrules.RuleLayer(source, label, tuple(_formats(*formats)))


def _fmt(name, masks, *rules):
    return {'name': name, 'masks': list(masks), 'rules': list(rules)}


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestRulesInTheViewer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'settings.yaml'
        app_config.save(self.path, app_config.defaults())
        self.old, self.new = self.root / 'old', self.root / 'new'
        self.old.mkdir()
        self.new.mkdir()

    def put(self, rel, old, new):
        (self.old / rel).write_text(old, encoding='utf-8')
        (self.new / rel).write_text(new, encoding='utf-8')

    def window(self, project=None, warnings=(), settings=None):
        win = MainWindow(str(self.old), str(self.new), settings=settings or SettingsStore(self.path),
                         project_rules=project, rules_warnings=warnings)
        win.resize(1200, 800)
        win.show()
        self.addCleanup(win.close)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self.app.processEvents()
            if (win._raw_results and not (win.worker and win.worker.isRunning())
                    and not win.code_check.is_running()):
                break
            time.sleep(0.01)
        else:
            self.fail('scan did not finish')
        for _ in range(10):
            self.app.processEvents()
        return win

    def two_rules(self):
        return _layer('project', 'rules.json', _fmt('text', ['*.txt'],
                      {'name': 'stamp', 'pattern': r'BUILD_\d+'},
                      {'name': 'banner', 'type': 'line', 'pattern': '^// gen'}))

    def test_the_menu_lists_each_rule_and_toggles_only_that_rule(self):
        self.put('a.txt', 'x BUILD_1\nreal 1\n', 'x BUILD_2\nreal 2\n')
        self.put('b.txt', '// gen 1\nsame\n', '// gen 2\nsame\n')
        win = self.window(self.two_rules())
        self.assertTrue(win._rules_action.isVisible())
        actions = win.rules_button.menu().actions()
        self.assertEqual([a.text() for a in actions], ['stamp (1)', 'banner (1)'])
        self.assertTrue(all(a.isChecked() for a in actions))
        raw = dict(win._raw_results)
        tree_before = win.tree.topLevelItemCount()
        self.assertEqual(win._muted_categories(), ())
        actions[0].setChecked(False)
        self.assertEqual(win._muted_categories(), ('rule:stamp',))
        self.assertEqual(win._raw_results, raw)
        self.assertEqual(win.results, raw)
        self.assertEqual(win.tree.topLevelItemCount(), tree_before)
        saved = app_config.load(self.path)
        self.assertEqual(saved['display']['muted_rules'], ['stamp'])
        self.assertEqual(saved['compare'], app_config.defaults()['compare'])
        # Unimportant never mutes a custom rule's rows
        win.show_unimportant.trigger()
        self.assertEqual(win._muted_categories(), ('minor', 'rule:stamp'))
        self.assertTrue(win.rules_button.menu().actions()[1].isChecked())

    def test_navigation_skips_a_file_whose_only_hunks_are_a_muted_rule(self):
        self.put('a.txt', 'x BUILD_1\n', 'x BUILD_2\n')
        self.put('b.txt', 'real 1\n', 'real 2\n')
        win = self.window(self.two_rules())
        self.assertTrue(win._is_nav('a.txt'))
        self.assertTrue(win._is_nav('b.txt'))
        win.rules_button.menu().actions()[0].setChecked(False)
        self.assertFalse(win._is_nav('a.txt'))
        self.assertTrue(win._is_nav('b.txt'))
        win.rules_button.menu().actions()[0].setChecked(True)
        self.assertTrue(win._is_nav('a.txt'))

    def test_the_toggle_state_survives_a_restart(self):
        self.put('a.txt', 'x BUILD_1\n', 'x BUILD_2\n')
        win = self.window(self.two_rules())
        win.rules_button.menu().actions()[1].setChecked(False)
        win.close()
        again = self.window(self.two_rules(), settings=SettingsStore(self.path))
        self.assertEqual(again._muted_categories(), ('rule:banner',))
        self.assertFalse(again.rules_button.menu().actions()[1].isChecked())

    def test_no_rules_no_button(self):
        self.put('a.txt', 'one\n', 'two\n')
        win = self.window()
        self.assertFalse(win._rules_action.isVisible())
        self.assertEqual(win.rules_button.menu().actions(), [])

    def test_settings_save_never_writes_the_project_rules(self):
        self.put('a.txt', 'x BUILD_1\n', 'x BUILD_2\n')
        win = self.window(self.two_rules())
        self.assertEqual([r.name for r in win.user_rules], ['stamp', 'banner'])
        with mock.patch.object(SettingsDialog, 'exec', lambda dialog: QDialog.Accepted):
            win.act_settings.trigger()
        saved = app_config.load(self.path)
        self.assertEqual(saved['compare']['file_formats'], [])
        self.assertEqual([r.name for r in win.user_rules], ['stamp', 'banner'])

    def test_a_conflicting_project_rule_shows_a_notice_that_survives_a_rescan(self):
        self.put('a.txt', 'x BUILD_1\n', 'x BUILD_2\n')
        value = app_config.defaults()
        value['compare']['file_formats'] = [_fmt('t', ['*.txt'], {'name': 'stamp', 'pattern': 'BUILD_1'})]
        app_config.save(self.path, value)
        project = _layer('project', 'rules.json', _fmt('text', ['*.txt'],
                         {'name': 'stamp', 'pattern': r'BUILD_\d+'}))
        win = self.window(project, warnings=('rule \'x\' skipped',))
        self.assertFalse(win.banner.isHidden())
        text = win.banner.text()
        self.assertIn("rule 'x' skipped", text)
        self.assertIn('the name is already used by settings', text)
        win._start_scan()
        deadline = time.monotonic() + 30
        while win.worker and win.worker.isRunning() and time.monotonic() < deadline:
            self.app.processEvents()
        for _ in range(10):
            self.app.processEvents()
        self.assertFalse(win.banner.isHidden())
        self.assertEqual(win.banner.text(), text)
        # the settings change removes the clash: the notice goes with it
        win._project_warnings = ()
        value['compare']['file_formats'] = []
        win._settings.save(value)
        win._apply_compare_config()
        win._show_rules_notice()
        self.assertTrue(win.banner.isHidden())

    def test_a_skip_note_is_visible_in_the_header_and_the_counts(self):
        self.put('m.c', 'int a;\n// BEGIN\nx\n// END\nint b;\n', 'int a;\n// BEGIN\ny\nint b;\n')
        layer = _layer('project', 'rules.json', _fmt('c', ['*.c'],
                       {'name': 'tool', 'type': 'block', 'start': 'BEGIN', 'end': 'END'}))
        win = self.window(layer)
        self.assertIn('custom rule note', win.counts_label.text())
        win._reselect('m.c')
        self.app.processEvents()
        self.assertIn('Custom rule tool not applied to CURRENT', win.diff._header.text())

    def test_raw_results_stay_the_same_across_toggles(self):
        self.put('a.txt', 'x BUILD_1\n', 'x BUILD_2\n')
        win = self.window(self.two_rules())
        before = {rel: dict(r) for rel, r in win._raw_results.items()}
        for _ in range(2):
            win.rules_button.menu().actions()[0].toggle()
            win.show_comment.trigger()
        self.assertEqual(win._raw_results, before)
        self.assertEqual(win._raw_results['a.txt']['status'], 'ignorable-only')


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestFormatsEditor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tr = Texts('en')

    def editor(self, project=None):
        editor = FileFormatsEditor(self.tr, project)
        self.addCleanup(editor.close)
        return editor

    def test_each_type_round_trips_through_the_editor(self):
        editor = self.editor()
        editor.add_format('C sources', ['*.c', '*.h'])
        specs = [userrules.rule_spec({'name': 'build', 'pattern': r'B\d+', 'replacement': 'B'}),
                 userrules.rule_spec({'name': 'banner', 'type': 'line', 'pattern': '^// gen'}),
                 userrules.rule_spec({'name': 'tool', 'type': 'block', 'start': 'BEGIN', 'end': 'END'})]
        for spec in specs:
            editor.add_rule(0, spec)
        items = editor.formats()
        self.assertEqual([r['type'] for r in items[0]['rules']], ['replace', 'line', 'block'])
        again = self.editor()
        again.set_formats(items)
        self.assertEqual(again.formats(), items)
        self.assertEqual(app_config.validate(dict(app_config.defaults(), **{
            'compare': dict(app_config.defaults()['compare'], file_formats=items)}))
            ['compare']['file_formats'], items)

    def test_a_duplicate_name_or_bad_regex_is_refused(self):
        editor = self.editor()
        editor.add_format('C', ['*.c'])
        editor.add_rule(0, userrules.rule_spec({'name': 'a', 'pattern': 'x1'}))
        with self.assertRaises(ValueError):
            editor.add_rule(0, userrules.rule_spec({'name': 'a', 'pattern': 'y1'}))
        with self.assertRaises(ValueError):
            editor.add_format('C', ['*.h'])
        with self.assertRaises(ValueError):
            userrules.rule_spec({'name': 'b', 'pattern': '('})
        self.assertEqual(len(editor.formats()[0]['rules']), 1)

    def test_the_rule_dialog_keeps_itself_open_with_the_error(self):
        editor = self.editor()
        editor.add_format('C', ['*.c'])
        dialog = RuleDialog(self.tr, masks=('*.c',), check=lambda spec: editor._check_rule(0, None, spec))
        self.addCleanup(dialog.close)
        dialog.name.setText('a')
        dialog.pattern.setText('(')
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIn('bad regex', dialog.error.text())
        dialog.pattern.setText('x1')
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.spec().pattern, 'x1')

    def test_the_format_dialog_validates_masks(self):
        editor = self.editor()
        dialog = FileFormatDialog(self.tr, check=lambda n, m: editor._check_format(None, n, m))
        self.addCleanup(dialog.close)
        dialog.name.setText('C')
        dialog.masks.setText('')
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertTrue(dialog.error.text())
        dialog.masks.setText('*.c; *.h')
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.value(), ('C', ['*.c', '*.h']))

    def test_test_shows_ignored_lines_and_an_unterminated_marker_reason(self):
        dialog = RuleDialog(self.tr)
        self.addCleanup(dialog.close)
        dialog.name.setText('tool')
        dialog.type.setCurrentIndex(dialog.type.findData('block'))
        dialog.start.setText('BEGIN')
        dialog.end.setText('END')
        dialog.sample.setPlainText('a\nBEGIN\nx\ny\nEND\nb')
        dialog.run_test()
        self.assertEqual(dialog.test_result.text(), '2 line(s) ignored: 3, 4')
        dialog.sample.setPlainText('a\nBEGIN\nx\nb')
        dialog.run_test()
        self.assertIn('start marker on line 2 has no end marker', dialog.test_result.text())
        dialog.sample.setPlainText('a\nb')
        dialog.run_test()
        self.assertEqual(dialog.test_result.text(), 'No line matches.')
        dialog.pattern.setText('ignored for block')
        dialog.start.setText('(')
        dialog.run_test()
        self.assertIn('bad regex', dialog.test_result.text())

    def test_import_appends_legacy_and_v2_and_a_conflict_imports_nothing(self):
        editor = self.editor()
        editor.add_format('C', ['*.c'])
        editor.add_rule(0, userrules.rule_spec({'name': 'a', 'pattern': 'x1'}))
        legacy = self.root / 'legacy.json'
        legacy.write_text(json.dumps([{'name': 'b', 'pattern': 'y1', 'extensions': ['.h']}]),
                          encoding='utf-8')
        v2 = self.root / 'v2.json'
        v2.write_text(json.dumps({'version': 2, 'file_formats': [
            _fmt('C', ['*.cpp'], {'name': 'c', 'type': 'line', 'pattern': '^//'})]}), encoding='utf-8')
        editor.import_path(legacy)
        editor.import_path(v2)
        items = editor.formats()
        self.assertEqual([f['name'] for f in items], ['C', '*.h', 'C (2)'])
        before = editor.formats()
        clash = self.root / 'clash.json'
        clash.write_text(json.dumps({'version': 2, 'file_formats': [
            _fmt('Other', ['*.c'], {'name': 'a', 'pattern': 'z1'})]}), encoding='utf-8')
        with self.assertRaises(ValueError):
            editor.import_path(clash)
        bad = self.root / 'bad.json'
        bad.write_text(json.dumps({'version': 2, 'file_formats': [
            _fmt('Other', ['*.c'], {'name': 'q', 'pattern': '('})]}), encoding='utf-8')
        with self.assertRaises(ValueError):
            editor.import_path(bad)
        self.assertEqual(editor.formats(), before)

    def test_export_writes_a_file_that_rules_loads(self):
        editor = self.editor()
        editor.add_format('C', ['*.c'])
        editor.add_rule(0, userrules.rule_spec({'name': 'a', 'type': 'line', 'pattern': '^//'}))
        out = self.root / 'rules.json'
        editor.export_path(out)
        formats, warnings = userrules.load(out, strict=True)
        self.assertEqual(warnings, [])
        self.assertEqual(userrules.formats_as_items(formats), editor.formats())

    def test_move_delete_and_enable(self):
        editor = self.editor()
        editor.add_format('One', ['*.c'])
        editor.add_format('Two', ['*.h'])
        editor.tree.setCurrentItem(editor.tree.topLevelItem(1))
        editor.move_selected(-1)
        self.assertEqual([f['name'] for f in editor.formats()], ['Two', 'One'])
        editor.tree.topLevelItem(0).setCheckState(0, Qt.Unchecked)
        self.assertFalse(editor.formats()[0].get('enabled', True))
        editor.delete_selected()
        self.assertEqual([f['name'] for f in editor.formats()], ['One'])

    def test_project_formats_are_listed_read_only_and_never_returned(self):
        project = _layer('project', 'rules.json', _fmt('Proj', ['*.c'], {'name': 'p', 'pattern': 'x1'}))
        editor = self.editor(project)
        editor.add_format('Mine', ['*.h'])
        self.assertEqual([f['name'] for f in editor.formats()], ['Mine'])
        head = editor.tree.topLevelItem(1)
        self.assertEqual(head.text(0), 'Project rules file')
        self.assertEqual(head.text(1), 'rules.json')
        self.assertEqual(head.flags(), Qt.NoItemFlags)
        self.assertEqual(head.child(0).flags(), Qt.NoItemFlags)
        editor.tree.clearSelection()
        editor.tree.setCurrentItem(head.child(0))
        self.assertEqual(editor.tree.selectedItems(), [])
        self.assertFalse(editor.buttons['edit'].isEnabled())
        self.assertFalse(editor.buttons['delete'].isEnabled())

    def test_the_settings_dialog_saves_the_editor_and_keeps_three_tabs(self):
        dialog = SettingsDialog(None, app_config.defaults(), self.tr)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.tabs.count(), 3)
        dialog.formats_editor.add_format('C', ['*.c', '*.h'])
        dialog.formats_editor.add_rule(0, userrules.rule_spec({'name': 'a', 'pattern': 'x1'}))
        saved = dialog.config()
        self.assertEqual(saved['compare']['file_formats'][0]['masks'], ['*.c', '*.h'])
        dialog._restore_defaults()
        self.assertEqual(dialog.formats_editor.formats(), [])
        dialog.formats_editor.add_format('C', ['*.c'])
        out = self.root / 'cfg.yaml'
        with mock.patch('compare_tool.qtviewer.settings.QFileDialog.getSaveFileName',
                        return_value=(str(out), '')):
            dialog._export_config()
        self.assertEqual(app_config.load(out)['compare']['file_formats'][0]['name'], 'C')

    def test_vietnamese_labels_are_translated(self):
        vi = Texts('vi')
        editor = FileFormatsEditor(vi)
        self.addCleanup(editor.close)
        self.assertEqual(editor.buttons['add_format'].text(), 'Thêm định dạng…')
        self.assertEqual(editor.import_button.text(), 'Nhập quy tắc…')
        dialog = RuleDialog(vi)
        self.addCleanup(dialog.close)
        self.assertEqual([dialog.type.itemText(i) for i in range(dialog.type.count())],
                         ['Bỏ qua đoạn khớp', 'Bỏ qua dòng khớp', 'Bỏ qua khối giữa hai dấu'])


if __name__ == '__main__':
    unittest.main()
