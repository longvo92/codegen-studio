"""packaging/check_vendored.py: the vendored ARXML engine against arxml_handler.

Every allowed adaptation must pass, and every other difference must be reported
by module and definition; what the script prints is its interface, so the
messages are pinned here. Each "hides drift" hole found in review has a test.
"""

import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    'check_vendored',
    Path(__file__).resolve().parent.parent / 'packaging' / 'check_vendored.py')
check_vendored = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_vendored)

PLAIN_UP = '''"""Collect things.

    Keep   this  spacing.
"""

from __future__ import annotations

import json
from pathlib import Path

from paths import is_within


def collect(folder: Path) -> list:
    files: list[Path] = []
    if is_within(folder, folder):
        files.append(folder)
    return files


def dump(value):
    return json.dumps(value)


class Box:
    count: int = 0

    def make(self):
        class Inner:
            size: int = 1

        value: int = 2
        return Inner, value
'''

PLAIN_VEN = '''"""Collect things.

    Keep   this  spacing.
"""

from __future__ import annotations

import json
from pathlib import Path

from .paths import is_within


def collect(folder: Path) -> list:
    files = []
    if is_within(folder, folder):
        files.append(folder)
    return files


def dump(value):
    return json.dumps(value)


class Box:
    count: int = 0

    def make(self):
        class Inner:
            size: int = 1

        value = 2
        return Inner, value
'''

HEADER_UP = '''class Plan:
    def report(self, outcome):
        return {
            "tool": "AUTOSAR S/R Incremental Patcher",
            "version": "0.1.0",
            "outcome": outcome,
        }


def other():
    return {"outcome": 1}
'''

HEADER_VEN = '''from .. import APP_NAME, __version__


class Plan:
    def report(self, outcome):
        return {
            "tool": APP_NAME,
            "version": __version__,
            "outcome": outcome,
        }


def other():
    return {"outcome": 1}
'''

UNDO_UP = 'MESSAGE = "use Revert Last Apply first"\n'
UNDO_VEN = 'MESSAGE = "use Undo first"\n'


class CheckVendoredCase(unittest.TestCase):
    modules = ('engine.py',)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.up, self.ven = root / 'upstream', root / 'vendored'
        self.up.mkdir()
        self.ven.mkdir()
        (self.ven / '__init__.py').write_text('"""Package."""\n')
        patcher = mock.patch.object(check_vendored, 'MODULES', self.modules)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, upstream, vendored, newline='\n'):
        (self.up / name).write_bytes(upstream.replace('\n', newline).encode('utf-8'))
        (self.ven / name).write_bytes(vendored.replace('\n', newline).encode('utf-8'))

    def drift(self, ref=None):
        return check_vendored.check(self.up, self.ven, ref)

    def problems(self, name='engine.py'):
        return self.drift()[name]

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check_vendored.main(list(args) + ['--vendored', str(self.ven)])
        return code, out.getvalue(), err.getvalue()


class AllowedAdaptationTests(CheckVendoredCase):
    modules = ('engine.py', 'diff_engine.py', 'file_transaction.py')

    def setUp(self):
        super().setUp()
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)
        self.write('diff_engine.py', HEADER_UP, HEADER_VEN)
        self.write('file_transaction.py', UNDO_UP, UNDO_VEN)

    def test_allowed_adaptations_pass(self):
        self.assertEqual(self.drift(), {})

    def test_line_endings_and_blank_lines_between_statements_are_ignored(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('\n\n\n', '\n\n'), newline='\r\n')
        self.assertEqual(self.drift(), {})

    def test_omitted_function_may_be_absent_but_not_present(self):
        extra = '\n\ndef report_text(report):\n    return str(report)\n'
        with mock.patch.object(check_vendored, 'OMITTED', {'engine.py': {'report_text'}}):
            self.write('engine.py', PLAIN_UP + extra, PLAIN_VEN)
            self.assertEqual(self.drift(), {})
            self.write('engine.py', PLAIN_UP + extra, PLAIN_VEN + extra)
            self.assertIn('report_text is vendored but listed as omitted', self.problems())
        self.write('engine.py', PLAIN_UP + extra, PLAIN_VEN)
        self.assertIn('missing in CodeGen Studio: report_text', self.problems())

    def test_import_used_only_by_an_omitted_function_may_be_dropped(self):
        with mock.patch.object(check_vendored, 'OMITTED', {'engine.py': {'dump'}}):
            self.write('engine.py', PLAIN_UP,
                       PLAIN_VEN.replace('import json\n', '').replace(
                           'def dump(value):\n    return json.dumps(value)\n\n\n', ''))
            self.assertEqual(self.drift(), {})


