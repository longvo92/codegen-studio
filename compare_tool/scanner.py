"""Walk two folder trees, pair files by relative path, compare each pair."""

import fnmatch
import hashlib
import multiprocessing
import os
import signal
import xml.etree.ElementTree as ET
from collections import namedtuple
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import wait as wait_for_futures
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from . import a2l_rules, arxml_rules, c_rules, filepair
from .diff_engine import compare_pair, ruleset_for

SKIP_DIRS = {'.git', '__pycache__', '.svn'}

# statuses a caller may fold away (noise-only verdicts). Real changes, added,
# deleted and error can NEVER be folded -- hiding one would be exactly the
# silent-miss this tool exists to prevent.
FOLDABLE = ('comment-only', 'ignorable-only')


# byte-order marks, longest first so UTF-32 LE is not mis-read as UTF-16 LE
# (its BOM ff fe is the two-byte UTF-16 LE mark followed by 00 00). A file that
# opens with one of these is text in that encoding even though its bytes carry
# the NULs that would otherwise read as binary.
_BOMS = (
    (b'\x00\x00\xfe\xff', 'utf-32'),
    (b'\xff\xfe\x00\x00', 'utf-32'),
    (b'\xef\xbb\xbf', 'utf-8-sig'),
    (b'\xff\xfe', 'utf-16'),
    (b'\xfe\xff', 'utf-16'),
)


def _bom_encoding(data):
    """The encoding a leading BOM promises, or None. The BOM-aware codecs
    (`utf-16`, `utf-32`, `utf-8-sig`) strip the mark themselves."""
    for bom, enc in _BOMS:
        if data.startswith(bom):
            return enc
    return None


def read_text(path):
    """Decode a file to text, line endings normalized to ``\\n``.

    AUTOSAR and A2L exporters are not all UTF-8: legacy tools still emit
    UTF-16 (with a BOM) and single-byte code pages, and a ``<DESC>`` written by
    a German tool carries ``ä ö ü ß`` as ISO-8859-1 or Windows-1252 bytes.
    A BOM is honoured first; without one the bytes are tried as UTF-8, then
    cp1252 (a superset of ISO-8859-1 that also covers the punctuation Windows
    tools add), and finally latin-1, which can decode any byte at all.

    Raises :class:`UnicodeDecodeError` only when a BOM promises an encoding the
    bytes do not actually honour -- a corrupt or truncated file. The scanner
    turns that into a loud ``error`` verdict rather than a silently mangled
    diff."""
    return decode_text(Path(path).read_bytes())


def decode_text(data):
    enc = _bom_encoding(data)
    if enc is not None:
        text = data.decode(enc)  # a bad BOM'd file raises -> error verdict
    else:
        for fallback in ('utf-8', 'cp1252', 'latin-1'):
            try:
                text = data.decode(fallback)
                break
            except UnicodeDecodeError:
                continue
    return text.replace('\r\n', '\n').replace('\r', '\n')


def looks_binary(path):
    """True for a file that is not decodable text. A UTF-16/UTF-32 BOM'd file
    carries NUL bytes but is text, so the BOM is checked before the NUL scan
    that flags binaries -- without this a UTF-16 ARXML read as 'binary' and its
    diff was never shown."""
    with open(path, 'rb') as f:
        head = f.read(8192)
    if _bom_encoding(head) is not None:
        return False
    return b'\0' in head


class FileContent:
    """One read, shared by comparison, semantic enrichment and move pairing."""
    def __init__(self, path):
        self.data = Path(path).read_bytes()
        self.binary = _bom_encoding(self.data) is None and b'\0' in self.data[:8192]
        self._text = None

    @property
    def text(self):
        if self._text is None:
            self._text = decode_text(self.data)
        return self._text


def _content(path, cache):
    if cache is None:
        return FileContent(path)
    key = str(path)
    if key not in cache:
        cache[key] = FileContent(path)
    return cache[key]


