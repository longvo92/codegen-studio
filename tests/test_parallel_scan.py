"""scan() spreads file pairs over worker processes when there are enough of
them. The contract is that nothing observable changes: same results, same
sorted order, same per-file errors, progress from the calling process, and a
broken pool never turns into a missing or empty answer."""

import contextlib
import io
import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import unittest
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from unittest import mock

import fault_pool
from compare_tool import scanner

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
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
        self.assertEqual([c.outcome() for c in _Recorder.instances],
                         [scanner.PoolOutcome(2, 0, None)])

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
        # a worker out of memory is a retry, not a pool failure
        self.assertEqual(_Recorder.instances[0].outcome(), scanner.PoolOutcome(2, 1, None))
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
        self.assertEqual(scanner._POOL_INFLIGHT_BYTES, 64 * 1024 * 1024)

    # -- the off switch ------------------------------------------------------

    def workers(self, value=None, cpus=16):
        if value is None:
            os.environ.pop(scanner.SCAN_WORKERS_ENV, None)
        else:
            os.environ[scanner.SCAN_WORKERS_ENV] = value
        with mock.patch.object(scanner, '_available_cpus', return_value=cpus):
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

    def test_scan_defaults_to_one_process_whatever_the_variable_says(self):
        # a library caller opts in to workers; the variable only feeds
        # configured_workers(), which the CLI and the viewer pass explicitly
        os.environ[scanner.SCAN_WORKERS_ENV] = '4'
        with mock.patch.object(scanner, 'ProcessPoolExecutor',
                               side_effect=AssertionError('the default is one process')):
            self.assertEqual(len(self.scan()), 10)
        os.environ[scanner.SCAN_WORKERS_ENV] = 'many'
        self.assertEqual(len(self.scan()), 10)  # not even read
        with self.assertRaises(ValueError):
            scanner.configured_workers()

    def test_scan_refuses_a_worker_count_that_is_not_a_positive_whole_number(self):
        # workers=None used to mean "configured"; it is an error now, not a
        # silent one-process run, so a caller that meant to opt in notices
        for value in (None, 0, -1, 2.0, '2', True):
            with self.subTest(value=value), self.assertRaises(ValueError) as ctx:
                self.scan(workers=value)
            self.assertIn('configured_workers()', str(ctx.exception))

    def test_an_explicit_count_starts_the_pool(self):
        os.environ[scanner.SCAN_WORKERS_ENV] = '1'
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool):
            self.scan(workers=scanner.configured_workers())
            self.assertEqual(_InlinePool.instances, [])
            self.scan(workers=2)
            self.assertEqual(len(_InlinePool.instances), 1)

    # -- the CPU count -------------------------------------------------------

    def cpus(self, process=None, affinity=None, count=16):
        """(_available_cpus(), configured_workers()) with a stand-in os: None
        leaves a call out, as an older Python or Windows does."""
        fake = types.SimpleNamespace(cpu_count=lambda: count, environ=os.environ)
        if process is not None:
            fake.process_cpu_count = process if callable(process) else (lambda: process)
        if affinity is not None:
            fake.sched_getaffinity = affinity if callable(affinity) else (lambda pid: affinity)
        with mock.patch.object(scanner, 'os', fake):
            return scanner._available_cpus(), scanner.configured_workers()

    def test_the_cpu_count_prefers_process_cpu_count(self):
        self.assertEqual(self.cpus(process=3, affinity={0, 1, 2, 3, 4}), (3, 3))

    def test_without_process_cpu_count_the_affinity_mask_counts(self):
        self.assertEqual(self.cpus(affinity={0, 1}), (2, 2))

    def test_without_either_the_machine_cpu_count_is_used_and_capped(self):
        self.assertEqual(self.cpus(count=4), (4, 4))
        self.assertEqual(self.cpus(count=64), (64, 8))

    def test_an_unknown_or_unreadable_count_falls_back(self):
        self.assertEqual(self.cpus(process=lambda: None, count=6), (6, 6))

        def unreadable(pid):
            raise OSError('no affinity')

        self.assertEqual(self.cpus(affinity=unreadable, count=5), (5, 5))

    def test_the_real_cpu_count_is_at_least_one(self):
        self.assertGreaterEqual(scanner._available_cpus(), 1)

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

    def test_the_pool_starts_its_workers_with_spawn_on_every_platform(self):
        # not fork: a forked worker of a Qt viewer inherits a multi-threaded
        # process, and Linux then runs a different path than Windows does
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool):
            self.scan(workers=2)
        context = _InlinePool.instances[0].kwargs['mp_context']
        self.assertEqual(context.get_start_method(), 'spawn')

    def test_ctrl_c_while_submitting_shuts_the_pool_down(self):
        class Interrupting(_InlinePool):
            def submit(self, fn, *args):
                raise KeyboardInterrupt()

        with mock.patch.object(scanner, 'ProcessPoolExecutor', Interrupting):
            with self.assertRaises(KeyboardInterrupt):
                self.scan(workers=2)
        self.assertTrue(Interrupting.instances[0].shut_down)


