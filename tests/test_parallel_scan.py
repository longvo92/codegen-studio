"""scan() spreads file pairs over worker processes when there are enough of
them. The contract is that nothing observable changes: same results, same
sorted order, same per-file errors, progress from the calling process, and a
broken pool never turns into a missing or empty answer."""

import tempfile
import threading
import unittest
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from unittest import mock

from compare_tool import scanner

DEMO = Path(__file__).resolve().parent / 'fixtures' / 'demo'


def _tree(root, count=8):
    """A small pair: changed, comment-only, identical, added and deleted files."""
    for side in ('old', 'new'):
        (root / side).mkdir(parents=True, exist_ok=True)
    for i in range(count):
        body = ['int f{}(void)'.format(i), '{', '  return {};'.format(i), '}', '']
        (root / 'old' / 'm{}.c'.format(i)).write_text('\n'.join(body))
        new = list(body)
        if i % 4 == 0:
            new[2] = '  return {};'.format(i + 1)
        elif i % 4 == 1:
            new.insert(0, '/* banner */')
        (root / 'new' / 'm{}.c'.format(i)).write_text('\n'.join(new))
    (root / 'old' / 'gone.c').write_text('void g(void) {}\n')
    (root / 'new' / 'fresh.c').write_text('void h(void) {}\n')


class _FailingPool:
    """A pool whose workers die: every future fails like a broken pool."""

    def __init__(self, *args, **kwargs):
        pass

    def submit(self, *args, **kwargs):
        from concurrent.futures import Future
        future = Future()
        future.set_exception(BrokenProcessPool('worker died'))
        return future

    def shutdown(self, wait=True):
        pass


class ParallelScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _tree(self.root)
        # let the small trees use the pool
        patcher = mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def scan(self, **kwargs):
        return scanner.scan(self.root / 'old', self.root / 'new', **kwargs)

    def test_parallel_results_equal_sequential_in_the_same_order(self):
        sequential = self.scan(workers=1)
        parallel = self.scan(workers=2)
        self.assertEqual(parallel, sequential)
        self.assertEqual(list(parallel), list(sequential))
        self.assertEqual(list(parallel), sorted(parallel))
        statuses = {rel: r['status'] for rel, r in parallel.items()}
        self.assertEqual(statuses['fresh.c'], 'added')
        self.assertEqual(statuses['gone.c'], 'deleted')
        self.assertEqual(statuses['m0.c'], 'real-change')
        self.assertEqual(statuses['m2.c'], 'identical')

    def test_demo_fixtures_scan_the_same_in_parallel(self):
        old, new = DEMO / 'old', DEMO / 'new'
        sequential = scanner.scan(old, new, workers=1)
        parallel = scanner.scan(old, new, workers=3)
        self.assertEqual(parallel, sequential)
        self.assertEqual(list(parallel), list(sequential))

    def test_custom_rules_travel_to_the_workers(self):
        from compare_tool import userrules
        rule = userrules.compile_spec(
            userrules.RuleSpec('banner', 'replace', True, r'return \d+;', 'return N;', '', ''),
            masks=('*.c',))
        sequential = self.scan(workers=1, user_rules=(rule,))
        parallel = self.scan(workers=2, user_rules=(rule,))
        self.assertEqual(parallel, sequential)
        # the rule really changed a verdict, so the workers did apply it
        self.assertNotEqual(sequential, self.scan(workers=1))

    def test_small_scans_never_start_a_pool(self):
        with mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 50), \
                mock.patch.object(scanner, 'ProcessPoolExecutor',
                                  side_effect=AssertionError('no pool for a small scan')):
            self.assertEqual(self.scan(workers=4), self.scan(workers=1))

    def test_one_worker_never_starts_a_pool(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor',
                               side_effect=AssertionError('workers=1 is in-process')):
            self.assertEqual(len(self.scan(workers=1)), 10)

    def test_progress_comes_from_the_calling_thread_in_path_order(self):
        calls = []
        main = threading.get_ident()
        self.scan(workers=2, progress=lambda done, total, rel: calls.append(
            (done, total, rel, threading.get_ident())))
        self.assertEqual([c[0] for c in calls], list(range(1, 11)))
        self.assertEqual({c[1] for c in calls}, {10})
        self.assertEqual([c[2] for c in calls], sorted(c[2] for c in calls))
        self.assertEqual({c[3] for c in calls}, {main})

    def test_a_broken_pool_falls_back_to_the_same_answer(self):
        expected = self.scan(workers=1)
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool):
            self.assertEqual(self.scan(workers=4), expected)

    def test_a_pool_that_cannot_start_falls_back_to_the_same_answer(self):
        expected = self.scan(workers=1)
        with mock.patch.object(scanner, 'ProcessPoolExecutor',
                               side_effect=OSError('no processes')):
            self.assertEqual(self.scan(workers=4), expected)

    def test_a_failing_pair_is_the_same_loud_error_entry(self):
        task = scanner._compare_task(self.root / 'old', self.root / 'new', 'missing.c', ())
        self.assertEqual(task['status'], 'error')
        self.assertTrue(task['notes'][0].startswith('compare failed: '), task)
        # the in-process loop words it the same way
        with mock.patch.object(scanner, 'compare_file', side_effect=RuntimeError('boom')):
            results = self.scan(workers=1)
        self.assertEqual(results['m0.c']['notes'], ['compare failed: RuntimeError: boom'])
        self.assertEqual(results['m0.c']['status'], 'error')

    def test_an_aborting_progress_callback_stops_the_scan_and_the_pool(self):
        class Stop(Exception):
            pass

        def progress(done, total, rel):
            raise Stop()

        with self.assertRaises(Stop):
            self.scan(workers=2, progress=progress)


if __name__ == '__main__':
    unittest.main()
