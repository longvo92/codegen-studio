"""Importable fault injection for subprocess tests.

A test cannot patch a child process from the outside, so the child runs
``python -c "import fault_inject; fault_inject.run_module_with_fault()"`` with
the repository root and this folder on ``PYTHONPATH``. The fault is named by
``COMPARE_TOOL_TEST_FAULT`` and is installed before ``python -m compare_tool``
semantics (``runpy`` with ``run_name='__main__'``) take over, so the child
exercises the real ``__main__.py`` and its exit code.
"""

import os
import runpy

FAULT_ENV = 'COMPARE_TOOL_TEST_FAULT'


def _raise_interrupt(*args, **kwargs):
    raise KeyboardInterrupt


def _raise_crash(*args, **kwargs):
    raise RuntimeError('injected crash')


FAULTS = {
    'interrupt': _raise_interrupt,
    'crash': _raise_crash,
}


def _install_pool_fault():
    """Every worker dies on its first pair, so the pool breaks."""
    import fault_pool
    from compare_tool import scanner
    scanner.PARALLEL_MIN_PAIRS = 1
    scanner._compare_task = fault_pool.exit_task


def install(name):
    """Make the terminal compare fail the named way: its scan raises, or its
    worker processes die (``pool-exit``, which also lets a small tree use the
    pool; give the child COMPARE_TOOL_SCAN_WORKERS=2)."""
    if name == 'pool-exit':
        _install_pool_fault()
        return
    from compare_tool import main
    main.scan = FAULTS[name]


def run_module_with_fault(module='compare_tool'):
    name = os.environ.get(FAULT_ENV)
    if name:
        install(name)
    runpy.run_module(module, run_name='__main__', alter_sys=True)