class _PoolFaultPool(_InlinePool):
    """An inline pool whose future for one pair fails with a chosen error."""

    fail = {}

    def submit(self, fn, *args):
        rel = args[2]
        if rel in self.fail:
            self.submitted.append(rel)
            future = Future()
            future.set_exception(self.fail[rel])
            return future
        return super().submit(fn, *args)


class PoolDiagnosticsTests(unittest.TestCase):
    """A pool that breaks never changes a result, and never hides: scan()
    reports the workers it used, the pairs it redid here and the first
    failure."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _tree(self.root)
        patcher = mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        _InlinePool.instances = []
        _PoolFaultPool.fail = {}
        self.expected = self.scan(workers=1)

    def scan(self, **kwargs):
        return scanner.scan(self.root / 'old', self.root / 'new', **kwargs)

    def diagnose(self, **kwargs):
        diagnostics = []
        results = self.scan(diagnostics=diagnostics, **kwargs)
        self.assertEqual(len(diagnostics), 1)
        return results, diagnostics[0]

    def test_a_healthy_pool_reports_its_workers_and_nothing_redone(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool):
            results, outcome = self.diagnose(workers=3)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome, scanner.PoolOutcome(3, 0, None))

    def test_one_process_and_small_scans_report_one_worker(self):
        self.assertEqual(self.diagnose(workers=1)[1], scanner.PoolOutcome(1, 0, None))
        with mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 50):
            self.assertEqual(self.diagnose(workers=4)[1], scanner.PoolOutcome(1, 0, None))

    def test_a_dead_pool_counts_every_pair_it_redoes(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool):
            results, outcome = self.diagnose(workers=2)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome.workers, 2)
        self.assertEqual(outcome.redone, 8)  # all 8 pairs that were meant for a worker
        self.assertEqual(outcome.failure, 'BrokenProcessPool: worker died')

    def test_a_pool_that_cannot_start_counts_every_pair(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor',
                               side_effect=OSError('no processes')):
            results, outcome = self.diagnose(workers=2)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome, scanner.PoolOutcome(2, 8, 'OSError: no processes'))

    def test_a_pool_that_dies_while_submitting_counts_the_unsubmitted_pairs_too(self):
        class DiesOnThird(_InlinePool):
            def submit(self, fn, *args):
                if len(self.submitted) == 2:
                    raise RuntimeError('cannot schedule new futures')
                return super().submit(fn, *args)

        with mock.patch.object(scanner, 'ProcessPoolExecutor', DiesOnThird):
            results, outcome = self.diagnose(workers=2)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome, scanner.PoolOutcome(2, 8, 'RuntimeError: cannot schedule new futures'))

    def test_one_failed_future_redoes_that_pair_and_keeps_the_pool(self):
        _PoolFaultPool.fail = {'m3.c': ValueError('cannot pickle the result')}
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _PoolFaultPool):
            results, outcome = self.diagnose(workers=2)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome, scanner.PoolOutcome(
            2, 1, 'ValueError: cannot pickle the result'))
        pool = _InlinePool.instances[0]
        self.assertEqual(sorted(pool.submitted), ['m{}.c'.format(i) for i in range(8)])

    def test_only_the_first_failure_is_kept_and_it_is_one_line(self):
        _PoolFaultPool.fail = {'m1.c': ValueError('first\nline two'),
                               'm5.c': KeyError('second')}
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _PoolFaultPool):
            _, outcome = self.diagnose(workers=2)
        self.assertEqual(outcome.redone, 2)
        self.assertEqual(outcome.failure, 'ValueError: first line two')

    def test_a_failure_without_a_message_is_just_its_type(self):
        _PoolFaultPool.fail = {'m2.c': OSError()}
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _PoolFaultPool):
            self.assertEqual(self.diagnose(workers=2)[1].failure, 'OSError')

    def test_a_pair_too_large_for_the_pool_is_not_counted_as_redone(self):
        (self.root / 'new' / 'm3.c').write_text('int big;\n' * 2000)
        expected = self.scan(workers=1)
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool), \
                mock.patch.object(scanner, '_POOL_MAX_PAIR_BYTES', 5000):
            results, outcome = self.diagnose(workers=2)
        self.assertEqual(results, expected)
        self.assertEqual(outcome.redone, 7)


def _wait_for_children():
    """multiprocessing.active_children() reaps finished workers; give a slow
    machine a moment to let a terminated one exit."""
    import time
    deadline = time.time() + 10
    while multiprocessing.active_children() and time.time() < deadline:
        time.sleep(0.05)
    return multiprocessing.active_children()


class RealSpawnPoolFaultTests(unittest.TestCase):
    """Real spawn workers that fail in the child. The faults live in
    ``tests/fault_pool.py``, an importable module the child loads by name."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _tree(self.root)
        patcher = mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.expected = self.scan(workers=1)

    def scan(self, **kwargs):
        return scanner.scan(self.root / 'old', self.root / 'new', **kwargs)

    def faulted(self, **patches):
        diagnostics = []
        with mock.patch.dict(scanner.__dict__, patches):
            results = self.scan(workers=2, diagnostics=diagnostics)
        self.assertEqual(_wait_for_children(), [], 'a worker process was left running')
        return results, diagnostics[0]

    def test_a_pool_whose_workers_all_die_redoes_every_pair(self):
        results, outcome = self.faulted(_compare_task=fault_pool.exit_task)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome.workers, 2)
        self.assertEqual(outcome.redone, 8)  # the pooled pairs: all 8 common ones
        self.assertTrue(outcome.failure.startswith('BrokenProcessPool'), outcome.failure)

    def test_a_worker_that_dies_part_way_redoes_what_it_had_not_returned(self):
        results, outcome = self.faulted(_compare_task=fault_pool.exit_on_m4)
        self.assertEqual(results, self.expected)
        self.assertTrue(1 <= outcome.redone <= 8, outcome)
        self.assertTrue(outcome.failure.startswith('BrokenProcessPool'), outcome.failure)

    def test_an_initializer_that_crashes_redoes_every_pair(self):
        results, outcome = self.faulted(_worker_init=fault_pool.init_raises)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome.redone, 8)
        self.assertTrue(outcome.failure.startswith('BrokenProcessPool'), outcome.failure)

    def test_a_pair_that_fails_in_its_worker_redoes_that_pair_only(self):
        results, outcome = self.faulted(_compare_task=fault_pool.raise_on_m3)
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome.redone, 1)
        self.assertEqual(outcome.failure, 'ValueError: injected per-pair failure')

    def test_a_healthy_real_pool_redoes_nothing(self):
        results, outcome = self.faulted()
        self.assertEqual(results, self.expected)
        self.assertEqual(outcome, scanner.PoolOutcome(2, 0, None))


