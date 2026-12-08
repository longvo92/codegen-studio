"""An interrupted or crashed terminal run exits 2 ("incomplete"), never 1.

Exit 1 means "real changes found", so a CI gate that sees 1 from a Ctrl+C or an
unhandled exception would read a broken compare as a finished one. SystemExit
(usage errors, --help) keeps its own code, and the viewer is not wrapped.
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from compare_tool import main as main_module
from compare_tool.main import main

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent


class _TreeCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = self.root / 'old'
        self.new = self.root / 'new'
        for side, value in ((self.old, 1), (self.new, 2)):
            side.mkdir()
            (side / 'a.c').write_text('int a = {};\n'.format(value), encoding='utf-8')

    def run_main(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(self.old), str(self.new), '--no-report', *flags])
        return code, out.getvalue(), err.getvalue()


class TestInterruptedAndCrashedRuns(_TreeCase):
    def test_control_c_during_the_scan_exits_two(self):
        with mock.patch.object(main_module, 'scan', side_effect=KeyboardInterrupt):
            code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('!! interrupted: compare incomplete', err)
        self.assertNotIn('Traceback', err)

    def test_an_unexpected_exception_prints_the_traceback_and_exits_two(self):
        with mock.patch.object(main_module, 'scan', side_effect=RuntimeError('boom')):
            code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('Traceback (most recent call last)', err)
        self.assertIn('RuntimeError: boom', err)
        self.assertIn('!! crashed: compare incomplete', err)

    def test_an_interrupted_zip_compare_removes_its_scratch_folder(self):
        import zipfile
        zips = []
        for name, value in (('old.zip', 1), ('new.zip', 2)):
            path = self.root / name
            with zipfile.ZipFile(str(path), 'w') as zf:
                zf.writestr('gen/a.c', 'int a = {};\n'.format(value))
            zips.append(str(path))
        made = self.root / 'extract_here'
        made.mkdir()
        with mock.patch.object(main_module.tempfile, 'mkdtemp', return_value=str(made)):
            with mock.patch.object(main_module, 'scan', side_effect=KeyboardInterrupt):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = main(zips + ['--no-report'])
        self.assertEqual(code, 2)
        self.assertFalse(made.exists(), 'zip extraction temp dir was left behind')

    def test_the_same_holds_for_the_current_tree_check(self):
        with mock.patch.object(main_module.consistency, 'current_tree_check',
                               side_effect=KeyboardInterrupt):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(['--check-current', str(self.new)])
        self.assertEqual(code, 2)
        self.assertIn('!! interrupted: compare incomplete', err.getvalue())

    def test_a_finished_compare_keeps_its_own_code(self):
        code, _, _ = self.run_main()
        self.assertEqual(code, 1)

    def test_usage_errors_and_help_keep_their_systemexit(self):
        for argv, expected in ((['--no-report'], 2), (['--help'], 0)):
            with self.subTest(argv=argv):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        main(argv)
                self.assertEqual(ctx.exception.code, expected)

    def test_the_viewer_is_not_wrapped(self):
        # the viewer keeps its crash visible; a failure there must propagate
        with mock.patch.object(main_module, '_run_viewer', side_effect=RuntimeError('gui')):
            with self.assertRaises(RuntimeError):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    main([])
        with mock.patch.object(main_module, '_run_viewer', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    main([])


class TestProcessExitCode(_TreeCase):
    """The real ``python -m compare_tool`` process, with a fault injected by
    ``tests/fault_inject.py`` before the module runs."""

    def run_cli(self, fault):
        env = dict(os.environ)
        env['PYTHONPATH'] = os.pathsep.join([str(ROOT), str(TESTS)])
        env['COMPARE_TOOL_TEST_FAULT'] = fault
        return subprocess.run(
            [sys.executable, '-c', 'import fault_inject; fault_inject.run_module_with_fault()',
             str(self.old), str(self.new), '--no-report'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, cwd=str(self.root), timeout=120)

    def test_an_interrupted_process_exits_two(self):
        proc = self.run_cli('interrupt')
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn('!! interrupted: compare incomplete', proc.stderr)

    def test_a_crashed_process_exits_two(self):
        proc = self.run_cli('crash')
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn('RuntimeError: injected crash', proc.stderr)


if __name__ == '__main__':
    unittest.main()
