"""Exercise the viewer preferences at the dialog and CLI entry points."""

import os
from pathlib import Path
from string import Formatter
import tempfile
import unittest
from unittest import mock

from compare_tool import theme
from compare_tool import config as app_config
from compare_tool.messages import Message
from compare_tool.qtviewer.i18n import Texts
from compare_tool.qtviewer.vi import VI

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QDialogButtonBox
    from compare_tool.qtviewer.app import MainWindow
    from compare_tool.qtviewer.dialogs import published_release_notes
    from compare_tool.config import SettingsStore
    from compare_tool.qtviewer.settings import Preferences, SettingsDialog
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


class TestCatalog(unittest.TestCase):
    def test_placeholders_match_and_nested_templates_preserve_technical_values(self):
        def fields(template):
            return [field for _, field, _, _ in Formatter().parse(template) if field is not None]

        for en, vi in VI.items():
            with self.subTest(en=en):
                self.assertEqual(fields(en), fields(vi))
        detail = Message('{} Pattern: {}',
                         Message('The API matches ignore_rte_call_regex.'), '^Rte_Call_{Foo}')
        self.assertEqual(Texts('en')(detail), str(detail))
        self.assertEqual(Texts('vi')(detail),
                         'API khớp ignore_rte_call_regex. Mẫu regex: ^Rte_Call_{Foo}')


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'settings.yaml'
        self.store = SettingsStore(self.path)

    def window(self, theme_name=None):
        win = MainWindow(theme_name=theme_name, settings=self.store)
        win.show()
        self.addCleanup(win.close)
        return win

    def edit_dialog(self, win, button, policy=None):
        def edit():
            dlg = QApplication.activeModalWidget()
            dlg.language.setCurrentIndex(dlg.language.findData('vi'))
            dlg.theme.setCurrentIndex(dlg.theme.findData(theme.DARK))
            if policy is not None:
                dlg.policy_editor.set_policy(policy)
            dlg.buttons.button(button).click()

        QTimer.singleShot(0, edit)
        win.act_settings.trigger()

    def test_default_save_cancel_reload_and_cli_override(self):
        win = self.window()
        self.assertEqual(win._prefs, Preferences())
        self.assertEqual(win._theme, theme.LIGHT)
        self.assertEqual(win.act_settings.text(), 'Settings…')

        self.edit_dialog(win, QDialogButtonBox.Cancel)
        self.assertEqual(win._prefs, Preferences())
        self.assertFalse(self.path.exists())
        self.edit_dialog(win, QDialogButtonBox.Save)
        self.assertEqual(win.act_settings.text(), 'Cài đặt…')
        self.assertEqual(win.view_tabs.tabText(1), 'So sánh')
        self.assertEqual(win.show_comment.text(), 'Comment')
        self.assertEqual(win.show_unimportant.text(), 'Unimportant')
        self.assertEqual(win._prefs, Preferences('vi', theme.DARK, True, True, False))
        self.assertEqual(win._theme, theme.DARK)
        win.close()

        self.store = SettingsStore(self.path)
        reopened = self.window()
        self.assertEqual(reopened._prefs, win._prefs)
        self.assertEqual(reopened._theme, theme.DARK)
        reopened.close()
        override = self.window(theme.LIGHT)
        self.assertEqual(override._theme, theme.LIGHT)
        self.assertEqual(Preferences.from_config(SettingsStore(self.path).config).theme, theme.DARK)

    def test_retired_settings_keys_load_without_a_banner(self):
        path = Path(self.tmp.name) / 'legacy.yaml'
        path.write_text('schema_version: 1\ncompare:\n  exit_zero: true\n'
                        '  skip_var_renames: true\n  exclude: [kept.c]\n', encoding='utf-8')
        store = SettingsStore(path)
        self.assertEqual(store.config['compare']['exclude'], ['kept.c'])
        self.assertNotIn('exit_zero', store.config['compare'])
        win = MainWindow(settings=store)
        self.addCleanup(win.close)
        self.assertTrue(win.banner.isHidden())
        # a launch with two folders starts a scan, which resets the banner
        demo = Path(__file__).parent / 'fixtures' / 'demo'
        scanning = MainWindow(str(demo / 'old'), str(demo / 'new'),
                              settings=SettingsStore(path))
        self.addCleanup(scanning.close)
        self.assertTrue(scanning.banner.isHidden())
        # a legacy --config file reaches the viewer through main() the same way
        from compare_tool.main import main
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch, \
                mock.patch('sys.stderr') as stderr:
            self.assertEqual(main(['--qt', '--config', str(path)]), 0)
        stderr.write.assert_not_called()
        personal = Path(self.tmp.name) / 'personal.yaml'
        app_config.save(personal, app_config.defaults())
        cli = MainWindow(*launch.call_args.args, **launch.call_args.kwargs,
                         settings=SettingsStore(personal))
        self.addCleanup(cli.close)
        self.assertTrue(cli.banner.isHidden())

    def test_unreadable_settings_show_a_banner_until_saved(self):
        path = Path(self.tmp.name) / 'broken.yaml'
        path.write_text('schema_version: 1\ncompare:\n  skip_var_rename: true\n', encoding='utf-8')
        with mock.patch.object(app_config, 'settings_path', return_value=path):
            win = MainWindow()
        self.addCleanup(win.close)
        self.assertFalse(win.banner.isHidden())
        self.assertIn('Settings could not be loaded', win.banner.text())

    def test_settings_is_shared_by_both_workspaces(self):
        win = self.window()
        win.views.setCurrentIndex(0)
        self.edit_dialog(win, QDialogButtonBox.Save)
        self.assertIs(win.views.currentWidget(), win.code_check)
        dialog = SettingsDialog(win, win._config, win._text)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.windowTitle(), 'Cài đặt')
        self.assertEqual(dialog.buttons.button(QDialogButtonBox.Save).text(), 'Lưu')

    def test_policy_is_saved_only_when_settings_are_accepted(self):
        win = self.window()
        policy = app_config.defaults()['code_check']['policy']
        policy['forbidden_functions'] = ['banned']
        self.edit_dialog(win, QDialogButtonBox.Cancel, policy)
        self.assertEqual(win.code_check.check_settings()['policy']['forbidden_functions'], [])
        self.assertFalse(self.path.exists())
        self.edit_dialog(win, QDialogButtonBox.Save, policy)
        self.assertEqual(win.code_check.check_settings()['policy']['forbidden_functions'], ['banned'])
        self.assertEqual(SettingsStore(self.path).config['code_check']['policy']['forbidden_functions'],
                         ['banned'])

    def test_cli_passes_only_explicit_theme_to_viewer(self):
        from compare_tool.main import main
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            self.assertEqual(main(['--qt']), 0)
            self.assertIsNone(launch.call_args.kwargs['theme_name'])
            self.assertEqual(main(['--qt', '--theme', 'dark']), 0)
            self.assertEqual(launch.call_args.kwargs['theme_name'], 'dark')

    def test_repair_settings_live_on_the_code_check_page_and_keep_the_check(self):
        win = self.window()
        win.code_check.check = object()          # a finished check must not go stale
        win.code_check._set_status('PASS', 'state-ready')
        with mock.patch.object(type(win.code_check), 'repair_settings_changed') as changed:
            def edit(dialog):
                self.assertTrue(dialog.repair.isVisibleTo(dialog))
                dialog.codegen_root.setText('../work/codegen')
                dialog.repair_xsd.setText('C:/schema/AUTOSAR_00047.xsd')
                return 1
            with mock.patch.object(SettingsDialog, 'exec', edit):
                win.act_settings_check.trigger()
        changed.assert_called_once_with()
        self.assertEqual(win.code_check.status.text(), 'PASS')
        self.assertEqual(app_config.load(self.path)['repair'],
                         {'codegen_root': '../work/codegen', 'xsd': 'C:/schema/AUTOSAR_00047.xsd'})
        self.assertEqual(win._repair_settings()['xsd'], 'C:/schema/AUTOSAR_00047.xsd')
        dialog = SettingsDialog(win, win._config, win._text)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.codegen_root.text(), '../work/codegen')
        dialog._restore_defaults()
        self.assertEqual((dialog.codegen_root.text(), dialog.repair_xsd.text()), ('', ''))

    def test_save_and_cancel_write_the_settings_file(self):
        win = self.window()
        self.edit_dialog(win, QDialogButtonBox.Cancel)
        self.assertFalse(self.path.exists())
        self.edit_dialog(win, QDialogButtonBox.Save)
        self.assertEqual(app_config.load(self.path)['appearance']['language'], 'vi')
        self.assertEqual(SettingsStore(self.path).config['appearance']['language'], 'vi')

    def test_dialog_has_three_tabs_and_keeps_options_it_does_not_show(self):
        value = app_config.defaults()
        value['report'].update(theme='light', enabled=False, max_diff_lines=40)
        value['compare'].update(arxml_only=True, check_consistency=True)
        dialog = SettingsDialog(None, value, Texts('en'))
        self.addCleanup(dialog.close)
        self.assertEqual([dialog.tabs.tabText(i) for i in range(dialog.tabs.count())],
                         ['General', 'Code Check', 'Compare'])
        for name in ('report_theme', 'report_enabled', 'max_lines', 'arxml_only', 'check_consistency'):
            self.assertFalse(hasattr(dialog, name), name)
        self.assertEqual(dialog.config(), value)
        # Export and Import carry them too; Restore Defaults resets them
        out = Path(self.tmp.name) / 'exported.yaml'
        with mock.patch('compare_tool.qtviewer.settings.QFileDialog.getSaveFileName',
                        return_value=(str(out), '')):
            dialog._export_config()
        self.assertEqual(app_config.load(out), value)
        other = SettingsDialog(None, app_config.defaults(), Texts('en'))
        self.addCleanup(other.close)
        with mock.patch('compare_tool.qtviewer.settings.QFileDialog.getOpenFileName',
                        return_value=(str(out), '')):
            other._import_config()
        self.assertEqual(other.config(), value)
        other._restore_defaults()
        self.assertEqual(other.config(), app_config.defaults())

    def test_cli_scan_overrides_are_the_settings_draft_and_stale_baseline(self):
        from compare_tool.main import main
        path = self.path
        app_config.save(path, app_config.defaults())
        rule_file = Path(self.tmp.name) / 'rules.json'
        rule_file.write_text('{"rules": [{"name": "stamp", "pattern": "STAMP_[0-9]+"}]}', encoding='utf-8')
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            self.assertEqual(main(['--qt', '--exclude', '*.c',
                                   '--rules', str(rule_file)]), 0)
        win = MainWindow(*launch.call_args.args, **launch.call_args.kwargs, settings=SettingsStore(path))
        self.addCleanup(win.close)
        self.assertEqual(app_config.load(path), app_config.defaults())
        win.show_comment.trigger()
        win.show_unimportant.trigger()
        saved = app_config.load(path)
        self.assertFalse(saved['display']['comment'])
        self.assertFalse(saved['display']['unimportant'])
        self.assertEqual(saved['compare'], app_config.defaults()['compare'])
        self.assertEqual(Preferences.from_config(SettingsStore(path).config), win._prefs)
        # View > Hide identical saves its own key; the dialog carries it through
        win.act_hide_identical.trigger()
        self.assertTrue(app_config.load(path)['display']['hide_identical'])
        self.assertEqual(app_config.load(path)['compare'], app_config.defaults()['compare'])
        win._raw_results = {'kept.h': {'status': 'identical'}}
        win.act_export.setEnabled(True)
        self.edit_dialog(win, QDialogButtonBox.Save)
        self.assertEqual(win.exclude, ('*.c',))
        self.assertEqual([rule.name for rule in win.user_rules], ['stamp'])
        self.assertEqual(app_config.load(path)['compare']['exclude'], ['*.c'])
        self.assertFalse(win.show_comment.isChecked())
        self.assertFalse(win.show_unimportant.isChecked())
        self.assertEqual(app_config.load(path)['display'],
                         {'comment': False, 'unimportant': False, 'hide_identical': True,
                          'muted_rules': []})
        self.assertTrue(win.act_export.isEnabled())

        def change_scope(dialog):
            dialog.compare_exclude.clear()
            return 1

        with mock.patch.object(SettingsDialog, 'exec', change_scope):
            win.act_settings.trigger()
        self.assertEqual(win.exclude, ())
        self.assertEqual(win._raw_results, {})
        self.assertFalse(win.act_export.isEnabled())

    def test_explicit_negative_gui_flags_override_personal_config(self):
        from compare_tool.main import main
        path = self.path
        value = app_config.defaults()
        value['compare'].update(arxml_only=True, exclude=['*.c'])
        app_config.save(path, value)
        with mock.patch('compare_tool.qtviewer.run_viewer', return_value=0) as launch:
            self.assertEqual(main(['--qt', '--no-arxml-only', '--clear-exclude']), 0)
        win = MainWindow(*launch.call_args.args, **launch.call_args.kwargs, settings=SettingsStore(path))
        self.addCleanup(win.close)
        self.assertFalse(win.arxml_only)
        self.assertEqual(win.exclude, ())
        self.assertEqual(app_config.load(path), value)

    def test_save_never_writes_launch_overrides_of_options_the_dialog_hides(self):
        value = app_config.defaults()
        value['report']['max_diff_lines'] = 7
        app_config.save(self.path, value)
        launch = app_config.defaults()
        launch['report'].update(theme='light', max_diff_lines=99)
        launch['compare']['check_consistency'] = True
        win = MainWindow(arxml_only=True, settings=SettingsStore(self.path), app_config=launch)
        self.addCleanup(win.close)
        self.assertTrue(win.arxml_only)
        self.edit_dialog(win, QDialogButtonBox.Save)   # an unrelated change: language and theme
        saved = app_config.load(self.path)
        self.assertEqual(saved['appearance']['language'], 'vi')
        self.assertFalse(saved['compare']['arxml_only'])
        self.assertFalse(saved['compare']['check_consistency'])
        self.assertEqual(saved['report'], value['report'])
        # ... while the launch overrides stay in effect for this session
        self.assertTrue(win.arxml_only)
        self.assertEqual(win._config['report']['max_diff_lines'], 99)
        self.assertTrue(win._config['compare']['check_consistency'])

    def test_scope_save_preserves_unreadable_settings_until_explicit_recovery(self):
        path = self.path
        original = b'schema_version: 999\ncompare:\n  exclude: [critical.c]\n'
        path.write_bytes(original)
        with mock.patch('compare_tool.config.settings_path', return_value=path):
            win = MainWindow()
        self.addCleanup(win.close)

        def edit_scope(dialog):
            dialog.check_exclude.setPlainText('*.bak')
            return 1

        with mock.patch.object(SettingsDialog, 'exec', edit_scope), \
                mock.patch('compare_tool.qtviewer.app.QMessageBox.warning') as warning:
            win.act_settings.trigger()
        warning.assert_called_once()   # recovery required before saving
        self.assertEqual(path.read_bytes(), original)

        dialog = SettingsDialog(win, win._config, win._text)
        self.addCleanup(dialog.deleteLater)
        with mock.patch('compare_tool.qtviewer.settings.QFileDialog.getSaveFileName',
                        return_value=(str(path), '')), mock.patch(
                            'compare_tool.qtviewer.settings.QMessageBox.warning') as warning:
            dialog._export_config()
        warning.assert_called_once()
        self.assertEqual(path.read_bytes(), original)

        def restore(dialog):
            dialog._restore_defaults()
            dialog.check_exclude.setPlainText('*.bak')
            return 1

        with mock.patch.object(SettingsDialog, 'exec', restore):
            win.act_settings.trigger()
        self.assertEqual(app_config.load(path)['code_check']['exclude'], ['*.bak'])

    def test_policy_editor_round_trip_lists_rules_mappings_and_exceptions(self):
        policy = app_config.defaults()['code_check']['policy']
        policy['forbidden_rte_prefixes'] = ['Rte_IRead_', 'Rte_Ω_']
        policy['ignore_rte_call_regex'] = [' Rte_Call_Test ']
        policy['rules']['orphan_access'] = 'skip'
        policy['function_mappings'] = [{
            'file': 'src/Ω.c', 'function': 'Run_Task',
            'runnable': '/Component/Run_Task', 'reason': 'Reviewed mapping',
        }]
        policy['exceptions'] = [{
            'rule': 'orphan_access', 'reason': 'Generated stub',
            'file': 'src/Ω.c', 'swc': '/Component',
        }]
        policy['no_rte_expected'] = 'Library-only code'
        config = app_config.defaults()
        config['code_check']['policy'] = policy
        dialog = SettingsDialog(None, config, Texts('en'))
        self.addCleanup(dialog.close)
        self.assertFalse(hasattr(dialog, 'policy_data'))
        self.assertEqual(dialog.policy_editor.policy(), policy)
        editor = dialog.policy_editor
        with mock.patch('compare_tool.qtviewer.policy_editor.QInputDialog.getText',
                        return_value=('Rte_New_', True)):
            editor._add_list_item('forbidden_rte_prefixes')
        self.assertEqual(editor.lists['forbidden_rte_prefixes'].count(), 3)
        editor.lists['forbidden_rte_prefixes'].setCurrentRow(2)
        editor._remove_list_item('forbidden_rte_prefixes')
        editor.lists['forbidden_rte_prefixes'].item(1).setText('Rte_Changed_')
        editor.rules['orphan_access'].setCurrentIndex(
            editor.rules['orphan_access'].findData('warn'))
        editor.mappings.item(0, 3).setText('Reviewed again')
        editor.exceptions.item(0, 1).setText('Known generated stub')
        updated = dialog.config()['code_check']['policy']
        self.assertEqual(updated['ignore_rte_call_regex'], [' Rte_Call_Test '])
        self.assertEqual(updated['forbidden_rte_prefixes'], ['Rte_IRead_', 'Rte_Changed_'])
        self.assertEqual(updated['rules']['orphan_access'], 'warn')
        self.assertEqual(updated['function_mappings'][0]['reason'], 'Reviewed again')
        self.assertEqual(updated['exceptions'][0]['reason'], 'Known generated stub')
        self.assertEqual(updated['exceptions'][0]['swc'], '/Component')
        self.assertEqual(updated['no_rte_expected'], 'Library-only code')
        editor._add_row(editor.exceptions, ('rule', 'reason', 'file', 'swc', 'runnable', 'port'))
        with self.assertRaises(ValueError):
            dialog.config()

    def test_policy_file_import_updates_editable_draft(self):
        path = Path(self.tmp.name) / 'policy.json'
        path.write_text('{"rules": {"orphan_access": "off"}, '
                        '"forbidden_functions": ["UnsafeCall"]}', encoding='utf-8')
        dialog = SettingsDialog(None, app_config.defaults(), Texts('vi'))
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.import_policy.text(), 'Nhập file policy…')
        with mock.patch('compare_tool.qtviewer.settings.QFileDialog.getOpenFileName',
                        return_value=(str(path), '')) as pick:
            dialog.import_policy.click()
        self.assertEqual(pick.call_args.args[2], '')   # first import: no folder yet
        self.assertEqual(dialog.policy_editor.rules['orphan_access'].currentData(), 'off')
        self.assertEqual(dialog.policy_editor.lists['forbidden_functions'].item(0).text(),
                         'UnsafeCall')
        dialog.policy_editor.rules['orphan_access'].setCurrentIndex(
            dialog.policy_editor.rules['orphan_access'].findData('warn'))
        self.assertEqual(dialog.config()['code_check']['policy']['rules']['orphan_access'], 'warn')
        self.assertEqual(dialog.policy_editor.tabs.tabText(0), 'Mẫu và tên')

        bad = Path(self.tmp.name) / 'bad-policy.json'
        bad.write_text('{"rules": {"orphan_access": "invalid"}}', encoding='utf-8')
        before = dialog.policy_editor.policy()
        with mock.patch('compare_tool.qtviewer.settings.QFileDialog.getOpenFileName',
                        return_value=(str(bad), '')) as pick:
            with mock.patch('compare_tool.qtviewer.settings.QMessageBox.warning') as warning:
                dialog._pick_policy()
        warning.assert_called_once()
        self.assertEqual(pick.call_args.args[2], str(path.parent))   # starts where the last import was
        self.assertEqual(dialog.policy_editor.policy(), before)

    def test_code_check_scope_lives_in_settings_and_reruns_the_check(self):
        path = self.path
        win = self.window()
        self.assertFalse(hasattr(win.code_check, 'excludes'))   # no editor on the screen
        dialog = SettingsDialog(win, win._config, win._text)
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.check_scope.isVisibleTo(dialog) or not dialog.isVisible())

        def edit_scope(dialog):
            dialog.check_exclude.setPlainText('session/*.c\n')
            dialog.check_ignore.setText('^Session_')
            return 1

        with mock.patch.object(SettingsDialog, 'exec', edit_scope), \
                mock.patch.object(win.code_check, 'run') as rerun:
            win.act_settings.trigger()
        rerun.assert_called_once()
        saved = app_config.load(path)['code_check']
        self.assertEqual((saved['exclude'], saved['ignore_regex']), (['session/*.c'], '^Session_'))
        self.assertEqual(win.code_check.input_context().exclude, ('session/*.c',))
        self.assertEqual(win.code_check.input_context().ignore, '^Session_')

        def bad_regex(dialog):
            dialog.check_ignore.setText('[')
            return 1

        with mock.patch.object(SettingsDialog, 'exec', bad_regex), \
                mock.patch('compare_tool.qtviewer.app.QMessageBox.warning') as warning:
            win.act_settings.trigger()
        warning.assert_called_once()
        self.assertEqual(app_config.load(path)['code_check']['ignore_regex'], '^Session_')

    def test_release_notes_show_only_dated_sections(self):
        changelog = ('# Changelog\n\n## [Unreleased]\n\nPending\n\n'
                     '## [2.0.0] — 2026-11-06\n\nPublished\n\n'
                     '## [0.4.0] and earlier\n\nUndated\n')
        self.assertEqual(published_release_notes(changelog),
                         '## [2.0.0] — 2026-11-06\n\nPublished')