class DroppedImportTests(CheckVendoredCase):
    REEXPORT_UP = ('from __future__ import annotations\n\n'
                   'from file_transaction import revert_patch as revert_patch\n'
                   'from file_transaction import commit\n\n\n'
                   'def apply(plan):\n    return commit(plan)\n\n\n'
                   'def save_report(plan):\n    return plan\n')

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(check_vendored, 'OMITTED', {'engine.py': {'save_report'}})
        patcher.start()
        self.addCleanup(patcher.stop)

    def vendored(self, text):
        return text.replace('from file_transaction', 'from .file_transaction')

    def test_re_export_may_not_be_dropped_even_in_an_omitting_module(self):
        up = self.REEXPORT_UP
        ven = self.vendored(up.replace(
            'from file_transaction import revert_patch as revert_patch\n', '')).replace(
            'def save_report(plan):\n    return plan\n', '').rstrip('\n') + '\n'
        self.write('engine.py', up, ven)
        self.assertEqual(self.drift()['engine.py'], [
            'import dropped from arxml_handler: from file_transaction import revert_patch '
            'as revert_patch'])

    def test_name_listed_in_all_may_not_be_dropped(self):
        up = self.REEXPORT_UP.replace(
            'from file_transaction import revert_patch as revert_patch\n',
            'from file_transaction import revert_patch\n') + '\n\n__all__ = ["revert_patch"]\n'
        ven = self.vendored(up.replace('from file_transaction import revert_patch\n', ''))
        ven = ven.replace('def save_report(plan):\n    return plan\n\n\n', '')
        self.write('engine.py', up, ven)
        self.assertIn('import dropped from arxml_handler: from file_transaction import '
                      'revert_patch', self.drift()['engine.py'])

    def test_name_only_used_by_an_omitted_function_may_be_dropped(self):
        up = self.REEXPORT_UP.replace(
            'from file_transaction import revert_patch as revert_patch\n',
            'from file_transaction import revert_patch\n').replace(
            'return plan\n', 'return revert_patch(plan)\n')
        ven = self.vendored(up.replace('from file_transaction import revert_patch\n', ''))
        ven = ven.replace('\n\ndef save_report(plan):\n    return revert_patch(plan)\n', '')
        self.write('engine.py', up, ven)
        self.assertEqual(self.drift(), {})

    def test_name_used_by_kept_code_may_not_be_dropped(self):
        up = self.REEXPORT_UP.replace(
            'from file_transaction import revert_patch as revert_patch\n',
            'from file_transaction import revert_patch\n').replace(
            'return commit(plan)', 'return commit(revert_patch(plan))')
        ven = self.vendored(up.replace('from file_transaction import revert_patch\n', ''))
        ven = ven.replace('def save_report(plan):\n    return plan\n', '').rstrip('\n') + '\n'
        self.write('engine.py', up, ven)
        self.assertIn('import dropped from arxml_handler: from file_transaction import '
                      'revert_patch', self.drift()['engine.py'])


