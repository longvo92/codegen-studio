"""Importable faults for real spawn-pool tests.

A worker started with the 'spawn' method imports whatever the pool pickled by
reference, so a test that wants a worker to misbehave patches
``scanner._compare_task`` or ``scanner._worker_init`` with one of these
module-level functions. The worker imports this module by name (the tests
folder is on ``sys.path``, which spawn copies to the child) and runs the
fault there, in the child; the parent process is never touched.
"""

import os
import sys

from compare_tool import scanner

# a spawned worker imports this module before anything is patched, so this is
# the real task in the child
_REAL_TASK = scanner._compare_task


def exit_task(old_root, new_root, rel, user_rules):
    """Every pair kills its worker, like a process killed by the OS."""
    os._exit(3)


def exit_on_m4(old_root, new_root, rel, user_rules):
    """One pair kills its worker part-way through the scan."""
    if rel == 'm4.c':
        os._exit(3)
    return _REAL_TASK(old_root, new_root, rel, user_rules)


def raise_on_m3(old_root, new_root, rel, user_rules):
    """One pair fails inside the worker with an exception the task code does
    not catch: that future fails, the worker and the pool stay alive."""
    if rel == 'm3.c':
        raise ValueError('injected per-pair failure')
    return _REAL_TASK(old_root, new_root, rel, user_rules)


def slow_task(old_root, new_root, rel, user_rules):
    """Every pair takes a long time (an abort must not wait for them). It
    leaves a marker file first, so a test knows a worker is really mid-pair."""
    import time
    marks = os.environ.get('COMPARE_TOOL_TEST_MARKS')
    if marks:
        open(os.path.join(marks, rel.replace('/', '_')), 'w').close()
    time.sleep(float(os.environ.get('COMPARE_TOOL_TEST_SLOW', '4')))
    return _REAL_TASK(old_root, new_root, rel, user_rules)


def init_raises():
    """The worker initializer crashes."""
    # the standard library logs the failure to stderr; keep test output clean
    sys.stderr = open(os.devnull, 'w')
    raise RuntimeError('injected initializer failure')
