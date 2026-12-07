"""scan() spreads file pairs over worker processes when there are enough of
them. The contract is that nothing observable changes: same results, same
sorted order, same per-file errors, progress from the calling process, and a
broken pool never turns into a missing or empty answer."""

import contextlib
import io
import os
import signal
import tempfile
import threading
import unittest
from concurrent.futures import Future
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



class _InlinePool:
    """Runs each task at once in this process, so a test can see which pairs
    were submitted and make a task misbehave. Records how it was built."""

    instances = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.submitted = []
        self.shut_down = False
        _InlinePool.instances.append(self)

    def submit(self, fn, *args):
        self.submitted.append(args[2])
        future = Future()
        try:
            future.set_result(fn(*args))
        except BaseException as exc:  # a pool reports a task's failure on the future
            future.set_exception(exc)
        return future

    def shutdown(self, wait=True):
        self.shut_down = True


class _Recorder(scanner._PairCompare):
    instances = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _Recorder.instances.append(self)


class PoolBehaviourTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _tree(self.root)
        for name, value in (('PARALLEL_MIN_PAIRS', 1),):
            patcher = mock.patch.object(scanner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        _InlinePool.instances = []
        _Recorder.instances = []
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(scanner.SCAN_WORKERS_ENV, None)

    def scan(self, **kwargs):
        return scanner.scan(self.root / 'old', self.root / 'new', **kwargs)

    # -- the pool really does the work --------------------------------------

    def test_a_real_spawn_pool_compares_every_pair_outside_this_process(self):
        expected = self.scan(workers=1)
        real = scanner.compare_file
        with mock.patch.object(scanner, 'compare_file', wraps=real) as parent_calls, \
                mock.patch.object(scanner, '_PairCompare', _Recorder):
            results = self.scan(workers=2)
        self.assertEqual(results, expected)
        self.assertEqual(parent_calls.call_count, 0,
                         'a pooled pair was compared in the calling process')
        self.assertEqual([c.fallbacks for c in _Recorder.instances], [0])

    def test_a_pool_that_always_falls_back_is_counted(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool), \
                mock.patch.object(scanner, '_PairCompare', _Recorder):
            self.scan(workers=2)
        self.assertGreaterEqual(_Recorder.instances[0].fallbacks, 1)

    # -- memory --------------------------------------------------------------

    def test_a_worker_out_of_memory_redoes_that_pair_in_process(self):
        expected = self.scan(workers=1)
        real = scanner.compare_file
        failed = set()

        def flaky(old_root, new_root, rel, user_rules=()):
            if rel == 'm0.c' and rel not in failed:
                failed.add(rel)
                raise MemoryError()
            return real(old_root, new_root, rel, user_rules)

        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool), \
                mock.patch.object(scanner, 'compare_file', flaky), \
                mock.patch.object(scanner, '_PairCompare', _Recorder):
            results = self.scan(workers=2)
        self.assertEqual(results, expected)
        self.assertEqual(results['m0.c']['status'], 'real-change')
        self.assertEqual(_Recorder.instances[0].fallbacks, 1)
        # the rest of the pool kept working
        self.assertIn('m1.c', _InlinePool.instances[0].submitted)

    def test_memory_error_in_the_calling_process_is_still_a_loud_entry(self):
        with mock.patch.object(scanner, 'compare_file', side_effect=MemoryError('big')):
            results = self.scan(workers=1)
        self.assertEqual(results['m0.c']['status'], 'error')
        self.assertIn('MemoryError', results['m0.c']['notes'][0])

    def test_a_large_pair_is_never_submitted_to_the_pool(self):
        (self.root / 'new' / 'm3.c').write_text('int big;\n' * 2000)
        expected = self.scan(workers=1)
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool), \
                mock.patch.object(scanner, '_POOL_MAX_PAIR_BYTES', 5000):
            results = self.scan(workers=2)
        self.assertEqual(results, expected)
        submitted = _InlinePool.instances[0].submitted
        self.assertNotIn('m3.c', submitted)
        self.assertEqual(sorted(submitted), ['m{}.c'.format(i) for i in range(8) if i != 3])

    def test_with_every_pair_large_nothing_is_submitted(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool), \
                mock.patch.object(scanner, '_POOL_MAX_PAIR_BYTES', 1):
            self.assertEqual(self.scan(workers=2), self.scan(workers=1))
        self.assertEqual(_InlinePool.instances[0].submitted, [])

    def test_the_size_limit_is_a_documented_constant(self):
        self.assertEqual(scanner._POOL_MAX_PAIR_BYTES, 32 * 1024 * 1024)

    # -- the off switch ------------------------------------------------------

    def workers(self, value=None, cpus=16):
        if value is None:
            os.environ.pop(scanner.SCAN_WORKERS_ENV, None)
        else:
            os.environ[scanner.SCAN_WORKERS_ENV] = value
        with mock.patch.object(scanner.os, 'cpu_count', return_value=cpus):
            return scanner.configured_workers()

    def test_unset_means_min_of_cpus_and_eight(self):
        self.assertEqual(self.workers(None, cpus=16), 8)
        self.assertEqual(self.workers(None, cpus=4), 4)
        self.assertEqual(self.workers('', cpus=16), 8)

    def test_one_means_sequential_and_a_number_caps_the_workers(self):
        self.assertEqual(self.workers('1'), 1)
        self.assertEqual(self.workers('3'), 3)
        self.assertEqual(self.workers(' 3 '), 3)
        self.assertEqual(self.workers('64'), 8)
        self.assertEqual(self.workers('3', cpus=2), 2)

    def test_an_invalid_value_is_an_error_not_ignored(self):
        for value in ('abc', '0', '-2', '1.5', '2x'):
            with self.assertRaises(ValueError, msg=value) as ctx:
                self.workers(value)
            self.assertIn(scanner.SCAN_WORKERS_ENV, str(ctx.exception))

    def test_scan_obeys_the_variable_but_an_explicit_count_wins(self):
        os.environ[scanner.SCAN_WORKERS_ENV] = '1'
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool):
            self.scan()
            self.assertEqual(_InlinePool.instances, [])
            self.scan(workers=2)
            self.assertEqual(len(_InlinePool.instances), 1)

    def test_scan_with_an_invalid_variable_raises(self):
        os.environ[scanner.SCAN_WORKERS_ENV] = 'many'
        with self.assertRaises(ValueError):
            self.scan()

    def test_the_cli_exits_2_for_an_invalid_variable(self):
        from compare_tool.main import main
        os.environ[scanner.SCAN_WORKERS_ENV] = 'many'
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as ctx:
            main([str(DEMO / 'old'), str(DEMO / 'new'), '--no-report'])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn(scanner.SCAN_WORKERS_ENV, err.getvalue())

    # -- Ctrl+C --------------------------------------------------------------

    def test_workers_ignore_ctrl_c(self):
        old = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        scanner._worker_init()
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)

    def test_the_pool_is_built_with_the_worker_initializer(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool):
            self.scan(workers=2)
        self.assertIs(_InlinePool.instances[0].kwargs['initializer'], scanner._worker_init)

    def test_ctrl_c_while_submitting_shuts_the_pool_down(self):
        class Interrupting(_InlinePool):
            def submit(self, fn, *args):
                raise KeyboardInterrupt()

        with mock.patch.object(scanner, 'ProcessPoolExecutor', Interrupting):
            with self.assertRaises(KeyboardInterrupt):
                self.scan(workers=2)
        self.assertTrue(Interrupting.instances[0].shut_down)


if __name__ == '__main__':
    unittest.main()