class CliPoolReportTests(unittest.TestCase):
    """The terminal run says so when its worker processes failed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _tree(self.root)
        for name, value in (('PARALLEL_MIN_PAIRS', 1),):
            patcher = mock.patch.object(scanner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {scanner.SCAN_WORKERS_ENV: '2'})
        env.start()
        self.addCleanup(env.stop)
        cpus = mock.patch.object(scanner, '_available_cpus', return_value=8)
        cpus.start()
        self.addCleanup(cpus.stop)
        _InlinePool.instances = []

    def run_cli(self, *flags):
        from compare_tool.main import main
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.root / 'old'), str(self.root / 'new'), '--no-report', *flags])
        return code, out.getvalue(), err.getvalue()

    def test_a_dead_pool_prints_a_warning_and_keeps_the_exit_code(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool):
            code, out, err = self.run_cli()
        self.assertEqual(code, 1)  # the changes are found; the pool is only slower
        self.assertIn('warning: worker processes failed (BrokenProcessPool: worker died); '
                      '8 pairs compared in one process', err)
        self.assertIn('  Workers: 2, redone in-process: 8', out)

    def test_the_warning_also_appears_in_report_mode(self):
        report = self.root / 'r.html'
        from compare_tool.main import main
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.root / 'old'), str(self.root / 'new'), '--report', str(report)])
        self.assertEqual(code, 1)
        self.assertTrue(report.stat().st_size > 0)
        self.assertIn('warning: worker processes failed (BrokenProcessPool: worker died); '
                      '8 pairs compared in one process', err.getvalue())
        self.assertNotIn('Workers:', out.getvalue())  # only --no-report prints diagnostics

    def test_the_warning_survives_a_report_that_cannot_be_written(self):
        from compare_tool.main import main
        out, err = io.StringIO(), io.StringIO()
        missing = self.root / 'no-such-folder' / 'r.html'
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.root / 'old'), str(self.root / 'new'), '--report', str(missing)])
        self.assertEqual(code, 2)  # no record was left: incomplete, as before the pool existed
        self.assertIn('REPORT NOT WRITTEN', err.getvalue())
        self.assertIn('warning: worker processes failed (BrokenProcessPool', err.getvalue())

    def test_one_redone_pair_reads_in_the_singular(self):
        _PoolFaultPool.fail = {'m3.c': ValueError('bad')}
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _PoolFaultPool):
            _, _, err = self.run_cli()
        self.assertIn('warning: worker processes failed (ValueError: bad); '
                      '1 pair compared in one process', err)

    def test_a_healthy_pool_prints_no_warning_but_the_diagnostics_line(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _InlinePool):
            code, out, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertNotIn('warning', err)
        self.assertIn('  Workers: 2, redone in-process: 0', out)

    def test_one_worker_says_so(self):
        os.environ[scanner.SCAN_WORKERS_ENV] = '1'
        _, out, err = self.run_cli()
        self.assertIn('  Workers: 1, redone in-process: 0', out)
        self.assertNotIn('warning', err)

    def test_the_results_and_exit_code_do_not_depend_on_the_pool(self):
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool):
            broken = self.run_cli()
        os.environ[scanner.SCAN_WORKERS_ENV] = '1'
        single = self.run_cli()

        def summary(text):
            return [line for line in text.splitlines()
                    if not line.startswith('  Workers:') and not line.startswith('Runtime')]

        self.assertEqual(broken[0], single[0])
        self.assertEqual(summary(broken[1]), summary(single[1]))


class CliPoolProcessTests(unittest.TestCase):
    """The real ``python -m compare_tool`` process with real workers that die."""

    def test_the_stderr_warning_under_an_injected_pool_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            env = dict(os.environ)
            env['PYTHONPATH'] = os.pathsep.join([str(ROOT), str(TESTS)])
            env['COMPARE_TOOL_TEST_FAULT'] = 'pool-exit'
            env[scanner.SCAN_WORKERS_ENV] = '2'
            proc = subprocess.run(
                [sys.executable, '-c', 'import fault_inject; fault_inject.run_module_with_fault()',
                 str(root / 'old'), str(root / 'new'), '--no-report'],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, cwd=tmp, timeout=300)
        if 'Workers: 1,' in proc.stdout:
            self.skipTest('this machine allows one worker, so no pool starts')
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('warning: worker processes failed (BrokenProcessPool', proc.stderr)
        self.assertIn('8 pairs compared in one process', proc.stderr)
        self.assertIn('  Workers: 2, redone in-process: 8', proc.stdout)


class LibraryDefaultTests(unittest.TestCase):
    """A script that calls scan() with default arguments must not be re-run
    by worker processes (a spawned worker imports the script again)."""

    def test_a_script_without_a_main_guard_runs_once(self):
        body = textwrap.dedent("""
            import sys
            from pathlib import Path
            from compare_tool import scanner

            root = Path(sys.argv[1])
            Path(sys.argv[2]).open('a').write('x')   # one mark per run of this script
            for side in ('old', 'new'):
                (root / side).mkdir(parents=True, exist_ok=True)
                for i in range(scanner.PARALLEL_MIN_PAIRS + 10):
                    (root / side / 'm{}.c'.format(i)).write_text('int a{} = {};\\n'.format(
                        i, 1 if side == 'old' else 2))
            results = scanner.scan(root / 'old', root / 'new')
            print(len(results), sorted({r['status'] for r in results.values()}))
        """)
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'no_guard.py'
            script.write_text(body, encoding='utf-8')
            marks = Path(tmp) / 'marks.txt'
            env = dict(os.environ)
            env['PYTHONPATH'] = str(ROOT)
            env.pop(scanner.SCAN_WORKERS_ENV, None)
            proc = subprocess.run(
                [sys.executable, str(script), str(Path(tmp) / 'tree'), str(marks)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, cwd=tmp, timeout=300)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(marks.read_text(), 'x', 'the script body ran more than once')
            self.assertEqual(proc.stdout.strip(), "60 ['real-change']")


def _sized_tree(root, kib):
    """One pair per entry of ``kib``: that many KiB a side, a changed first
    line in the new file, files m00.c, m01.c, ... so the sorted order is the
    list order."""
    for side in ('old', 'new'):
        (root / side).mkdir(parents=True, exist_ok=True)
    for i, size in enumerate(kib):
        lines = [('int v{:03d}_{:06d};'.format(i, n)).ljust(63) + '\n' for n in range(size * 16)]
        # bytes, so a pair is the same size on Windows (no CRLF) and elsewhere
        (root / 'old' / 'm{:02d}.c'.format(i)).write_bytes(''.join(lines).encode('ascii'))
        lines[0] = ('int changed{:03d};'.format(i)).ljust(63) + '\n'
        (root / 'new' / 'm{:02d}.c'.format(i)).write_bytes(''.join(lines).encode('ascii'))


class _MeteredFuture(Future):
    """A finished future that counts as in flight until the caller asks for
    its result, which is when the scan has consumed the pair."""

    def __init__(self, pool, rel):
        super().__init__()
        self._pool = pool
        self._rel = rel

    def result(self, timeout=None):
        self._pool.inflight.pop(self._rel, None)
        self._pool.events.append(('consume', self._rel))
        return super().result(timeout)


class _MeteredPool(_InlinePool):
    """Records the raw bytes of the pairs handed to it and not yet consumed."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inflight = {}
        self.events = []   # ('submit', rel, bytes, bytes in flight, pairs in flight) / ('consume', rel)

    def submit(self, fn, *args):
        old_root, new_root, rel = args[0], args[1], args[2]
        size = (os.path.getsize(os.path.join(old_root, rel)) +
                os.path.getsize(os.path.join(new_root, rel)))
        self.inflight[rel] = size
        self.events.append(('submit', rel, size, sum(self.inflight.values()), len(self.inflight)))
        self.submitted.append(rel)
        future = _MeteredFuture(self, rel)
        try:
            future.set_result(fn(*args))
        except BaseException as exc:
            future.set_exception(exc)
        return future


