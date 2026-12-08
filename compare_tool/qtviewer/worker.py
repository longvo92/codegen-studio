"""Background scan thread. The scan walks the disk and diffs every pair, so
it must never run on the GUI thread. Results cross back to the UI through
signals only (Qt queues cross-thread signals), never by touching widgets.
"""

import gc
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QThread, QTimer, Signal

from ..consistency import current_tree_check
from ..scanner import configured_workers, scan

_gc_timer = None


def _collect_on_gui_thread():
    """Run the generations Python would have run, using its own thresholds."""
    threshold = gc.get_threshold()
    for generation in range(3):
        if gc.get_count()[generation] <= threshold[generation]:
            break
        gc.collect(generation)


def gui_thread_gc():
    """Keep the cyclic garbage collector on the GUI thread.

    Automatic collection runs in whichever thread happens to allocate, so a
    worker could free a cycle holding Qt widgets or a QThread wrapper -- and
    destroying those off the GUI thread crashes (seen as a segfault inside a
    git subprocess call on a worker). Once a worker exists, automatic
    collection is switched off and a GUI-thread timer collects instead.
    Idempotent; a no-op without a Qt application.
    """
    global _gc_timer
    app = QCoreApplication.instance()
    if _gc_timer is not None or app is None:
        return
    gc.disable()
    _gc_timer = QTimer(app)
    _gc_timer.setInterval(500)
    _gc_timer.timeout.connect(_collect_on_gui_thread)
    _gc_timer.start()


class _Worker(QThread):
    def __init__(self, parent=None):
        super().__init__(parent)
        gui_thread_gc()


class ScanWorker(_Worker):
    progressed = Signal(int, int, str)   # done, total, current rel path
    done = Signal(dict)                  # results
    pooled = Signal(object)              # scanner.PoolOutcome, just before done
    failed = Signal(str)                 # loud failure -> red banner

    def __init__(self, old, new, exclude=(), include=(), user_rules=()):
        super().__init__()
        self.old = old
        self.new = new
        self.exclude = tuple(exclude)
        self.include = tuple(include)
        self.user_rules = tuple(user_rules)

    def run(self):
        try:
            # scanned rule-free on purpose: the window applies the category
            # rules to these results, so toggling one never rescans the disk.
            # custom rules are NOT a toggle of this scan -- they change the verdict
            # like the built-in rules do, so they are baked into the scan here.
            outcome = []
            results = scan(self.old, self.new, progress=self._progress,
                           exclude=self.exclude, include=self.include,
                           user_rules=self.user_rules, workers=configured_workers(),
                           diagnostics=outcome)
            self.pooled.emit(outcome[0])
            self.done.emit(results)
        except Exception as e:
            # scan is internally fail-safe, but a crash here must still be
            # loud -- never a silent empty tree that reads as "no changes"
            self.failed.emit('{}: {}'.format(type(e).__name__, e))

    def _progress(self, done, total, rel):
        self.progressed.emit(done, total, rel)


class CodeCheckWorker(_Worker):
    """Use the CLI checker off the GUI thread. ``source`` is a folder (a ZIP or a
    Git revision was unpacked before)."""

    done = Signal(object, str)
    failed = Signal(str)

    def __init__(self, source, config, exclude=(), ignore_regex='', parent=None):
        super().__init__(parent)
        self.source = source
        self.config = config   # the checker policy dictionary
        self.exclude = tuple(exclude)
        self.ignore_regex = ignore_regex

    def run(self):
        try:
            root = Path(self.source)
            if not root.is_dir():
                raise ValueError('CURRENT must be an existing folder: {}'.format(root))
            check = current_tree_check(root, self.config, self.exclude,
                                       self.ignore_regex or None)
            self.done.emit(check, str(root))
        except Exception as e:
            self.failed.emit('{}: {}'.format(type(e).__name__, e))

class TaskWorker(_Worker):
    """Return both results and typed exceptions after the thread stops."""

    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task = task
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.task()
        except Exception as exc:
            self.error = exc
        finally:
            self.task = None
