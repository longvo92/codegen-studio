"""The viewer shows a scan whose worker processes failed as a status note, not
as the red banner: the results are complete, the pairs were only compared in
the calling process. A bad COMPARE_TOOL_SCAN_WORKERS stays a red banner."""

import os
import time
import unittest
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from unittest import mock

from qtsupport import temp_store

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except ImportError:                                  # pragma: no cover
    HAVE_QT = False

from compare_tool import scanner
from compare_tool.messages import Message

DEMO = Path(__file__).parent / 'fixtures' / 'demo'
_APP = None


class _DeadPool:
    """Every future fails like a pool whose workers died."""

    def __init__(self, *args, **kwargs):
        pass

    def submit(self, *args, **kwargs):
        future = Future()
        future.set_exception(BrokenProcessPool('worker died'))
        return future

    def shutdown(self, wait=True):
        pass


def _app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class TestPoolNote(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        env = mock.patch.dict(os.environ, {scanner.SCAN_WORKERS_ENV: '2'})
        env.start()
        self.addCleanup(env.stop)
        cpus = mock.patch.object(scanner, '_available_cpus', return_value=8)
        cpus.start()
        self.addCleanup(cpus.stop)

    def window(self, wait_for='results'):
        from compare_tool.qtviewer.app import MainWindow
        win = MainWindow(str(DEMO / 'old'), str(DEMO / 'new'), settings=temp_store(self))
        win.resize(1400, 800)
        win.setAttribute(Qt.WA_DontShowOnScreen, True)
        win.show()
        self.addCleanup(win.close)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            self.app.processEvents()
            worker = getattr(win, 'worker', None)
            finished = worker is not None and not worker.isRunning()
            if finished and (win._raw_results or wait_for == 'failure'):
                for _ in range(5):
                    self.app.processEvents()
                return win
            time.sleep(0.01)
        raise AssertionError('scan did not finish')

    def test_a_failed_pool_is_a_status_note_with_complete_results(self):
        expected = scanner.scan(DEMO / 'old', DEMO / 'new')
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _DeadPool):
            win = self.window()
        self.assertEqual(win._raw_results, expected)
        self.assertFalse(win.pool_label.isHidden())
        text = win.pool_label.text()
        self.assertTrue(text.startswith(
            'Worker processes failed (BrokenProcessPool: worker died); '), text)
        self.assertTrue(text.endswith('pair(s) compared in one process'), text)
        self.assertEqual(win.pool_label.toolTip(), text)
        self.assertTrue(win.banner.isHidden())  # complete results: not the red banner

    def test_a_healthy_scan_shows_no_note(self):
        os.environ[scanner.SCAN_WORKERS_ENV] = '1'
        win = self.window()
        self.assertTrue(win.pool_label.isHidden())

    def test_a_rescan_clears_the_note(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _DeadPool):
            win = self.window()
        self.assertFalse(win.pool_label.isHidden())
        os.environ[scanner.SCAN_WORKERS_ENV] = '1'
        win._start_scan()
        deadline = time.monotonic() + 60
        while win.worker.isRunning() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        for _ in range(5):
            self.app.processEvents()
        self.assertTrue(win.pool_label.isHidden())

    def test_the_note_has_a_vietnamese_label(self):
        from compare_tool.qtviewer.i18n import Texts
        message = Message('Worker processes failed ({}); {} pair(s) compared in one process',
                          'BrokenProcessPool: x', 7)
        self.assertEqual(
            Texts('vi')(message),
            'Các tiến trình worker bị lỗi (BrokenProcessPool: x); '
            '7 cặp file được so sánh trong một tiến trình')
        self.assertIn('Worker processes failed', Texts('en')(message))

    def test_an_invalid_worker_setting_is_the_red_banner(self):
        os.environ[scanner.SCAN_WORKERS_ENV] = 'many'
        win = self.window(wait_for='failure')
        self.assertFalse(win.banner.isHidden())
        self.assertIn(scanner.SCAN_WORKERS_ENV, win.banner.text())
        self.assertTrue(win.pool_label.isHidden())


if __name__ == '__main__':
    unittest.main()