def list_files(root, errors=None):
    """All files under root as relative posix paths.

    Fail-safe: Path.rglob (used before) swallows PermissionError silently, so
    a locked or unreadable folder would VANISH from the compare without a
    trace. os.walk lets us capture every listing error: each one is appended
    to `errors` as (rel_path, message), or re-raised when no list is given.
    A file missing from the compare must never be silent."""
    root = Path(root)
    out = set()

    def on_error(err):
        if errors is None:
            raise err
        p = getattr(err, 'filename', None)
        try:
            rel = Path(p).relative_to(root).as_posix() if p else str(root)
        except ValueError:
            rel = str(p)
        errors.append((rel, '{}: {}'.format(type(err).__name__, err)))

    for dirpath, dirnames, filenames in os.walk(str(root), onerror=on_error):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(root)
        for name in filenames:
            out.add((rel_dir / name).as_posix())
    return out


def compare_file(old_root, new_root, rel, user_rules=()):
    """Full comparison result for one relative path present in both trees."""
    old_p = Path(old_root) / rel
    new_p = Path(new_root) / rel
    old, new = FileContent(old_p), FileContent(new_p)
    if old.data == new.data:
        return {'status': 'identical', 'hunks': [], 'renames': {}, 'notes': [], 'binary': old.binary}
    if old.binary or new.binary:
        return {'status': 'real-change', 'hunks': [], 'renames': {}, 'notes': ['binary'], 'binary': True}
    old_text, new_text = old.text, new.text
    if old_text == new_text:
        # bytes differed but normalized text equal: EOL style or BOM only
        return {'status': 'ignorable-only', 'hunks': [], 'renames': {},
                'notes': ['line-endings'], 'binary': False}
    result = compare_pair(old_text, new_text, rel, user_rules)
    result['binary'] = False
    if result['status'] == 'real-change':
        result.update(_semantic_info(rel, old_text, new_text))
    return result


def _semantic_info(rel, old_text, new_text):
    out = {}
    rs = ruleset_for(rel)
    if rs == 'arxml':
        try:
            old_text = ET.fromstring(old_text) if old_text is not None else None
            new_text = ET.fromstring(new_text) if new_text is not None else None
        except ET.ParseError:
            return out
        d = arxml_rules.interface_diff(old_text, new_text)
        if d is not None:
            out['ifaces'] = d
        d = arxml_rules.swc_diff(old_text, new_text)
        if d is not None and not arxml_rules.swc_diff_empty(d):
            out['swc'] = d
    elif rs == 'a2l':
        d = a2l_rules.a2l_diff(old_text, new_text)
        if d['added'] or d['removed']:
            out['a2l'] = d
    elif Path(rel).suffix.lower() == '.c':
        d = c_rules.rte_diff(old_text, new_text)
        if d['added'] or d['removed']:
            out['rte'] = d
    return out


# Comparing a changed file is CPU-bound (comment stripping and the semantic
# rollups), so a big generation compare is spread over worker processes. Small
# compares stay in-process: starting workers costs more than they would save.
PARALLEL_MIN_PAIRS = 50
MAX_WORKERS = 8
# A pair whose two files together are larger than this is always compared in
# this process, never in the pool: up to MAX_WORKERS big ARXML or A2L files
# held in memory at once is what could turn a scan that passes sequentially
# into a MemoryError. It is compared alone, too: no later pair is handed to a
# worker until it is done (see _PairCompare).
_POOL_MAX_PAIR_BYTES = 32 * 1024 * 1024
# The raw bytes (old plus new file) of the pairs handed to workers and not yet
# returned stay under this. A real-change ARXML compare holds about 15 times
# its pair size in memory, so the cap is on the input, not on the workers: 8
# pairs of 32 MiB at once is what used to push an 8 GB machine out of memory.
# A pair larger than the budget runs alone. Tests patch it.
_POOL_INFLIGHT_BYTES = 64 * 1024 * 1024
# What a worker sends back instead of a result when it ran out of memory; the
# calling process then redoes that pair itself.
_RETRY_IN_PROCESS = '__retry_in_process__'
# Environment switch for the worker count that configured_workers() returns
# (the CLI and the viewer pass it to scan()): `1` keeps the scan in one
# process, another positive whole number caps the workers. Anything else is an
# error, never silently ignored.
SCAN_WORKERS_ENV = 'COMPARE_TOOL_SCAN_WORKERS'

# What a scan reports about its worker processes (see scan(diagnostics=)):
# the worker count it used (1 = no pool), the file pairs that were compared in
# the calling process although they were meant for a worker, and the first
# failure that caused it ('<ExceptionType>: <message>', None when nothing
# failed). redone > 0 with failure None is only a worker running out of memory.
PoolOutcome = namedtuple('PoolOutcome', 'workers redone failure')


