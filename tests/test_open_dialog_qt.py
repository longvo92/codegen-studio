"""The Open dialog and the window's single source path (File -> Open...)."""

import json
import os
import subprocess
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from qtsupport import temp_store
from test_gitsource import _git, _git_available

from compare_tool import scanner, theme
from compare_tool.main import main
from compare_tool.sources import FOLDER, GIT, ZIP, OpenRequest, SourceSpec

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    from PySide6.QtWidgets import QApplication, QDialogButtonBox

    from compare_tool.qtviewer.app import MainWindow
    from compare_tool.qtviewer.pickers import OpenDialog, fill_texts, recent_paths
    from compare_tool.qtviewer.shell import folders_entry
    from compare_tool.qtviewer.vi import VI
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

DEMO = Path(__file__).parent / 'fixtures' / 'demo'


def _commit(root, message):
    _git(root, 'add', '-A')
    env = dict(os.environ, GIT_AUTHOR_DATE='2025-01-02T12:00:00+00:00',
               GIT_COMMITTER_DATE='2025-01-02T12:00:00+00:00')
    subprocess.run(['git', '-C', str(root), 'commit', '-qm', message], check=True, env=env)


class _Base(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(theme.set_current, theme.DEFAULT)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def settle(self, done, timeout=30.0):
        end = time.monotonic() + timeout
        while not done() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(done(), 'Qt work did not finish')

    def make_zip(self, name, files):
        archive = self.dir / name
        with zipfile.ZipFile(archive, 'w') as out:
            for arc, text in files.items():
                out.writestr(arc, text)
        return archive

    def make_repo(self):
        repo = self.dir / 'repo'
        gen = repo / 'gen'
        gen.mkdir(parents=True)
        _git(repo, 'init', '-qb', 'main')
        _git(repo, 'config', 'user.name', 'Demo')
        _git(repo, 'config', 'user.email', 'demo@example.com')
        (gen / 'model.c').write_text('int limit = 1;\n', encoding='utf-8')
        _commit(repo, 'first')
        (gen / 'model.c').write_text('int limit = 2;\n', encoding='utf-8')
        _commit(repo, 'second')
        return str(gen)

    def dialog(self, request=None, recent=(), texts=None):
        dlg = OpenDialog(None, request, recent, texts=texts)
        self.addCleanup(dlg.deleteLater)
        self.addCleanup(dlg.done, 0)
        return dlg

    def type_into(self, dlg, current, baseline=''):
        dlg.edits[0].setText(current)
        dlg.edits[1].setText(baseline)
        dlg.refresh_now()   # the lookup the typing pause would start, on this thread

    def ok(self, dlg):
        return dlg.buttons.button(QDialogButtonBox.Ok)


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestOpenDialog(_Base):
    def test_check_only_then_check_and_compare(self):
        old, new = str(DEMO / 'old'), str(DEMO / 'new')
        dlg = self.dialog()
        self.assertFalse(self.ok(dlg).isEnabled())          # nothing chosen yet
        self.type_into(dlg, new)
        self.assertEqual(self.ok(dlg).text(), 'Check')
        self.assertTrue(self.ok(dlg).isEnabled())
        dlg._accept()
        self.assertEqual(dlg.chosen, OpenRequest(SourceSpec(FOLDER, new)))
        both = self.dialog()
        self.type_into(both, new, old)
        self.assertEqual(self.ok(both).text(), 'Check and compare')
        both._accept()
        self.assertEqual(both.chosen, OpenRequest(SourceSpec(FOLDER, new), SourceSpec(FOLDER, old)))

    def test_an_invalid_field_disables_the_button_and_says_why(self):
        dlg = self.dialog()
        self.type_into(dlg, str(DEMO / 'new'), str(self.dir / 'nowhere'))
        self.assertFalse(self.ok(dlg).isEnabled())
        self.assertIn('Not a folder, ZIP or Git revision', dlg.kinds[1].text())
        dlg._accept()
        self.assertIsNone(dlg.chosen)

    def test_a_zip_is_taken_as_a_zip(self):
        archive = self.make_zip('drop.zip', {'gen/a.c': 'int a;\n'})
        dlg = self.dialog()
        self.type_into(dlg, str(archive))
        self.assertEqual(dlg.kinds[0].text(), 'ZIP')
        dlg._accept()
        self.assertEqual(dlg.chosen.current.kind, ZIP)

    def test_a_lookup_that_is_pending_blocks_the_button(self):
        dlg = self.dialog()
        dlg.edits[0].setText(str(DEMO / 'new'))
        dlg.edits[1].setText('HEAD~1')   # not a path: waits for the Git lookup
        self.assertFalse(self.ok(dlg).isEnabled())
        self.assertEqual(dlg.kinds[1].text(), 'Checking…')

    def test_browse_starts_in_the_fields_own_folder_else_the_others_parent(self):
        from compare_tool.sources import browse_start
        old, new = self.dir / 'funcdemo' / 'old', self.dir / 'funcdemo' / 'new'
        old.mkdir(parents=True)
        new.mkdir()
        dlg = self.dialog()
        dlg.edits[1].setText(str(old))
        picked = []
        with mock.patch('compare_tool.qtviewer.pickers.QFileDialog.getExistingDirectory',
                        side_effect=lambda *a: picked.append(a[2]) or '') as getter:
            dlg._browse_folder(0)
            dlg.edits[0].setText(str(new))
            dlg._browse_folder(0)
        self.assertEqual(picked, [str(old.parent), str(new)])
        self.assertEqual(getter.call_count, 2)
        self.assertEqual(browse_start('', ''), '')

    @unittest.skipUnless(_git_available(), 'git not installed')
    def test_swap_exchanges_texts_and_reclassifies(self):
        gen = self.make_repo()
        dlg = self.dialog()
        self.type_into(dlg, gen, 'HEAD~1')
        dlg._accept()
        self.assertEqual(dlg.chosen.baseline.kind, GIT)
        self.assertEqual(dlg.chosen.current.kind, FOLDER)
        dlg._swap()
        dlg.refresh_now()
        self.assertEqual(dlg.texts(), ('HEAD~1', gen))
        dlg._accept()
        self.assertEqual(dlg.chosen.current.kind, GIT)
        self.assertEqual(dlg.chosen.baseline.kind, FOLDER)

    @unittest.skipUnless(_git_available(), 'git not installed')
    def test_a_revision_shows_its_commit_and_the_previous_generation_is_a_suggestion(self):
        gen = self.make_repo()
        dlg = self.dialog()
        self.type_into(dlg, gen)
        self.assertTrue(dlg.previous_link.isVisible() or not dlg.isVisible())
        self.assertFalse(dlg.previous_link.isHidden())
        self.assertIn('HEAD~1', dlg.previous_link.text())
        self.assertIn('first', dlg.previous_link.text())
        self.assertEqual(dlg.edits[1].text(), '')            # never filled on its own
        dlg.previous_link.click()
        self.assertEqual(dlg.edits[1].text(), 'HEAD~1')
        dlg.refresh_now()
        self.assertIn('first', dlg.kinds[1].text())
        self.assertTrue(dlg.previous_link.isHidden())         # Compare with is filled now

    @unittest.skipUnless(_git_available(), 'git not installed')
    def test_use_as_git_revision_keeps_the_button_pending_until_the_lookup(self):
        gen = self.make_repo()
        (self.dir / 'main').mkdir()
        old = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, old)
        dlg = self.dialog()
        self.type_into(dlg, gen, 'main')
        dlg._prefer_kind(1, GIT)
        dlg.edits[1].setText('mai')
        dlg.edits[1].setText('main')    # an edit re-reads the field before the lookup returns
        self.assertFalse(self.ok(dlg).isEnabled())
        dlg.refresh_now()
        self.assertTrue(self.ok(dlg).isEnabled())
        self.assertEqual(dlg.kinds[1].field.chosen.kind, GIT)

    def test_there_is_no_suggestion_outside_a_repository(self):
        plain = self.dir / 'plain'
        plain.mkdir()
        dlg = self.dialog()
        self.type_into(dlg, str(plain))
        self.assertTrue(dlg.previous_link.isHidden())

    @unittest.skipUnless(_git_available(), 'git not installed')
    def test_an_ambiguous_text_offers_the_other_reading(self):
        gen = self.make_repo()
        (self.dir / 'main').mkdir()
        old = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, old)
        dlg = self.dialog()
        self.type_into(dlg, gen, 'main')
        self.assertTrue(dlg.kinds[1].isEnabled())             # a menu button
        self.assertEqual({a.text() for a in dlg.kinds[1].menu().actions()},
                         {'Use as folder', 'Use as Git revision'})
        dlg._accept()
        self.assertEqual(dlg.chosen.baseline.kind, FOLDER)
        dlg._prefer_kind(1, GIT)
        dlg._accept()
        self.assertEqual(dlg.chosen.baseline.kind, GIT)

    def test_fill_texts_for_each_kind_of_open_request(self):
        folder, other = str(self.dir / 'a'), str(self.dir / 'b')
        sha = 'a' * 40
        cases = [
            (None, ('', '')),
            (OpenRequest(SourceSpec(FOLDER, folder)), (folder, '')),
            (OpenRequest(SourceSpec(ZIP, folder), SourceSpec(FOLDER, other)), (folder, other)),
            (OpenRequest(SourceSpec(FOLDER, folder), SourceSpec(GIT, folder, 'HEAD~1')),
             (folder, 'HEAD~1')),
            (OpenRequest(SourceSpec(GIT, folder, 'HEAD'), SourceSpec(FOLDER, folder)),
             ('HEAD', folder)),
            # two revisions cannot be written here: only CURRENT's folder is filled
            (OpenRequest(SourceSpec(GIT, folder, sha), SourceSpec(GIT, folder, 'b' * 40)),
             (folder, '')),
        ]
        for request, expected in cases:
            with self.subTest(request=request):
                self.assertEqual(fill_texts(request), expected)
        dlg = self.dialog(OpenRequest(SourceSpec(FOLDER, str(DEMO / 'new')),
                                      SourceSpec(FOLDER, str(DEMO / 'old'))))
        self.assertEqual(dlg.texts(), (str(DEMO / 'new'), str(DEMO / 'old')))

    def test_recent_paths_are_distinct_newest_first(self):
        entries = [folders_entry('o', 'n'), {'kind': 'folder', 'path': 'n'},
                   {'kind': 'git', 'folder': 'g', 'baseline': 'a' * 40, 'current': None}]
        self.assertEqual(recent_paths(entries), ['n', 'o', 'g'])

    def test_texts_and_labels_are_distinct_in_english_and_vietnamese(self):
        from compare_tool.qtviewer.i18n import Texts
        for language in ('en', 'vi'):
            tr = Texts(language)
            win = MainWindow(settings=temp_store(self))
            self.addCleanup(win.close)
            win._text.retranslate(language)
            file_actions = [win.act_open, win.act_git, win.act_export, win.act_quit]
            labels = [a.text() for a in file_actions]
            self.assertEqual(len(set(labels)), len(labels), (language, labels))
            dialog_labels = [tr(k) for k in ('Open…', 'Compare with', 'Check', 'Check and compare',
                                            'Use as folder', 'Use as Git revision', 'Swap')]
            self.assertEqual(len(set(dialog_labels)), len(dialog_labels), (language, dialog_labels))
        for key in ('Open…', 'Compare with', 'Check', 'Check and compare', 'Use as folder',
                    'Use as Git revision', 'Previous generation: {}', 'Opening sources…',
                    'Source could not be opened'):
            self.assertIn(key, VI)

    def test_grabs_for_inspection(self):
        out = Path(tempfile.gettempdir())
        archive = self.make_zip('drop.zip', {'gen/a.c': 'int a;\n'})
        for language in ('en', 'vi'):
            from compare_tool.qtviewer.i18n import Texts
            texts = Texts(language)
            for name, current, baseline in (
                    ('empty', '', ''), ('check', str(DEMO / 'new'), ''),
                    ('zip', str(archive), str(DEMO / 'old')),
                    ('error', str(DEMO / 'new'), str(self.dir / 'nowhere'))):
                dlg = self.dialog(texts=texts)
                self.type_into(dlg, current, baseline)
                dlg.show()
                self.app.processEvents()
                self.assertTrue(dlg.grab().save(str(out / 'open-{}-{}.png'.format(name, language))))


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestWindowOpensSources(_Base):
    def window(self, *args, **kwargs):
        win = MainWindow(*args, settings=temp_store(self), **kwargs)
        win.setAttribute(Qt.WA_DontShowOnScreen, True)
        win.show()
        self.addCleanup(win.close)
        return win

    def idle(self, win):
        self.settle(lambda: win._open_worker is None and not (win.worker and win.worker.isRunning())
                    and (win.old is None or bool(win._raw_results))
                    and not win.code_check.is_running())

    @staticmethod
    def drop(win, *paths):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
        win.dropEvent(QDropEvent(QPointF(1, 1), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))

    def test_one_dropped_zip_is_checked_and_not_compared(self):
        archive = self.make_zip('drop.zip', {'gen/a.c': 'int a;\n'})
        win = self.window()
        self.drop(win, archive)
        self.idle(win)
        self.assertIsNone(win.worker)                     # no Compare job
        self.assertIsNone(win.new)
        self.assertIs(win.views.currentWidget(), win.code_check)
        self.assertTrue(win._temporary_source(win.code_check.source_path))
        self.assertEqual(win.window_state.recent, [{'kind': 'folder', 'path': str(archive)}])

    def test_two_dropped_folders_are_baseline_then_current(self):
        win = self.window()
        self.drop(win, DEMO / 'old', DEMO / 'new')
        self.idle(win)
        self.assertEqual((win.old, win.new), (str(DEMO / 'old'), str(DEMO / 'new')))
        self.assertTrue(win._raw_results)
        self.assertIs(win.views.currentWidget(), win.code_check)   # findings first

    def test_launch_with_zips_labels_them_and_scans_like_the_cli(self):
        old = self.make_zip('old.zip', {'gen/m.c': 'void f(void)\n{\n  x = 1;\n}\n'})
        new = self.make_zip('new.zip', {'gen/m.c': 'void f(void)\n{\n  x = 2;\n}\n'})
        win = self.window(str(old), str(new))
        self.idle(win)
        self.assertEqual((win._old_label, win._new_label), ('old.zip', 'new.zip'))
        from compare_tool import sources
        scratch = self.dir / 'cli'
        expected = scanner.scan(
            sources.resolve(SourceSpec(ZIP, str(old)), scratch).root,
            sources.resolve(SourceSpec(ZIP, str(new)), scratch).root)
        self.assertEqual({k: v['status'] for k, v in win._raw_results.items()},
                         {k: v['status'] for k, v in expected.items()})

    @unittest.skipUnless(_git_available(), 'git not installed')
    def test_folder_against_a_revision_matches_the_cli(self):
        gen = self.make_repo()
        win = self.window()
        win.open_sources(OpenRequest(SourceSpec(FOLDER, gen), SourceSpec(GIT, gen, 'HEAD~1')))
        self.idle(win)
        report = self.dir / 'cli.json'
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            main([gen, gen, '--baseline-rev', 'HEAD~1', '--json', str(report)])
        cli = json.loads(report.read_text(encoding='utf-8'))
        cli_status = {f['path']: f['status'] for f in cli['files']} if 'files' in cli else None
        if cli_status is not None:
            self.assertEqual({k: v['status'] for k, v in win._raw_results.items()}, cli_status)
        self.assertEqual(win._raw_results['model.c']['status'], 'real-change')
        self.assertEqual(win._new_label, 'Working tree · gen')
        self.assertIn('first', win._old_label)
        entry = win.window_state.recent[0]
        self.assertEqual((entry['kind'], entry['current']), ('git', None))
        self.assertEqual(len(entry['baseline']), 40)                  # pinned, not "HEAD~1"

    @unittest.skipUnless(_git_available(), 'git not installed')
    def test_a_recent_entry_with_a_working_tree_baseline_opens_again(self):
        gen = self.make_repo()
        win = self.window()
        win.open_sources(OpenRequest(SourceSpec(GIT, gen, 'HEAD~1'), SourceSpec(FOLDER, gen)))
        self.idle(win)
        entry = win.window_state.recent[0]
        self.assertIsNone(entry['baseline'])
        win.open_sources(OpenRequest(SourceSpec(FOLDER, str(DEMO / 'new'))))
        self.idle(win)
        win._open_recent(entry)
        self.idle(win)
        self.assertEqual((Path(win.old).name, win._old_label.startswith('Working tree')), ('gen', True))
        self.assertIn('first', win._new_label)

    def test_a_bad_zip_shows_one_error_and_keeps_the_previous_sources(self):
        win = self.window(str(DEMO / 'old'), str(DEMO / 'new'))
        self.idle(win)
        before = (win.old, win.new, dict(win._raw_results))
        broken = self.dir / 'broken.zip'
        broken.write_bytes(b'not a zip')
        with mock.patch('compare_tool.qtviewer.app.QMessageBox.critical') as critical:
            win.open_sources(OpenRequest(SourceSpec(ZIP, str(broken))))
            self.settle(lambda: win._open_worker is None)
        critical.assert_called_once()
        self.assertEqual((win.old, win.new, win._raw_results), before)
        self.assertEqual(win._state[0], 'ready' if before[2] else 'idle')

    def test_a_source_opened_during_a_check_is_queued_not_refused(self):
        win = self.window()
        first, second = self.dir / 'first', self.dir / 'second'
        for folder in (first, second):
            folder.mkdir()
            (folder / 'a.c').write_text('int a;\n', encoding='utf-8')
        self.assertTrue(win.open_sources(OpenRequest(SourceSpec(FOLDER, str(first)))))
        self.assertTrue(win.code_check.is_running() or win.code_check.check is None)
        self.assertTrue(win.open_sources(OpenRequest(SourceSpec(FOLDER, str(second)))))
        self.settle(lambda: not win.code_check.is_running() and win.code_check.check is not None
                    and win.code_check.source_path == str(second))
        self.assertEqual(win._request.current.path, str(second))

    def test_opening_is_refused_while_something_runs(self):
        win = self.window()
        for attribute, value in (('_open_worker', object()),
                                 ('worker', mock.Mock(isRunning=lambda: True))):
            setattr(win, attribute, value)
            try:
                self.assertFalse(win.open_sources(OpenRequest(SourceSpec(FOLDER, str(DEMO / 'new')))))
            finally:
                setattr(win, attribute, None)
        self.assertIsNone(win._request)

    def test_export_starts_beside_current_even_for_a_zip(self):
        archive = self.make_zip('drop.zip', {'gen/a.c': 'int a;\n'})
        other = self.make_zip('base.zip', {'gen/a.c': 'int b;\n'})
        win = self.window(str(other), str(archive))
        self.idle(win)
        with mock.patch('compare_tool.qtviewer.app.QFileDialog.getSaveFileName',
                        return_value=('', '')) as save:
            win._export_report()
        self.assertEqual(Path(save.call_args.args[2]).parent, self.dir)

    def test_the_dialog_result_is_opened(self):
        win = self.window()
        request = OpenRequest(SourceSpec(FOLDER, str(DEMO / 'new')), SourceSpec(FOLDER, str(DEMO / 'old')))
        with mock.patch('compare_tool.qtviewer.app.pick_open', return_value=request):
            win.act_open.trigger()
        self.idle(win)
        self.assertEqual(win._request, request)
        self.assertTrue(win._raw_results)
        with mock.patch('compare_tool.qtviewer.app.pick_open', return_value=None) as pick:
            win.act_open.trigger()
        pick.assert_called_once()
        self.assertEqual(win._request, request)


if __name__ == '__main__':
    unittest.main()