class MemoryBudgetTests(unittest.TestCase):
    """Pairs are handed to the pool lazily, so the raw bytes in flight stay
    under _POOL_INFLIGHT_BYTES; the results are still those of one process."""

    KIB = 1024

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for name, value in (('PARALLEL_MIN_PAIRS', 1),
                            ('_POOL_INFLIGHT_BYTES', 100 * self.KIB),
                            ('_POOL_MAX_PAIR_BYTES', 10 * 1024 * self.KIB)):
            patcher = mock.patch.object(scanner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        _InlinePool.instances = []

    def scan(self, **kwargs):
        return scanner.scan(self.root / 'old', self.root / 'new', **kwargs)

    def metered(self, kib, workers=4):
        _sized_tree(self.root, kib)
        expected = self.scan(workers=1)
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _MeteredPool):
            results = self.scan(workers=workers)
        self.assertEqual(results, expected)
        self.assertEqual(list(results), list(expected))
        return _InlinePool.instances[0]

    def submits(self, pool):
        return [e for e in pool.events if e[0] == 'submit']

    def test_bytes_in_flight_stay_within_the_budget_but_pairs_overlap(self):
        pool = self.metered([10, 10, 20, 10, 10, 10, 15, 10, 10, 10, 10, 10])
        submits = self.submits(pool)
        self.assertEqual(len(submits), 12)
        self.assertLessEqual(max(e[3] for e in submits), 100 * self.KIB)
        self.assertGreaterEqual(max(e[4] for e in submits), 3, 'nothing ran side by side')

    def test_the_next_pair_goes_out_as_results_are_consumed(self):
        pool = self.metered([10, 10, 20, 10, 10, 10, 15, 10, 10, 10, 10, 10])
        submits = [e[1] for e in pool.events if e[0] == 'submit']
        self.assertEqual(submits, ['m{:02d}.c'.format(i) for i in range(12)])
        # m05 did not fit beside m00..m03 (100 KiB): it waited for m00's result
        first_consume = pool.events.index(('consume', 'm00.c'))
        self.assertGreater(pool.events.index(
            [e for e in pool.events if e[:2] == ('submit', 'm05.c')][0]), first_consume)

    def test_a_pair_larger_than_the_budget_runs_alone(self):
        # 120 KiB pair against a 100 KiB budget
        pool = self.metered([10, 10, 60, 10, 10])
        by_rel = {e[1]: e for e in self.submits(pool)}
        self.assertEqual(by_rel['m02.c'][3], by_rel['m02.c'][2], 'it started beside another pair')
        self.assertEqual(by_rel['m03.c'][3], by_rel['m03.c'][2], 'a pair started beside the big one')
        self.assertEqual(by_rel['m04.c'][4], 2)  # it did run beside m03

    def test_nothing_is_submitted_up_front_beyond_the_budget(self):
        _sized_tree(self.root, [10] * 12)
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _MeteredPool):
            compare = scanner._PairCompare(
                self.root / 'old', self.root / 'new',
                ['m{:02d}.c'.format(i) for i in range(12)], (), 4)
            try:
                pool = _InlinePool.instances[0]
                self.assertEqual(len(pool.submitted), 5)  # 5 x 20 KiB fills 100 KiB
            finally:
                compare.close()

    def test_a_pair_too_large_for_a_worker_is_compared_alone_in_this_process(self):
        _sized_tree(self.root, [10, 10, 10, 30, 10, 10, 10])
        expected = self.scan(workers=1)
        real = scanner.compare_file
        events = []

        def recording(old_root, new_root, rel, *args, **kwargs):
            pool = _InlinePool.instances[0]
            # the inline pool runs its tasks through this function too; only a
            # pair that was never submitted is compared by the calling process
            if rel not in pool.submitted:
                pool.events.append(('parent', rel))
                events.append(('parent', rel, dict(pool.inflight)))
            return real(old_root, new_root, rel, *args, **kwargs)

        # 60 KiB for m03 against a 50 KiB worker limit: parent only
        with mock.patch.object(scanner, '_POOL_MAX_PAIR_BYTES', 50 * self.KIB), \
                mock.patch.object(scanner, 'ProcessPoolExecutor', _MeteredPool), \
                mock.patch.object(scanner, 'compare_file', recording):
            results = self.scan(workers=4)
        self.assertEqual(results, expected)
        pool = _InlinePool.instances[0]
        self.assertNotIn('m03.c', pool.submitted)
        parent = [e for e in events if e[1] == 'm03.c']
        self.assertEqual(len(parent), 1)
        self.assertEqual(parent[0][2], {}, 'the big pair overlapped pairs held by workers')
        # and nothing after it was handed out before it was done
        compared_at = pool.events.index(('parent', 'm03.c'))
        later = [i for i, e in enumerate(pool.events) if e[0] == 'submit' and e[1] > 'm03.c']
        self.assertTrue(later)
        self.assertTrue(all(i > compared_at for i in later),
                        'a pair was handed to a worker before the big one was done')
        self.assertEqual(sorted(pool.submitted), ['m{:02d}.c'.format(i) for i in (0, 1, 2, 4, 5, 6)])

    def test_a_pair_a_worker_could_not_finish_for_lack_of_memory_is_redone_alone(self):
        _sized_tree(self.root, [10] * 8)
        expected = self.scan(workers=1)
        real = scanner.compare_file
        real_wait = scanner.wait_for_futures
        attempts = []
        waits = []

        def flaky(old_root, new_root, rel, user_rules=()):
            if rel == 'm01.c':
                attempts.append(len(waits))   # how many waits came before this attempt
                if len(attempts) == 1:
                    raise MemoryError()       # the worker's attempt
            return real(old_root, new_root, rel, user_rules)

        def recording_wait(futures, *args, **kwargs):
            futures = list(futures)
            waits.append(len(futures))
            return real_wait(futures, *args, **kwargs)

        diagnostics = []
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _MeteredPool), \
                mock.patch.object(scanner, 'compare_file', flaky), \
                mock.patch.object(scanner, 'wait_for_futures', recording_wait):
            results = self.scan(workers=4, diagnostics=diagnostics)
        self.assertEqual(results, expected)
        self.assertEqual(attempts, [0, 1], 'the parent redid the pair before the others finished')
        self.assertEqual(len(waits), 1)
        self.assertGreaterEqual(waits[0], 1, 'no other pair was in flight to wait for')
        self.assertEqual(diagnostics[0], scanner.PoolOutcome(4, 1, None))

    def test_a_pair_whose_size_cannot_be_read_is_left_to_this_process(self):
        _sized_tree(self.root, [10] * 4)
        expected = self.scan(workers=1)
        real = scanner._pair_bytes

        def unreadable(old_root, new_root, rel):
            return None if rel == 'm01.c' else real(old_root, new_root, rel)

        with mock.patch.object(scanner, '_pair_bytes', unreadable), \
                mock.patch.object(scanner, 'ProcessPoolExecutor', _MeteredPool):
            results = self.scan(workers=2)
        self.assertEqual(results, expected)
        self.assertNotIn('m01.c', _InlinePool.instances[0].submitted)

    def test_a_real_pool_with_a_tiny_budget_gives_the_one_process_answer_in_order(self):
        _sized_tree(self.root, [4] * 10)
        expected = self.scan(workers=1)
        for budget in (1, 20 * self.KIB):
            with self.subTest(budget=budget), \
                    mock.patch.object(scanner, '_POOL_INFLIGHT_BYTES', budget):
                diagnostics = []
                results = self.scan(workers=2, diagnostics=diagnostics)
                self.assertEqual(results, expected)
                self.assertEqual(list(results), list(expected))
                self.assertEqual(diagnostics[0], scanner.PoolOutcome(2, 0, None))
        self.assertEqual(_wait_for_children(), [])

    def test_a_dead_pool_still_redoes_the_pairs_it_never_received(self):
        _sized_tree(self.root, [10] * 12)
        expected = self.scan(workers=1)
        diagnostics = []
        with mock.patch.object(scanner, 'ProcessPoolExecutor', _FailingPool):
            results = self.scan(workers=4, diagnostics=diagnostics)
        self.assertEqual(results, expected)
        self.assertEqual(diagnostics[0].redone, 12)  # sent ones and the ones still waiting