class DriftIsReportedTests(CheckVendoredCase):
    def setUp(self):
        super().setUp()
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)

    def test_body_change_is_reported_by_definition(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('files.append(folder)', 'pass'))
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith('collect differs'), problems)
        self.assertIn('files.append(folder)', problems[0])

    def test_changed_value_behind_a_local_annotation_is_reported(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('files = []', 'files: list = [1]'))
        self.assertTrue(self.problems()[0].startswith('collect differs'))

    def test_class_field_annotation_is_compared(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('count: int = 0', 'count = 0'))
        self.assertTrue(self.problems()[0].startswith('Box differs'))

    def test_nested_class_field_annotation_is_compared(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('size: int = 1', 'size = 1'))
        self.assertTrue(self.problems()[0].startswith('Box differs'))

    def test_missing_and_extra_definitions(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('def dump', 'def dump_now'))
        problems = self.problems()
        self.assertIn('missing in CodeGen Studio: dump', problems)
        self.assertIn('only in CodeGen Studio: dump_now', problems)

    def test_dropped_import_that_is_still_used_is_reported(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('import json\n', ''))
        self.assertIn('import dropped from arxml_handler: import json', self.problems())

    def test_dropped_future_import_is_reported_even_if_unused(self):
        self.write('engine.py', PLAIN_UP,
                   PLAIN_VEN.replace('from __future__ import annotations\n\n', ''))
        self.assertIn('import dropped from arxml_handler: from __future__ import annotations',
                      self.problems())

    def test_unused_import_dropped_in_a_module_without_omissions_is_reported(self):
        self.write('engine.py', PLAIN_UP.replace('import json\n', 'import json\nimport os\n'),
                   PLAIN_VEN)
        self.assertIn('import dropped from arxml_handler: import os', self.problems())

    def test_extra_import_is_reported(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('import json\n', 'import json\nimport os\n'))
        self.assertIn('import not in arxml_handler: import os', self.problems())

    def test_import_alias_swap_is_reported(self):
        self.write('engine.py', PLAIN_UP.replace('import json\n', 'import json as j\n').replace(
            'json.dumps', 'j.dumps'), PLAIN_VEN.replace('import json\n', 'import json as k\n')
            .replace('json.dumps', 'k.dumps'))
        problems = self.problems()
        self.assertIn('import not in arxml_handler: import json as k', problems)
        self.assertTrue(any(p.startswith('dump differs') for p in problems), problems)

    def test_duplicated_statement_is_reported(self):
        duplicate = '\n\ndef dump(value):\n    return json.dumps(value)\n'
        self.write('engine.py', PLAIN_UP, PLAIN_VEN + duplicate)
        problems = self.problems()
        self.assertTrue(any(p.startswith('defined more than once in CodeGen Studio: dump')
                            for p in problems), problems)
        self.assertIn('only in CodeGen Studio: dump (occurrence 2)', problems)

    def test_duplicate_in_arxml_handler_is_reported_too(self):
        duplicate = '\n\ndef dump(value):\n    return json.dumps(value)\n'
        self.write('engine.py', PLAIN_UP + duplicate, PLAIN_VEN)
        self.assertTrue(any(p.startswith('defined more than once in arxml_handler: dump')
                            for p in self.problems()), self.problems())

    def test_identical_repeated_statements_are_not_drift(self):
        stubs = ('\n\n@overload\ndef pick(x: int) -> int: ...\n\n\n'
                 '@overload\ndef pick(x: str) -> str: ...\n\n\n'
                 'def pick(x):\n    return x\n\n\nX = 1\nX = X + 1\n')
        self.write('engine.py', PLAIN_UP + stubs, PLAIN_VEN + stubs)
        self.assertEqual(self.drift(), {})

    def test_repeated_statement_with_a_different_body_is_still_reported(self):
        stubs = '\n\nX = 1\nX = X + 1\n'
        self.write('engine.py', PLAIN_UP + stubs, PLAIN_VEN + stubs.replace('X + 1', 'X + 2'))
        self.assertTrue(self.problems()[0].startswith('X (occurrence 2) differs'))

    def test_parenthesised_value_behind_a_local_annotation_is_kept(self):
        body = '\n\ndef total(a, b):\n    x: int = (a + b)\n    return x\n'
        self.write('engine.py', PLAIN_UP + body, PLAIN_VEN + body)
        self.assertEqual(self.drift(), {})
        self.write('engine.py', PLAIN_UP + body, PLAIN_VEN + body.replace('(a + b)', 'a + b'))
        self.assertTrue(self.problems()[0].startswith('total differs'))

    def test_reordered_statements_are_reported(self):
        head, rest = PLAIN_VEN.split('def collect', 1)
        collect, tail = rest.split('def dump', 1)
        reordered = head + 'def dump' + tail.split('class Box', 1)[0] + 'def collect' + collect \
            + 'class Box' + tail.split('class Box', 1)[1]
        self.write('engine.py', PLAIN_UP, reordered)
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith('statement order differs'), problems)

    def test_whitespace_inside_a_docstring_is_compared(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('Keep   this  spacing.',
                                                            'Keep this spacing.'))
        self.assertEqual(self.problems()[0][:12], '__doc__ diff')
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('Collect things.\n',
                                                            'Collect things.\n\n'))
        self.assertEqual(self.problems()[0][:12], '__doc__ diff')

    def test_syntax_error_is_reported_not_swallowed(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN + '\ndef broken(:\n')
        self.assertTrue(self.problems()[0].startswith('cannot parse vendored module'))


