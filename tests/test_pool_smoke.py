"""packaging/pool_smoke.py writes the tree the release gate runs with workers;
the gate reads the ``Workers:`` diagnostics line of a real compare."""

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from compare_tool import scanner

ROOT = Path(__file__).resolve().parent.parent

# loaded by path: packaging/ is not an importable package
_SPEC = importlib.util.spec_from_file_location('pool_smoke', ROOT / 'packaging' / 'pool_smoke.py')
pool_smoke = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pool_smoke)


class TestPoolSmokeTrees(unittest.TestCase):
    def test_the_trees_are_large_enough_to_start_workers_and_have_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = pool_smoke.write_trees(tmp)
            names = sorted(p.name for p in old.iterdir())
            self.assertEqual(names, sorted(p.name for p in new.iterdir()))
            self.assertGreaterEqual(len(names), 200)
            self.assertGreater(len(names), scanner.PARALLEL_MIN_PAIRS)
            changed = sum((old / n).read_text() != (new / n).read_text() for n in names)
            self.assertEqual(changed, pool_smoke.PAIRS // pool_smoke.CHANGED_EVERY)

    def test_the_command_line_prints_both_folders_and_refuses_bad_usage(self):
        with tempfile.TemporaryDirectory() as tmp, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pool_smoke.main([tmp]), 0)
            self.assertEqual(out.getvalue().split(),
                             [str(Path(tmp) / 'old'), str(Path(tmp) / 'new')])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pool_smoke.main([]), 2)


@unittest.skipIf(scanner._available_cpus() < 2, 'one CPU: no worker processes start')
class TestPoolSmokeGate(unittest.TestCase):
    """What the release workflow asserts, against ``python -m compare_tool``."""

    def run_compare(self, workers):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = pool_smoke.write_trees(tmp)
            env = dict(os.environ)
            env['PYTHONPATH'] = str(ROOT)
            env[scanner.SCAN_WORKERS_ENV] = workers
            return subprocess.run(
                [sys.executable, '-m', 'compare_tool', str(old), str(new), '--no-report'],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, cwd=tmp, timeout=300)

    def test_two_workers_run_the_whole_tree_without_redoing_anything(self):
        proc = self.run_compare('2')
        self.assertEqual(proc.returncode, 1, proc.stderr)  # the changed quarter
        self.assertIn('Workers: 2, redone in-process: 0', proc.stdout)
        self.assertNotIn('warning', proc.stderr)

    def test_one_worker_is_not_mistaken_for_a_healthy_pool(self):
        proc = self.run_compare('1')
        self.assertIn('Workers: 1, redone in-process: 0', proc.stdout)
        self.assertNotIn('Workers: 2,', proc.stdout)


if __name__ == '__main__':
    unittest.main()