class _FakeProcess:
    def __init__(self, fail=None):
        self.terminated = False
        self._fail = fail

    def terminate(self):
        if self._fail:
            raise self._fail
        self.terminated = True


class AbortTests(unittest.TestCase):
    def test_terminate_workers_prefers_the_python_314_call(self):
        calls = []

        class Pool:
            _processes = {1: _FakeProcess()}

            def terminate_workers(self):
                calls.append('terminate_workers')

        pool = Pool()
        scanner._terminate_workers(pool)
        self.assertEqual(calls, ['terminate_workers'])
        self.assertFalse(pool._processes[1].terminated)

    def test_terminate_workers_falls_back_to_the_process_table(self):
        class Pool:
            def __init__(self):
                self._processes = {1: _FakeProcess(), 2: _FakeProcess(OSError('gone')),
                                   3: _FakeProcess(ValueError('closed')), 4: _FakeProcess()}

        pool = Pool()
        scanner._terminate_workers(pool)
        self.assertTrue(pool._processes[1].terminated and pool._processes[4].terminated)

    def test_terminate_workers_tolerates_a_pool_without_either(self):
        scanner._terminate_workers(object())
        scanner._terminate_workers(types.SimpleNamespace(_processes=None))

    def test_an_abort_cancels_pending_pairs_and_stops_the_workers(self):
        class Pool(_InlinePool):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.stopped = False
                self.futures = []

            def submit(self, fn, *args):
                self.submitted.append(args[2])
                future = Future()   # never finishes: a pair a worker is still on
                self.futures.append(future)
                return future

            def terminate_workers(self):
                self.stopped = True

        _InlinePool.instances = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            pairs = ['m{}.c'.format(i) for i in range(8)]
            with mock.patch.object(scanner, 'ProcessPoolExecutor', Pool), \
                    mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 1):
                compare = scanner._PairCompare(root / 'old', root / 'new', pairs, (), 2)
                pool = _InlinePool.instances[0]
                self.assertTrue(pool.futures)
                compare.close(abort=True)
                self.assertTrue(pool.stopped)
                self.assertTrue(pool.shut_down)
                self.assertTrue(all(f.cancelled() for f in pool.futures))

    def test_a_finished_scan_waits_for_its_pool_instead_of_terminating_it(self):
        class Pool(_InlinePool):
            stopped = False

            def terminate_workers(self):
                Pool.stopped = True

        _InlinePool.instances = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            with mock.patch.object(scanner, 'ProcessPoolExecutor', Pool), \
                    mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 1):
                scanner.scan(root / 'old', root / 'new', workers=2)
        self.assertFalse(Pool.stopped)
        self.assertTrue(_InlinePool.instances[0].shut_down)


