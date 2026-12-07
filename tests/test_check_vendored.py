"""packaging/check_vendored.py: the vendored ARXML engine against arxml_handler.

Every allowed adaptation must pass, and every other difference must be reported
by module and definition; the script runs in CI-less hands, so what it prints
is the interface.
"""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    'check_vendored',
    Path(__file__).resolve().parent.parent / 'packaging' / 'check_vendored.py')
check_vendored = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_vendored)

UPSTREAM = '''"""Plan things."""

from __future__ import annotations

from pathlib import Path

from paths import is_within


def report(outcome: str) -> dict:
    return {
        "tool": "AUTOSAR S/R Incremental Patcher",
        "version": "0.1.0",
        "outcome": outcome,
    }


def locked() -> str:
    return "use Revert Last Apply first"


def collect(folder: Path) -> list:
    files: list[Path] = []
    if is_within(folder, folder):
        files.append(folder)
    return files
'''

VENDORED = '''"""Plan things."""

from __future__ import annotations

from pathlib import Path

from .. import APP_NAME, __version__
from .paths import is_within


def report(outcome: str) -> dict:
    return {
        "tool": APP_NAME,
        "version": __version__,
        "outcome": outcome,
    }


def locked() -> str:
    return "use Undo first"


def collect(folder: Path) -> list:
    files = []
    if is_within(folder, folder):
        files.append(folder)
    return files
'''

APPLY_UPSTREAM = '''from pathlib import Path


def apply_patch(plan: Plan, xsd: str | Path | None = None) -> PatchResult:
    check(plan)
    serialized, changed, report = build(plan, xsd)
    return commit_changes(plan, serialized, changed, report)
'''

APPLY_VENDORED = '''from pathlib import Path


def prepare_patch(plan: Plan, xsd: str | Path | None = None) -> tuple[Dataset, set[Path], dict]:
    """Build and validate the exact output without modifying either input."""
    check(plan)
    serialized, changed, report = build(plan, xsd)
    return serialized, changed, report


def apply_patch(plan: Plan, xsd: str | Path | None = None) -> PatchResult:
    serialized, changed, report = prepare_patch(plan, xsd)
    return commit_changes(plan, serialized, changed, report)
'''


class CheckVendoredTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.up, self.ven = root / 'upstream', root / 'vendored'
        self.up.mkdir()
        self.ven.mkdir()
        (self.ven / '__init__.py').write_text('"""Package."""\n')
        patcher = mock.patch.object(check_vendored, 'MODULES', ('engine.py',))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write('engine.py', UPSTREAM, VENDORED)

    def write(self, name, upstream, vendored, newline='\n'):
        (self.up / name).write_bytes(upstream.replace('\n', newline).encode('utf-8'))
        (self.ven / name).write_bytes(vendored.replace('\n', newline).encode('utf-8'))

    def drift(self):
        return check_vendored.check(self.up, self.ven)

    def test_allowed_adaptations_pass(self):
        self.assertEqual(self.drift(), {})

    def test_line_endings_and_blank_lines_are_ignored(self):
        self.write('engine.py', UPSTREAM, VENDORED.replace('\n\n\n', '\n\n'))
        (self.ven / 'engine.py').write_bytes(
            (self.ven / 'engine.py').read_bytes().replace(b'\n', b'\r\n'))
        self.assertEqual(self.drift(), {})

    def test_body_change_is_reported_by_definition(self):
        self.write('engine.py', UPSTREAM, VENDORED.replace('files.append(folder)', 'pass'))
        problems = self.drift()['engine.py']
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith('collect differs'), problems)
        self.assertIn('files.append(folder)', problems[0])

    def test_changed_literal_in_non_adapted_text_is_reported(self):
        self.write('engine.py', UPSTREAM, VENDORED.replace('"outcome"', '"result"'))
        self.assertTrue(self.drift()['engine.py'][0].startswith('report differs'))

    def test_changed_message_other_than_undo_is_reported(self):
        self.write('engine.py', UPSTREAM, VENDORED.replace('use Undo first', 'use Redo first'))
        self.assertTrue(self.drift()['engine.py'][0].startswith('locked differs'))

    def test_local_annotation_only_is_allowed_but_not_a_changed_value(self):
        self.write('engine.py', UPSTREAM, VENDORED.replace('files = []', 'files: list = [1]'))
        self.assertTrue(self.drift()['engine.py'][0].startswith('collect differs'))

    def test_missing_and_extra_definitions(self):
        self.write('engine.py', UPSTREAM, VENDORED.replace('def locked', 'def locked_now'))
        problems = self.drift()['engine.py']
        self.assertIn('missing in CodeGen Studio: locked', problems)
        self.assertIn('only in CodeGen Studio: locked_now', problems)

    def test_omitted_function_may_be_absent_but_not_present(self):
        extra = '\n\ndef report_text(report: dict) -> str:\n    return str(report)\n'
        with mock.patch.object(check_vendored, 'OMITTED', {'engine.py': {'report_text'}}):
            self.write('engine.py', UPSTREAM + extra, VENDORED)
            self.assertEqual(self.drift(), {})
            self.write('engine.py', UPSTREAM + extra, VENDORED + extra)
            self.assertIn('report_text is vendored but listed as omitted',
                          self.drift()['engine.py'])
        self.write('engine.py', UPSTREAM + extra, VENDORED)
        self.assertIn('missing in CodeGen Studio: report_text', self.drift()['engine.py'])

    def test_extra_top_level_import_is_reported(self):
        self.write('engine.py', UPSTREAM,
                   VENDORED.replace('from pathlib import Path\n',
                                    'from pathlib import Path\nimport json\n'))
        self.assertIn('import not in arxml_handler: from json import ',
                      self.drift()['engine.py'])

    def test_unused_import_may_be_dropped(self):
        self.write('engine.py', UPSTREAM.replace('from pathlib import Path\n',
                                                 'from pathlib import Path\nimport json\n'),
                   VENDORED)
        self.assertEqual(self.drift(), {})

    def test_prepare_patch_split_is_allowed_and_checked(self):
        (self.up / 'engine.py').unlink()
        (self.ven / 'engine.py').unlink()
        with mock.patch.object(check_vendored, 'MODULES', ('patch_engine.py',)):
            self.write('patch_engine.py', APPLY_UPSTREAM, APPLY_VENDORED)
            self.assertEqual(self.drift(), {})
            self.write('patch_engine.py', APPLY_UPSTREAM,
                       APPLY_VENDORED.replace('check(plan)', 'recheck(plan)'))
            self.assertTrue(self.drift()['patch_engine.py'][0].startswith('apply_patch differs'))

    def test_missing_module_each_side_and_unlisted_vendored_module(self):
        (self.ven / 'engine.py').unlink()
        self.assertTrue(self.drift()['engine.py'][0].startswith('missing in CodeGen Studio'))
        self.write('engine.py', UPSTREAM, VENDORED)
        (self.up / 'engine.py').unlink()
        self.assertTrue(self.drift()['engine.py'][0].startswith('missing in arxml_handler'))
        self.write('engine.py', UPSTREAM, VENDORED)
        (self.ven / 'extra.py').write_text('X = 1\n')
        self.assertIn('extra.py', self.drift())

    def test_syntax_error_is_reported_not_swallowed(self):
        self.write('engine.py', UPSTREAM, VENDORED + '\ndef broken(:\n')
        self.assertTrue(self.drift()['engine.py'][0].startswith('cannot parse'))

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check_vendored.main(list(args) + ['--vendored', str(self.ven)])
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes(self):
        code, out, _ = self.run_main(str(self.up))
        self.assertEqual(code, 0, out)
        self.write('engine.py', UPSTREAM, VENDORED.replace('files.append(folder)', 'pass'))
        code, out, _ = self.run_main(str(self.up))
        self.assertEqual(code, 1)
        self.assertIn('engine.py: collect differs', out)
        code, _, err = self.run_main(str(self.up / 'nope'))
        self.assertEqual(code, 2)
        self.assertIn('not a directory', err)


@unittest.skipUnless(os.environ.get('ARXML_HANDLER_DIR'),
                     'set ARXML_HANDLER_DIR to an arxml_handler checkout to run')
class AgainstCheckoutTests(unittest.TestCase):
    def test_vendored_copy_matches_the_checkout(self):
        self.assertEqual(check_vendored.check(os.environ['ARXML_HANDLER_DIR']), {})


if __name__ == '__main__':
    unittest.main()