class RewriteScopeTests(CheckVendoredCase):
    modules = ('engine.py', 'diff_engine.py', 'file_transaction.py')

    def setUp(self):
        super().setUp()
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)
        self.write('diff_engine.py', HEADER_UP, HEADER_VEN)
        self.write('file_transaction.py', UNDO_UP, UNDO_VEN)

    def test_tool_rewrite_is_not_applied_outside_diff_engine(self):
        self.write('engine.py', PLAIN_UP + '\n\nclass Plan:\n    def report(self):\n'
                   '        return {\n            "tool": "Patcher",\n        }\n',
                   PLAIN_VEN + '\n\nclass Plan:\n    def report(self):\n'
                   '        return {\n            "tool": APP_NAME,\n        }\n')
        self.assertTrue(any(p.startswith('Plan differs') for p in self.problems()))

    def test_tool_rewrite_is_not_applied_outside_the_plan_header(self):
        self.write('diff_engine.py', HEADER_UP.replace('{"outcome": 1}', '{"tool": "x",}'),
                   HEADER_VEN.replace('{"outcome": 1}', '{"tool": APP_NAME,}'))
        self.assertTrue(self.problems('diff_engine.py')[0].startswith('other differs'))

    def test_package_import_is_only_allowed_in_diff_engine(self):
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace(
            'from .paths', 'from .. import APP_NAME, __version__\nfrom .paths'))
        self.assertIn('import not in arxml_handler: from .. import APP_NAME',
                      self.problems())

    def test_undo_rewrite_is_limited_to_file_transaction(self):
        self.write('engine.py', PLAIN_UP + '\nNOTE = "Revert Last Apply"\n',
                   PLAIN_VEN + '\nNOTE = "Undo"\n')
        self.assertTrue(self.problems()[0].startswith('NOTE differs'), self.problems())

    def test_other_message_change_in_file_transaction_is_reported(self):
        self.write('file_transaction.py', UNDO_UP, UNDO_VEN.replace('Undo', 'Redo'))
        self.assertTrue(self.problems('file_transaction.py')[0].startswith('MESSAGE differs'))


class ModulesAndExitCodeTests(CheckVendoredCase):
    def setUp(self):
        super().setUp()
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)

    def test_missing_module_on_each_side_and_unlisted_vendored_module(self):
        (self.ven / 'engine.py').unlink()
        self.assertTrue(self.problems()[0].startswith('missing in CodeGen Studio'))
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)
        (self.up / 'engine.py').unlink()
        with mock.patch.object(check_vendored, 'MODULES', ('engine.py', 'other.py')):
            (self.up / 'other.py').write_text('X = 1\n')
            (self.ven / 'other.py').write_text('X = 1\n')
            self.assertEqual(self.problems(), ['missing in arxml_handler'])
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)
        (self.ven / 'extra.py').write_text('X = 1\n')
        self.assertIn('extra.py', self.drift())

    def test_exit_codes(self):
        code, out, _ = self.run_main(str(self.up))
        self.assertEqual(code, 0, out)
        self.assertIn('synced from', out)
        self.write('engine.py', PLAIN_UP, PLAIN_VEN.replace('files.append(folder)', 'pass'))
        code, out, _ = self.run_main(str(self.up))
        self.assertEqual(code, 1)
        self.assertIn('engine.py: collect differs', out)
        code, _, err = self.run_main(str(self.up / 'nope'))
        self.assertEqual(code, 2)
        self.assertIn('not a directory', err)

    def test_nul_bytes_are_unreadable_not_drift(self):
        (self.up / 'engine.py').write_bytes(b'X = 1\x00\n')
        code, _, err = self.run_main(str(self.up))
        self.assertEqual(code, 2)
        self.assertIn('NUL', err)
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)
        (self.ven / 'engine.py').write_bytes(b'X = 1\x00\n')
        self.assertEqual(self.run_main(str(self.up))[0], 2)

    def test_undecodable_file_is_unreadable(self):
        (self.up / 'engine.py').write_bytes(b'X = "\xff"\n')
        self.assertEqual(self.run_main(str(self.up))[0], 2)

    def test_folder_without_any_engine_module_is_unreadable(self):
        empty = Path(self._tmp.name) / 'empty'
        empty.mkdir()
        code, _, err = self.run_main(str(empty))
        self.assertEqual(code, 2)
        self.assertIn('none of the engine modules', err)