class RealAbortTests(unittest.TestCase):
    """An abort returns long before the pairs the workers are busy with would."""

    SLOW = 25   # seconds one pair takes: far longer than the abort may

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _tree(self.root)
        self.marks = self.root / 'marks'
        self.marks.mkdir()
        patcher = mock.patch.object(scanner, 'PARALLEL_MIN_PAIRS', 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {'COMPARE_TOOL_TEST_SLOW': str(self.SLOW),
                                           'COMPARE_TOOL_TEST_MARKS': str(self.marks)})
        env.start()
        self.addCleanup(env.stop)

    def abort_with(self, exc_type):
        import time
        started = []

        def progress(done, total, rel):
            # the first path is a one-sided file: wait until a worker is
            # really inside a slow pair, then stop the scan
            deadline = time.time() + 60
            while not list(self.marks.iterdir()) and time.time() < deadline:
                time.sleep(0.02)
            started.append(time.time())
            raise exc_type()

        with mock.patch.object(scanner, '_compare_task', fault_pool.slow_task):
            with self.assertRaises(exc_type):
                scanner.scan(self.root / 'old', self.root / 'new', workers=2, progress=progress)
        elapsed = time.time() - started[0]
        self.assertTrue(list(self.marks.iterdir()), 'no worker ever started a pair')
        self.assertLess(elapsed, self.SLOW / 3, 'the abort waited for the pairs in flight')
        self.assertEqual(_wait_for_children(), [], 'a worker process was left running')

    def test_a_progress_callback_that_stops_the_scan_does_not_wait_for_the_workers(self):
        class Stop(Exception):
            pass

        self.abort_with(Stop)

    def test_ctrl_c_does_not_wait_for_the_workers(self):
        self.abort_with(KeyboardInterrupt)


if __name__ == '__main__':
    unittest.main()
