"""compare_tool/arxml_handler/ is vendored from arxml_handler (AGENTS.md), so it
must not know the application around it. The one allowed reach outward is the
plan header's `from .. import APP_NAME, __version__`; anything else would make
the copy stop being a copy and break the drift check."""

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / 'compare_tool' / 'arxml_handler'
ALLOWED_OUTWARD = {'APP_NAME', '__version__'}
DYNAMIC_IMPORTS = {'import_module', '__import__'}


def _outward_imports(path):
    """(line, text) for each import that leaves the vendored package."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        if isinstance(node, ast.ImportFrom):
            if node.level >= 2:
                names = {a.name for a in node.names}
                if node.module is None and node.level == 2 and names <= ALLOWED_OUTWARD:
                    continue
                found.append((node.lineno, 'from {}{} import {}'.format(
                    '.' * node.level, node.module or '', ', '.join(sorted(names)))))
            elif node.level == 0 and (node.module or '').split('.')[0] in (
                    'compare_tool', 'importlib'):
                found.append((node.lineno, 'from {} import ...'.format(node.module)))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split('.')[0] in ('compare_tool', 'importlib'):
                    found.append((node.lineno, 'import ' + alias.name))
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', '')
            if name in DYNAMIC_IMPORTS:
                found.append((node.lineno, 'dynamic import via ' + name))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.split('.')[0].strip() == 'compare_tool':
                found.append((node.lineno, 'string naming compare_tool: ' + node.value))
    return found


class VendoredBoundaryTests(unittest.TestCase):
    def test_vendored_modules_import_nothing_from_compare_tool_but_the_constants(self):
        offenders = []
        files = sorted(PACKAGE.rglob('*.py'))
        self.assertTrue(files, 'no vendored modules found under {}'.format(PACKAGE))
        for path in files:
            for lineno, text in _outward_imports(path):
                offenders.append('{}:{}: {}'.format(path.relative_to(PACKAGE.parent.parent),
                                                    lineno, text))
        self.assertEqual(offenders, [], 'vendored ARXML engine reaches into compare_tool; '
                         'only `from .. import APP_NAME, __version__` is allowed')

    def test_the_boundary_check_flags_each_way_out(self):
        import tempfile
        cases = {
            'from .. import fix_suggestions': 1,
            'from ..config import load': 1,
            'from compare_tool import report': 1,
            'from compare_tool.report import x': 1,
            'import compare_tool.report': 1,
            'from .. import APP_NAME, __version__': 0,
            'from .. import APP_NAME, report': 1,
            'from .paths import is_within': 0,
            'import os': 0,
            'import importlib': 1,
            'from importlib import import_module': 1,
            'import importlib; importlib.import_module("x")': 2,
            'mod = __import__("x")': 1,
            'name = "compare_tool.report"': 1,
            'name = "compare_tool"': 1,
            'name = "compare_tooling"': 0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            for source, expected in cases.items():
                path = Path(tmp) / 'm.py'
                path.write_text(source + '\n', encoding='utf-8')
                self.assertEqual(len(_outward_imports(path)), expected, source)


if __name__ == '__main__':
    unittest.main()