@unittest.skipUnless(shutil.which('git'), 'git is required')
class RefTests(CheckVendoredCase):
    def git(self, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.com',
                   GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.com')
        return subprocess.run(('git', '-C', str(self.up)) + args, check=True, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE
                              ).stdout.decode().strip()

    def setUp(self):
        super().setUp()
        self.write('engine.py', PLAIN_UP, PLAIN_VEN)
        self.git('init', '-q')
        self.git('config', 'core.autocrlf', 'false')
        self.git('add', 'engine.py')
        self.git('commit', '-q', '-m', 'upstream')

    def test_ref_ignores_uncommitted_edits(self):
        (self.up / 'engine.py').write_text(PLAIN_UP.replace('files.append', 'files.extend'))
        self.assertTrue(self.problems()[0].startswith('collect differs'))
        self.assertEqual(self.drift(ref='HEAD'), {})
        code, out, _ = self.run_main(str(self.up), '--ref', 'HEAD')
        self.assertEqual(code, 0, out)

    def test_ref_reads_the_committed_drift_not_the_clean_working_tree(self):
        (self.up / 'engine.py').write_text(PLAIN_UP.replace('files.append', 'files.extend'))
        self.git('commit', '-q', '-am', 'drift')
        (self.up / 'engine.py').write_text(PLAIN_UP)
        self.assertEqual(self.drift(), {})
        self.assertTrue(self.drift(ref='HEAD')['engine.py'][0].startswith('collect differs'))

    def test_ref_accepts_a_tree_id(self):
        tree = self.git('rev-parse', 'HEAD^{tree}')
        self.assertEqual(self.drift(ref=tree), {})

    def test_option_like_ref_is_refused(self):
        code, _, err = self.run_main(str(self.up), '--ref=--output=x')
        self.assertEqual(code, 2)
        self.assertIn('cannot start with', err)

    def test_folder_that_is_not_a_repository_is_unreadable(self):
        plain = Path(self._tmp.name) / 'plain'
        plain.mkdir()
        (plain / 'engine.py').write_text(PLAIN_UP)
        code, _, err = self.run_main(str(plain), '--ref', 'HEAD')
        self.assertEqual(code, 2)
        self.assertIn('not a git repository', err)

    def test_unknown_ref_is_unreadable(self):
        code, _, err = self.run_main(str(self.up), '--ref', 'no-such-ref')
        self.assertEqual(code, 2)
        self.assertIn('no-such-ref', err)


@unittest.skipUnless(os.environ.get('ARXML_HANDLER_DIR'),
                     'set ARXML_HANDLER_DIR (and optionally ARXML_HANDLER_REF) to run')
class AgainstCheckoutTests(unittest.TestCase):
    def test_vendored_copy_matches_the_checkout(self):
        drift = check_vendored.check(os.environ['ARXML_HANDLER_DIR'],
                                     ref=os.environ.get('ARXML_HANDLER_REF') or None)
        self.assertEqual(drift, {})


if __name__ == '__main__':
    unittest.main()