def _available_cpus():
    """CPUs this process may use. os.cpu_count() counts the whole machine and
    ignores an affinity mask, so a pinned or restricted process would start far
    more workers than it can run. The newer calls are guarded: process_cpu_count
    needs Python 3.13, sched_getaffinity does not exist on Windows or macOS."""
    count = None
    try:
        if hasattr(os, 'process_cpu_count'):
            count = os.process_cpu_count()
        elif hasattr(os, 'sched_getaffinity'):
            count = len(os.sched_getaffinity(0))
    except OSError:
        count = None
    return count or os.cpu_count() or 1


def configured_workers():
    """The worker count for a scan that should use the machine: min(available
    CPUs, MAX_WORKERS), capped by COMPARE_TOOL_SCAN_WORKERS. Raises ValueError
    for a bad value. scan() itself defaults to 1, so a caller opts in by
    passing this."""
    default = min(_available_cpus(), MAX_WORKERS)
    raw = os.environ.get(SCAN_WORKERS_ENV, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError('{} must be a positive whole number (1 = no worker '
                         'processes), got {!r}'.format(SCAN_WORKERS_ENV, raw))
    return min(value, default)


def _worker_init():
    """Workers ignore Ctrl+C: the calling process gets it, and stops them."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _compare_task(old_root, new_root, rel, user_rules):
    """One file pair, run in a worker process. Fail-safe exactly like the
    in-process loop: an exception becomes the same loud 'error' entry, except
    running out of memory, which is handed back to be redone in the caller."""
    try:
        return compare_file(old_root, new_root, rel, user_rules)
    except MemoryError:
        return _RETRY_IN_PROCESS
    except Exception as e:
        return _error_result('compare failed: {}: {}'.format(type(e).__name__, e))


def _pair_bytes(old_root, new_root, rel):
    """Combined size of the two files; unknown (None) when one cannot be read,
    which is then left to the in-process comparison to report."""
    try:
        return (os.path.getsize(os.path.join(old_root, rel)) +
                os.path.getsize(os.path.join(new_root, rel)))
    except OSError:
        return None


def _describe(exc):
    """``<ExceptionType>: <message>`` on one line: what a pool failure is
    reported as."""
    text = ' '.join(str(exc).split())
    return '{}: {}'.format(type(exc).__name__, text) if text else type(exc).__name__


def _terminate_workers(pool):
    """Stop the worker processes now. shutdown(wait=True) lets every running
    task finish, which for an abort or Ctrl+C means waiting for up to MAX_WORKERS
    pairs. ProcessPoolExecutor.terminate_workers exists from Python 3.14; before
    that the processes are in a private dict, so this is guarded and a pool
    without them (a test double) is left to shut down on its own.

    Known risk: a worker killed while it is part-way through sending a large
    result can leave half a message in the result pipe, and the executor's
    management thread then waits for the rest (the parent holds the pipe's
    write end, so it never sees EOF). That makes shutdown hang on Python 3.8 to
    3.13; the window is the few milliseconds a result takes to cross the pipe.
    It is the price of not waiting for the pairs the workers are on."""
    terminate = getattr(pool, 'terminate_workers', None)
    if terminate is not None:
        terminate()
        return
    for process in list((getattr(pool, '_processes', None) or {}).values()):
        try:
            process.terminate()
        except (OSError, ValueError, AttributeError):
            pass  # already gone, or closed: nothing left to stop


class _PairCompare:
    """Compares the files present on both sides, in worker processes when
    there are enough of them. ``result(rel)`` hands back one pair's result.

    The caller consumes pairs in sorted path order, so progress is reported
    from the calling process and the result dict is built in the same order as
    an in-process scan. A pair is compared here instead of in a worker when it
    is large (_POOL_MAX_PAIR_BYTES), when its worker ran out of memory, or when
    the pool or that pair's future fails: the answer is the same, never a
    missing or empty one.

    Pairs are handed to the pool lazily, in sorted order, as results are
    consumed, so that the raw bytes of the pairs in flight stay under
    _POOL_INFLIGHT_BYTES (a pair larger than that runs alone: it starts only
    when nothing else is in flight). A pair too large for any worker is a
    barrier: nothing after it is submitted until the calling process has
    compared it, so it never overlaps worker memory. The sizes are read when a
    pair is about to be submitted, not in an up-front pass.

    Two failures are kept apart. The pool is dead (it could not start, a
    worker died, an initializer crashed: BrokenProcessPool) and every pair not
    yet returned is redone here. One future failed on its own (a result that
    could not be sent back, say) and only that pair is redone; the pool keeps
    working. Either way the first failure is recorded and every redone pair is
    counted, so a pool that quietly never works is visible: ``outcome()`` is
    ``PoolOutcome(workers, 0, None)`` on the normal path.
    """

    def __init__(self, old_root, new_root, pairs, user_rules, workers):
        self._args = (old_root, new_root)
        self._rules = user_rules
        self._pairs = pairs
        self._pos = 0               # the next pair to hand to a worker
        self._sized = None          # (position, bytes) of the pair at _pos
        self._pool = None
        self._dead = False          # the pool failed: everything left runs here
        self._futures = {}          # rel -> (future, bytes) in flight
        self._inflight = 0
        self.workers = 1
        self.redone = 0
        self.failure = None
        if workers > 1 and len(pairs) >= PARALLEL_MIN_PAIRS:
            self.workers = workers
            try:
                self._pool = ProcessPoolExecutor(
                    max_workers=workers, mp_context=multiprocessing.get_context('spawn'),
                    initializer=_worker_init)
                self._fill()
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    self.close(abort=True)
                    raise  # Ctrl+C while starting: stop, with no pool left
                self._pool_failed(exc)

    def _note_failure(self, exc):
        if self.failure is None:
            self.failure = _describe(exc)

    def _pool_failed(self, exc):
        """The pool cannot be used: remember why, and compare every pair that
        was meant for a worker and has not been returned here."""
        self._note_failure(exc)
        self._dead = True
        self.close(abort=True)

    def _pair_size(self):
        """Bytes of the pair at the submission position, read once per position."""
        if self._sized is None or self._sized[0] != self._pos:
            self._sized = (self._pos, _pair_bytes(*self._args, self._pairs[self._pos]))
        return self._sized[1]

    def _fill(self):
        """Hand pairs to the pool, in order, while they fit the budget."""
        while self._pos < len(self._pairs):
            size = self._pair_size()
            if size is None:
                self._pos += 1   # unreadable: compared here, which reports why
                continue
            if size > _POOL_MAX_PAIR_BYTES:
                return           # compared here, alone: a barrier until result() passes it
            if self._inflight and self._inflight + size > _POOL_INFLIGHT_BYTES:
                return           # wait for results to free memory
            rel = self._pairs[self._pos]
            self._futures[rel] = (self._pool.submit(
                _compare_task, self._args[0], self._args[1], rel, self._rules), size)
            self._inflight += size
            self._pos += 1

    def _top_up(self):
        if self._pool is None:
            return
        try:
            self._fill()
        except Exception as exc:  # the pool refuses work: it is dead
            self._pool_failed(exc)

    def _poolable(self, rel):
        """Whether this pair would have gone to a worker (readable, not too
        large), for counting what a dead pool made us redo."""
        size = _pair_bytes(self._args[0], self._args[1], rel)
        return size is not None and size <= _POOL_MAX_PAIR_BYTES

    def result(self, rel):
        self._top_up()
        redo = False
        entry = self._futures.pop(rel, None)
        if entry is not None:
            future, size = entry
            self._inflight -= size
            try:
                outcome = future.result()
            except BrokenProcessPool as exc:
                # the pool is dead: this pair and every later one is redone
                self._pool_failed(exc)
                redo = True
            except Exception as exc:
                # this pair's future failed, the pool is fine (_compare_task
                # catches every per-file exception itself, so this is a pool
                # fault such as a result that cannot be pickled)
                self._note_failure(exc)
                redo = True
            else:
                if outcome != _RETRY_IN_PROCESS:
                    self._top_up()
                    return outcome
                redo = True  # the worker ran out of memory: not a pool failure
            if redo and self._futures:
                # memory is the likely reason, and _top_up already gave the
                # other workers up to the budget: let them finish (their
                # results stay queued, in order) so this pair runs alone
                wait_for_futures([future for future, _size in self._futures.values()])
        elif self._dead:
            redo = self._poolable(rel)  # the pool failed before this pair was submitted
        elif (self._pool is not None and self._pos < len(self._pairs)
              and self._pairs[self._pos] == rel):
            self._pos += 1   # a pair too large for a worker: passed the barrier
        if redo:
            self.redone += 1
        # in-process: a failure here reaches the caller's per-file handler
        outcome = compare_file(self._args[0], self._args[1], rel, self._rules)
        self._top_up()
        return outcome

    def outcome(self):
        return PoolOutcome(self.workers, self.redone, self.failure)

    def close(self, abort=False):
        """Drop what has not started. A finished scan waits for the pool; an
        abort (Ctrl+C, a progress callback that stops the scan, a failed pool)
        terminates the workers instead of waiting for the pairs they run."""
        pool, self._pool = self._pool, None
        futures, self._futures = self._futures, {}
        self._inflight = 0
        if pool is None:
            return
        for future, _size in futures.values():
            future.cancel()
        if abort:
            _terminate_workers(pool)
        pool.shutdown(wait=True)


def _single_info(root, rel, is_added, cache=None):
    content = _content(Path(root) / rel, cache)
    if content.binary:
        return {'binary': True}
    text = content.text
    return dict(_semantic_info(rel, None if is_added else text,
                               text if is_added else None), binary=False)


def _matches(rel, patterns):
    """Glob match against the relative path or the bare file name."""
    name = rel.rsplit('/', 1)[-1]
    return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat)
               for pat in patterns)


def _error_result(msg):
    """Fail-safe placeholder for a path that could NOT be compared. Loud by
    design: counted separately, listed in terminal and report, exit code 2.
    Treat every such path as potentially changed."""
    return {'status': 'error', 'hunks': [], 'renames': {}, 'notes': [msg],
            'binary': False}


def fold_status(result, fold):
    """Apply the caller's compare rules to one result: a status listed in
    `fold` is not reported as its own verdict, so the file counts as
    'identical' instead.

    Only noise verdicts may be folded -- a folded file genuinely has no
    difference that matters under these rules. 'real-change', 'added',
    'deleted' and 'error' are never foldable, so no real change can be
    silenced. The hunks stay on the result, so a viewer can still show the
    ignored differences; only the verdict changes."""
    status = result['status']
    if status in fold and status in FOLDABLE:
        result['status'] = 'identical'
        result['notes'].append('{} differences ignored by the current compare '
                               'rules'.format(status))
    return result


def _shadow_lines(rel, text):
    """The file's non-blank shadow lines, under its own ruleset.

    Similarity is scored on the shadow so a file that moved AND was regenerated
    still matches: on the raw text every other line carries a fresh UUID or
    timestamp, which is exactly the churn the rest of the tool exists to look
    past."""
    rs = ruleset_for(rel)
    if rs == 'c':
        shadow = c_rules.c_shadow(text)
    elif rs == 'arxml':
        shadow = arxml_rules.arxml_shadow(text)
    elif rs == 'a2l':
        shadow = a2l_rules.a2l_shadow(text)
    else:
        shadow = c_rules.collapse_ws(text)
    return [ln for ln in shadow.split('\n') if ln.strip()]


def _candidate(root, rel, cache=None):
    """Read one side of a possible move; the caller records read failures."""
    path = Path(root) / rel
    ext = rel[rel.rfind('.'):].lower() if '.' in rel.rsplit('/', 1)[-1] else ''
    content = _content(path, cache)
    digest = hashlib.sha1(content.data).hexdigest()
    lines = None if content.binary else _shadow_lines(rel, content.text)
    return filepair.Candidate(rel, ext, digest, lines)


def _link_moves(results, old_root, new_root, user_rules=(), cache=None):
    """Cross-reference added files with the deleted ones they came from.

    The two entries KEEP their `added` / `deleted` verdicts and their place in
    the counts: a file that moved is a change to the tree, and a pipeline
    gating on that must not stop seeing it. What the pair adds is the diff --
    `hunks` on the added entry describe it against the file it came from
    instead of leaving the reviewer to read both in full -- plus `move_status`,
    the verdict that pair WOULD have had if the path had not changed.
    """
    added, deleted = [], []
    for rel, result in results.items():
        status = result['status']
        if status not in ('added', 'deleted'):
            continue
        root, candidates = (new_root, added) if status == 'added' else (old_root, deleted)
        try:
            candidates.append(_candidate(root, rel, cache))
        except (OSError, UnicodeError) as exc:
            # A file can become unreadable after its initial validation.
            results[rel] = _error_result('move candidate read failed: {}: {}'.format(
                type(exc).__name__, exc))
    for a_rel, (d_rel, sim) in filepair.find_moves(added, deleted).items():
        try:
            old = _content(Path(old_root) / d_rel, cache)
            new = _content(Path(new_root) / a_rel, cache)
            pair = ({'status': 'identical', 'hunks': [], 'renames': {}}
                    if old.binary or new.binary else
                    compare_pair(old.text, new.text, a_rel, user_rules))
        except (OSError, UnicodeError) as exc:
            results[a_rel] = _error_result('move comparison failed: {}'.format(exc))
            results[d_rel] = _error_result('move comparison failed: {}'.format(exc))
            continue
        results[a_rel]['moved_from'] = d_rel
        results[a_rel]['move_similarity'] = sim
        results[a_rel]['move_status'] = pair['status']
        results[a_rel]['hunks'] = pair['hunks']
        results[a_rel]['renames'] = pair['renames']
        results[d_rel]['moved_to'] = a_rel
        results[d_rel]['move_similarity'] = sim
        results[d_rel]['move_status'] = pair['status']


def scan(old_root, new_root, progress=None, exclude=(), include=(), fold=(),
         user_rules=(), workers=1, diagnostics=None):
    """Compare two trees. Returns {rel_path: result} sorted by path.
    result: {status, hunks, renames, notes, binary[, ifaces]}.
    status 'error' = the path could not be listed or compared (see notes).
    exclude: glob patterns (relative path or file name) to skip entirely.
    include: when non-empty, only paths matching one of these globs are
    compared (exclude still applies on top).
    fold: noise statuses that should not be reported separately -- those files
    come back as 'identical' (see fold_status).
    user_rules: extra noise patterns from a --rules file, applied on top of the
    built-in ones (see compare_tool.userrules).
    workers: processes that compare file pairs. The default, 1, compares in
    this process, and so does any scan of fewer than PARALLEL_MIN_PAIRS pairs.
    A caller that wants the machine passes configured_workers() (the CLI and
    the viewer do; it honours COMPARE_TOOL_SCAN_WORKERS and raises ValueError
    for a bad value). Worker processes are started with the 'spawn' method, so
    a script that calls scan(workers=N) must guard its entry point with
    ``if __name__ == '__main__':`` -- on Windows each worker re-imports the
    script. The results are the same either way, in the same sorted order.
    diagnostics: a list that scan appends one PoolOutcome to when it returns
    (workers used, pairs redone in this process, first failure); a pool that
    fails never changes the results."""
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        raise ValueError('workers must be a whole number of 1 or more (pass '
                         'scanner.configured_workers() to use the machine), got {!r}'
                         .format(workers))
    cache = {}
    fold = tuple(fold)
    old_errors, new_errors = [], []
    old_files = list_files(old_root, old_errors)
    new_files = list_files(new_root, new_errors)
    results = {}
    # listing errors are NEVER filtered by include/exclude: an unlisted
    # folder could hide files of any type, so it must always surface
    for side, errs in (('BASELINE', old_errors), ('CURRENT', new_errors)):
        for rel, msg in errs:
            note = 'folder listing failed on {} side: {}'.format(side, msg)
            if rel in results:
                results[rel]['notes'].append(note)
            else:
                results[rel] = _error_result(note)
    def under_failed(rel, errs):
        """True when rel lives inside a folder whose listing failed on the
        given side: the file may exist there unseen, so a one-sided file
        cannot be trusted as added/deleted."""
        return any(d in ('.', '') or rel == d or rel.startswith(d + '/')
                   for d, _msg in errs)

    all_paths = sorted(p for p in old_files | new_files
                       if (not include or _matches(p, include))
                       and not _matches(p, exclude))
    pairs = [rel for rel in all_paths if rel in old_files and rel in new_files]
    compare = _PairCompare(old_root, new_root, pairs, user_rules, workers)
    completed = False
    try:
        for idx, rel in enumerate(all_paths):
            try:
                if rel in old_files and rel in new_files:
                    results[rel] = compare.result(rel)
                elif rel in new_files:
                    if under_failed(rel, old_errors):
                        results[rel] = _error_result(
                            'not compared: OLD folder listing failed -- cannot '
                            'tell whether this file was added or changed')
                    else:
                        r = {'status': 'added', 'hunks': [], 'renames': {}, 'notes': [], 'binary': False}
                        r.update(_single_info(new_root, rel, is_added=True, cache=cache))
                        results[rel] = r
                else:
                    if under_failed(rel, new_errors):
                        results[rel] = _error_result(
                            'not compared: NEW folder listing failed -- cannot '
                            'tell whether this file was deleted or is unreadable')
                    else:
                        r = {'status': 'deleted', 'hunks': [], 'renames': {}, 'notes': [], 'binary': False}
                        r.update(_single_info(old_root, rel, is_added=False, cache=cache))
                        results[rel] = r
            except Exception as e:  # fail-safe: one bad file must not kill the
                # run NOR disappear -- it becomes a loud 'error' entry instead
                results[rel] = _error_result(
                    'compare failed: {}: {}'.format(type(e).__name__, e))
            if fold:
                fold_status(results[rel], fold)
            if progress:
                progress(idx + 1, len(all_paths), rel)
        completed = True
    finally:
        # an aborted scan stops its workers instead of waiting for them
        compare.close(abort=not completed)
    if diagnostics is not None:
        diagnostics.append(compare.outcome())
    # after every verdict is settled: folding cannot reach 'added'/'deleted',
    # so the candidate set is the same either way, and pairing must never be
    # what decides a verdict
    _link_moves(results, old_root, new_root, user_rules, cache)
    return results


def summarize(results):
    counts = {'identical': 0, 'comment-only': 0, 'ignorable-only': 0, 'real-change': 0,
              'added': 0, 'deleted': 0, 'error': 0}
    for r in results.values():
        counts[r['status']] += 1
    return counts


def summarize_ifaces(results):
    """Flatten per-file interface diffs into two lists of
    (rel_path, interface_path, tag), sorted by file then interface."""
    added, removed = [], []
    for rel, r in sorted(results.items()):
        d = r.get('ifaces')
        if not d:
            continue
        added.extend((rel, p, t) for p, t in d['added'])
        removed.extend((rel, p, t) for p, t in d['removed'])
    return added, removed


def summarize_swcs(results):
    """Flatten per-file swc diffs. Returns

        {'swcs': {'added': [(rel, swc)], 'removed': [...]},
         'ports'|'runnables'|'events': {
             'added': [(rel, swc, name, desc)], 'removed': [...],
             'changed': [(rel, swc, name, old_desc, new_desc)]}}
    """
    out = {'swcs': {'added': [], 'removed': []}}
    for cat in arxml_rules.SWC_CATEGORIES:
        out[cat] = {'added': [], 'removed': [], 'changed': []}
    for rel, r in sorted(results.items()):
        d = r.get('swc')
        if not d:
            continue
        for k in ('added', 'removed'):
            out['swcs'][k].extend((rel, s) for s in d['swcs'][k])
        for cat in arxml_rules.SWC_CATEGORIES:
            for k in ('added', 'removed', 'changed'):
                out[cat][k].extend((rel,) + row for row in d[cat][k])
    return out


def summarize_rte(results):
    """Flatten per-file RTE diffs into two lists of (rel_path, api_name)."""
    added, removed = [], []
    for rel, r in sorted(results.items()):
        d = r.get('rte')
        if not d:
            continue
        added.extend((rel, n) for n in d['added'])
        removed.extend((rel, n) for n in d['removed'])
    return added, removed


def summarize_a2l(results):
    """Flatten per-file A2L diffs into two lists of (rel_path, name, kind)."""
    added, removed = [], []
    for rel, r in sorted(results.items()):
        d = r.get('a2l')
        if not d:
            continue
        added.extend((rel, n, k) for n, k in d['added'])
        removed.extend((rel, n, k) for n, k in d['removed'])
    return added, removed
