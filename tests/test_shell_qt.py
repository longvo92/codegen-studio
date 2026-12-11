"""Application shell: menu bar, recent sources and the window-state sidecar."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

from compare_tool import config as app_config
from compare_tool import theme

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog

    from compare_tool.qtviewer.app import MainWindow
    from compare_tool.config import SettingsStore
    from compare_tool.qtviewer.settings import SettingsDialog
    from compare_tool.qtviewer.shell import (MAX_RECENT, STATE_FILE, WindowState,
                                             entry_available, folders_entry, git_entry)
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

DEMO = Path(__file__).parent / 'fixtures' / 'demo'


def _app():
    return QApplication.instance() or QApplication([])


def _settle(app, win, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if win._raw_results and not (win.worker and win.worker.isRunning()):
            for _ in range(5):
                app.processEvents()
            return
        time.sleep(0.01)
    raise AssertionError('scan did not finish within {}s'.format(timeout))


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestWindowState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_yaml_store_keeps_state_beside_settings_and_out_of_the_config(self):
        settings = self.dir / 'settings.yaml'
        app_config.save(settings, app_config.defaults())
        portable = settings.read_bytes()
        state = WindowState.for_store(SettingsStore(settings))
        self.assertEqual(state.path, self.dir / STATE_FILE)
        state.geometry = b'\x01\x02geometry'
        state.add_recent(folders_entry(self.dir / 'old', self.dir / 'new'))
        self.assertTrue(state.save())
        self.assertEqual(settings.read_bytes(), portable)  # no local paths in the portable config
        again = WindowState.for_store(SettingsStore(settings))
        self.assertEqual(again.geometry, b'\x01\x02geometry')
        self.assertEqual(again.recent, state.recent)
        self.assertEqual(again.error, '')

    def test_recent_is_newest_first_deduplicated_and_capped(self):
        state = WindowState()
        for n in range(MAX_RECENT + 3):
            state.add_recent(folders_entry(self.dir / 'old', self.dir / 'new{}'.format(n)))
        self.assertEqual(len(state.recent), MAX_RECENT)
        self.assertTrue(state.recent[0]['new'].endswith('new{}'.format(MAX_RECENT + 2)))
        again = folders_entry(self.dir / 'old', self.dir / 'new5')
        state.add_recent(again)
        self.assertEqual(state.recent[0], again)
        self.assertEqual(sum(e['new'] == again['new'] for e in state.recent), 1)
        state.add_recent(git_entry(self.dir, 'a' * 40, None))
        state.add_recent(git_entry(self.dir, 'a' * 40, 'b' * 40))  # another pair, kept apart
        self.assertEqual([e['kind'] for e in state.recent[:2]], ['git', 'git'])
        with self.assertRaises(ValueError):
            state.add_recent({'kind': 'folders', 'old': '', 'new': 'x'})

    def test_unreadable_state_starts_fresh_and_is_replaced_on_save(self):
        path = self.dir / STATE_FILE
        for raw in ('{not json', json.dumps({'version': 99}), json.dumps([1]),
                    json.dumps({'version': 1, 'recent': None}),
                    json.dumps({'version': 1, 'recent': 5}),
                    json.dumps({'version': 1, 'geometry': 'not base64!'})):
            path.write_text(raw, encoding='utf-8')
            state = WindowState(path)
            self.assertEqual((state.geometry, state.recent), (None, []))
            self.assertTrue(state.error)
        self.assertTrue(state.save())
        self.assertEqual(WindowState(path).error, '')

    def test_single_folder_recent_entries_round_trip(self):
        from compare_tool.qtviewer.shell import (entry_available, entry_label, entry_tooltip,
                                                 folder_entry)
        path = Path(self.tmp.name) / 'state.json'
        folder = Path(self.tmp.name) / 'P'
        folder.mkdir()
        state = WindowState(path)
        state.add_recent(folder_entry(folder))
        state.add_recent(folder_entry(folder))          # one entry per folder
        self.assertTrue(state.save())
        loaded = WindowState(path)
        self.assertEqual(loaded.recent, [{'kind': 'folder', 'path': str(folder)}])
        entry = loaded.recent[0]
        self.assertEqual(entry_label(entry, lambda t, *a: t), 'P')
        self.assertEqual(entry_tooltip(entry), str(folder))
        self.assertTrue(entry_available(entry))
        folder.rmdir()
        self.assertFalse(entry_available(entry))
        # an unknown or broken entry is dropped on load, never crashes it
        path.write_text(json.dumps({'version': 1, 'recent': [
            {'kind': 'folder'}, {'kind': 'mystery', 'path': 'x'},
            {'kind': 'folder', 'path': str(folder)}]}), encoding='utf-8')
        self.assertEqual(WindowState(path).recent, [{'kind': 'folder', 'path': str(folder)}])

    def test_a_5_0_0_state_file_loads_unchanged_and_tools_are_dropped_on_save(self):
        path = self.dir / STATE_FILE
        good = folders_entry(self.dir / 'a', self.dir / 'b')
        path.write_text(json.dumps({
            'version': 1, 'geometry': 'AQID', 'recent': [good],
            'tools': {'arxml_handler': 'AA=='}, 'layouts': {'check': 'BAUG'}}), encoding='utf-8')
        state = WindowState(path)
        self.assertEqual((state.error, state.recent, state.geometry), ('', [good], b''))
        self.assertEqual(state.layouts, {'check': b''})
        self.assertTrue(state.save())
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertNotIn('tools', saved)
        self.assertEqual(WindowState(path).layouts, {'check': b''})

    def test_a_revision_against_a_folder_has_a_recent_entry_with_a_working_tree_side(self):
        from compare_tool.qtviewer.shell import entry_to_request, request_to_entry
        from compare_tool.sources import FOLDER, GIT, OpenRequest, SourceSpec
        folder, sha = str(self.dir / 'gen'), 'a' * 40
        swapped = OpenRequest(SourceSpec(GIT, folder, sha), SourceSpec(FOLDER, folder))
        entry = request_to_entry(swapped)
        self.assertEqual(entry, git_entry(folder, None, sha))
        self.assertEqual(entry_to_request(entry), swapped)
        normal = OpenRequest(SourceSpec(FOLDER, folder), SourceSpec(GIT, folder, sha))
        self.assertEqual(entry_to_request(request_to_entry(normal)), normal)
        both_none = {'kind': 'git', 'folder': folder, 'baseline': None, 'current': None}
        path = self.dir / STATE_FILE
        path.write_text(json.dumps({'version': 1, 'recent': [both_none, entry]}), encoding='utf-8')
        self.assertEqual(WindowState(path).recent, [entry])
        with self.assertRaises(ValueError):
            request_to_entry(OpenRequest(SourceSpec(GIT, folder, sha)))

    def test_invalid_entries_are_dropped_valid_ones_kept(self):
        path = self.dir / STATE_FILE
        good = folders_entry(self.dir / 'a', self.dir / 'b')
        path.write_text(json.dumps({'version': 1, 'geometry': '', 'recent': [
            {'kind': 'svn', 'folder': 'x'}, {'kind': 'git', 'folder': 'x'}, 'text', good]}),
            encoding='utf-8')
        self.assertEqual(WindowState(path).recent, [good])

    def test_memory_backend(self):
        memory = WindowState.for_store(Mock(path=None))
        memory.add_recent(folders_entry('a', 'b'))
        self.assertTrue(memory.save())
        self.assertIsNone(memory.path)

    def test_a_failed_save_reports_false_instead_of_raising(self):
        blocker = self.dir / STATE_FILE
        blocker.mkdir()  # a directory where the file should go
        state = WindowState(blocker)
        state.add_recent(folders_entry('a', 'b'))
        self.assertFalse(state.save())

    def test_missing_paths_make_an_entry_unavailable(self):
        (self.dir / 'old').mkdir()
        self.assertFalse(entry_available(folders_entry(self.dir / 'old', self.dir / 'gone')))
        (self.dir / 'gone').mkdir()
        self.assertTrue(entry_available(folders_entry(self.dir / 'old', self.dir / 'gone')))
        self.assertFalse(entry_available(git_entry(self.dir / 'nope', 'a' * 40, None)))


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestShellWindow(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.addCleanup(theme.set_current, theme.DEFAULT)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'settings.yaml'
        app_config.save(self.path, app_config.defaults())

    def window(self, *args, **kwargs):
        kwargs.setdefault('settings', SettingsStore(self.path))
        win = MainWindow(*args, **kwargs)
        win.setAttribute(Qt.WA_DontShowOnScreen, True)
        win.show()
        self.addCleanup(win.close)
        return win

    @staticmethod
    def menus(win):
        return [action.menu() for action in win.menuBar().actions()]

    def test_menu_bar_holds_every_command_in_order(self):
        win = self.window()
        file_, view, settings, help_ = self.menus(win)
        self.assertEqual([m.title() for m in (file_, view, settings, help_)],
                         ['File', 'View', 'Settings', 'Help'])
        self.assertEqual([a for a in file_.actions() if not a.isSeparator() and not a.menu()],
                         [win.act_open, win.act_git, win.act_export, win.act_quit])
        self.assertIs(next(a for a in file_.actions() if a.menu()).menu(), win.recent_menu)
        self.assertEqual([a for a in view.actions() if not a.isSeparator()],
                         [win.act_view_check, win.act_view_compare,
                          *(dock.toggleViewAction() for dock in win.docks),
                          win.act_hide_identical, win.act_reset_layout])
        self.assertEqual([a.menu().title() for a in settings.actions() if a.menu()],
                         ['Language', 'Theme'])
        self.assertEqual([a for a in help_.actions() if not a.isSeparator()],
                         [win.act_guide, win.act_notes, win.act_about])
        # Comment and Unimportant are compare rules: they never sit in a menu
        for menu in self.menus(win):
            self.assertNotIn(win.show_comment, menu.actions())
            self.assertNotIn(win.show_unimportant, menu.actions())
        self.assertEqual({a.shortcut().toString() for a in (win.act_open, win.act_git, win.act_quit)},
                         {'Ctrl+O', 'Ctrl+G', 'Ctrl+Q'})

    def test_view_switches_workspaces_and_keeps_checks_in_sync(self):
        win = self.window()
        self.assertTrue(win.act_view_check.isChecked())   # Code Check is the default view
        win.act_view_compare.trigger()
        self.assertIs(win.views.currentWidget(), win.compare_page)
        self.assertFalse(win.act_view_check.isChecked())
        self.assertEqual(win.views.count(), 2)
        self.assertFalse(hasattr(win, 'arxml_window'))   # no ARXML Handler window any more
        win.views.setCurrentIndex(0)
        self.assertTrue(win.act_view_check.isChecked())

    def test_language_from_menu_retranslates_and_saves_only_that_key(self):
        win = self.window(exclude=['*.launch'])
        language = next(a for a in win.language_group.actions() if a.data() == 'vi')
        language.trigger()
        self.assertEqual([m.title() for m in self.menus(win)],
                         ['File', 'Xem', 'Cài đặt', 'Trợ giúp'])
        self.assertTrue(language.isChecked())
        saved = app_config.load(self.path)
        self.assertEqual(saved['appearance']['language'], 'vi')
        self.assertEqual(saved['compare'], app_config.defaults()['compare'])  # launch override stays in memory
        self.assertEqual(win.exclude, ('*.launch',))

    def test_theme_override_survives_quick_toggles_until_a_theme_is_chosen(self):
        win = self.window(theme_name=theme.DARK)
        win.act_hide_identical.trigger()
        self.assertEqual(win._theme, theme.DARK)
        saved = app_config.load(self.path)
        self.assertEqual(saved['appearance']['theme'], theme.LIGHT)
        self.assertTrue(saved['display']['hide_identical'])
        dark = next(a for a in win.theme_group.actions() if a.data() == theme.DARK)
        self.assertTrue(dark.isChecked())
        dark.trigger()
        self.assertEqual(app_config.load(self.path)['appearance']['theme'], theme.DARK)
        next(a for a in win.theme_group.actions() if a.data() == theme.LIGHT).trigger()
        self.assertEqual(win._theme, theme.LIGHT)
        self.assertEqual(app_config.load(self.path)['appearance']['theme'], theme.LIGHT)

    def test_settings_menu_opens_the_dialog_on_the_matching_page(self):
        win = self.window()
        seen = []

        def record(dialog):
            seen.append(dialog.tabs.tabText(dialog.tabs.currentIndex()))
            return QDialog.Rejected

        with mock.patch.object(SettingsDialog, 'exec', record):
            for action in (win.act_settings, win.act_settings_check, win.act_settings_compare):
                action.trigger()
        self.assertEqual(seen, ['General', 'Code Check', 'Compare'])
        dialog = SettingsDialog(win, win._config, win._text)
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(hasattr(dialog, 'hide_identical'))  # one home: View > Hide identical

    FILTER_RESULTS = {'src/ctrl.c': {'status': 'real-change'},
                      'src/ctrl.h': {'status': 'identical'},
                      'gen/Rte_Swc.h': {'status': 'added'},
                      'old/gone.c': {'status': 'deleted'}}

    def _filtered(self, win, text):
        win.results = dict(self.FILTER_RESULTS)
        win.filter_edit.setText(text)
        win._refresh_tree()
        return sorted(win._tree_rels())

    def test_tree_filter_uses_the_search_syntax(self):
        win = self.window()
        self.assertEqual(self._filtered(win, '*.c'), ['old/gone.c', 'src/ctrl.c'])
        self.assertEqual(self._filtered(win, 'status:modified'), ['src/ctrl.c'])
        self.assertEqual(self._filtered(win, '-status:identical ext:h'), ['gen/Rte_Swc.h'])
        # F8 walks _tree_rels: a filtered-out file is not a stop
        self.assertNotIn('src/ctrl.h', self._filtered(win, '-status:identical'))

    def test_tree_filter_count_and_problems(self):
        win = self.window()
        self._filtered(win, '')
        self.assertTrue(win.filter_count.isHidden())
        self.assertTrue(win.filter_problems.isHidden())
        self._filtered(win, 'status:foo ctrl')
        self.assertFalse(win.filter_problems.isHidden())
        self.assertIn('Unknown status "foo"', win.filter_problems.text())
        self.assertFalse(win.filter_count.isHidden())
        self.assertEqual(win.filter_count.text(), '2 of 4 files')
        self._filtered(win, 'result:FAIL')
        self.assertIn('"result:" is not available here', win.filter_problems.text())
        self.assertTrue(win.filter_count.isHidden())   # nothing usable is left
        self._filtered(win, 'result:FAIL ext:c')
        self.assertEqual(win.filter_count.text(), '2 of 4 files')
        win._apply_preferences(win._prefs._replace(language='vi'))
        self.assertEqual(win.filter_count.text(), '2 / 4 tệp')
        self.assertIn('không dùng được ở đây', win.filter_problems.text())
        self.assertIn('status:', win.filter_edit.toolTip())

    def test_opened_folders_are_remembered_and_open_again_from_recent(self):
        old, new = str(DEMO / 'old'), str(DEMO / 'new')
        first = self.window(old, new)
        _settle(self.app, first)
        # opening a pair checks its CURRENT too; close once that is done
        deadline = time.monotonic() + 30
        while (first.code_check.is_running() or first.code_check.fix_worker is not None)                 and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(first.window_state.recent, [folders_entry(old, new)])
        first.close()
        state = json.loads((self.path.parent / STATE_FILE).read_text(encoding='utf-8'))
        self.assertEqual(state['recent'], [folders_entry(old, new)])
        self.assertTrue(state['geometry'])

        missing = folders_entry(old, str(Path(self.tmp.name) / 'gone'))
        second = self.window()
        second.window_state.add_recent(missing)
        second._fill_recent_menu()
        entries = [a for a in second.recent_menu.actions()
                   if not a.isSeparator() and a is not second.act_clear_recent]
        self.assertEqual([a.text() for a in entries], ['old  →  gone', 'old  →  new'])
        self.assertEqual([a.isEnabled() for a in entries], [False, True])
        self.assertEqual(entries[1].toolTip(), '{}\n{}'.format(old, new))
        second.views.setCurrentIndex(1)
        entries[1].trigger()
        _settle(self.app, second)
        # reopening a pair shows its Findings first, and compares it too
        self.assertIs(second.views.currentWidget(), second.code_check)
        self.assertEqual(second.code_check.source_path, new)
        self.assertEqual((second.old, second.new), (old, new))
        self.assertTrue(second._raw_results)
        second.act_clear_recent.trigger()
        self.assertEqual(second.window_state.recent, [])
        self.assertFalse(second.act_clear_recent.isEnabled())

    def test_zip_sources_are_remembered_by_their_own_paths(self):
        import zipfile
        archives = []
        for side in ('old', 'new'):
            archive = Path(self.tmp.name) / (side + '.zip')
            with zipfile.ZipFile(archive, 'w') as out:
                for file in (DEMO / side).rglob('*'):
                    if file.is_file():
                        out.write(file, file.relative_to(DEMO / side).as_posix())
            archives.append(str(archive))
        win = self.window(*archives)
        _settle(self.app, win)
        # the entry names the ZIP files, never the unpacked copies under the scratch folder
        self.assertEqual(win.window_state.recent, [folders_entry(*archives)])
        self.assertEqual((win._old_label, win._new_label), ('old.zip', 'new.zip'))
        self.assertTrue(win._temporary_source(win.new))

    def test_recent_entries_wait_while_a_task_runs(self):
        win = self.window()
        win.window_state.add_recent(folders_entry(str(DEMO / 'old'), str(DEMO / 'new')))
        win._open_worker = object()
        try:
            win._fill_recent_menu()
            entry = next(a for a in win.recent_menu.actions() if a.toolTip())
            self.assertFalse(entry.isEnabled())
            with mock.patch.object(win, '_start_scan') as scan:
                win._open_recent(win.window_state.recent[0])
            scan.assert_not_called()
        finally:
            win._open_worker = None

    def test_quit_saves_geometry_through_the_normal_close(self):
        win = self.window()
        win.resize(win.width() - 20, win.height() + 40)
        want = bytes(win.saveGeometry())
        win.act_quit.trigger()
        self.assertFalse(win.isVisible())
        self.assertEqual(WindowState(self.path.parent / STATE_FILE).geometry, want)
        # the offscreen screen clamps a restored size, so check the hand-over
        # rather than the pixels
        with mock.patch.object(MainWindow, 'restoreGeometry') as restore:
            self.window()
        self.assertEqual(bytes(restore.call_args.args[0]), want)


if __name__ == '__main__':
    unittest.main()
