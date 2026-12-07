"""Check that compare_tool/arxml_handler/ is still a faithful copy of arxml_handler.

arxml_handler is the source of truth for the ARXML patch engine; CodeGen Studio
vendors a copy (see AGENTS.md, "Vendored ARXML engine"). This script compares
every vendored module with the matching module of an arxml_handler checkout
after undoing the adaptations AGENTS.md allows, and exits 1 listing every
drifted or missing module.

    python packaging/check_vendored.py <path-to-arxml_handler-checkout>

Exit codes: 0 no drift, 1 drift, 2 the checkout or the vendored folder cannot
be read. Standard library only, Python 3.8 syntax.

The allowed adaptations, applied before comparing:

* relative imports (`from .x import y` is `from x import y`); the set of
  top-level imports must be a subset of upstream's (an omitted function may
  leave an import unused), and their order is not compared;
* `from .. import APP_NAME, __version__` replaces the literal tool name and
  version in the plan header (diff_engine.py);
* the user-facing word "Undo" replaces "Revert Last Apply";
* patch_engine.apply_patch is split into prepare_patch (plan to validated
  output, no write) and a thin apply_patch that commits;
* the report-export functions of patch_engine are not vendored (OMITTED);
* annotations of local variables (never evaluated) may differ, which is what
  keeps mypy quiet in CodeGen Studio;
* the package `__init__.py` has no upstream counterpart.

Everything else, including whitespace inside a statement, must match; line
endings, blank lines and trailing spaces are ignored.
"""

import argparse
import ast
import difflib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDORED = ROOT / 'compare_tool' / 'arxml_handler'

# upstream module -> same file name in the vendored package
MODULES = (
    'architecture.py', 'arxml_parser.py', 'diff_engine.py',
    'file_transaction.py', 'patch_engine.py', 'paths.py',
    'schema_profile.py', 'validator.py',
)
PACKAGE_ONLY = {'__init__.py'}

# top-level definitions CodeGen Studio does not vendor (it has no report export)
OMITTED = {
    'patch_engine.py': {'report_text', '_write_reports', '_report_path',
                        '_publish', 'save_report'},
}
# top-level definitions only the vendored copy has
ADDED = {'patch_engine.py': {'prepare_patch'}}

_APPLY_HEAD = 'def apply_patch(plan: Plan, xsd: str | Path | None = None) -> PatchResult:'
_PREPARE_HEAD = ('def prepare_patch(plan: Plan, xsd: str | Path | None = None)'
                 ' -> tuple[Dataset, set[Path], dict]:\n'
                 '    """Build and validate the exact output without modifying either input."""\n')
_PREPARE_TAIL = ('    return serialized, changed, report\n\n\n' + _APPLY_HEAD + '\n'
                 '    serialized, changed, report = prepare_patch(plan, xsd)\n')


def _lines(text):
    return [l.rstrip() for l in text.replace('\r\n', '\n').split('\n')]


def _drop_local_annotations(text):
    """`x: T = v` inside a function becomes `x = v`: local annotations are
    never evaluated, they only feed the type checker."""
    tree = ast.parse(text)
    lines = [l.encode('utf-8') for l in text.split('\n')]
    edits = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.AnnAssign) and node.value is not None
                    and isinstance(node.target, ast.Name)
                    and node.target.end_lineno == node.value.lineno):
                edits.append((node.value.lineno, node.target.end_col_offset,
                              node.value.col_offset))
    for lineno, start, end in sorted(set(edits), reverse=True):
        line = lines[lineno - 1]
        lines[lineno - 1] = line[:start] + b' = ' + line[end:]
    return '\n'.join(l.decode('utf-8') for l in lines)


def _imports(tree):
    """Top-level imports as (module, name) pairs; `import x` is (x, '')."""
    found = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            found.update((a.name, '') for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = '.' * node.level + (node.module or '')
            found.update((module, a.name) for a in node.names)
    return found


def _blocks(text):
    """(imports, [(key, source)]) for the top-level statements of `text`.

    Imports are returned as a set so their order does not matter; every other
    statement keeps its own text, with the comment lines directly above it.
    """
    tree = ast.parse(text)
    lines = text.split('\n')
    blocks = []
    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        first = min([node.lineno] + [d.lineno for d in getattr(node, 'decorator_list', [])])
        previous_end = tree.body[index - 1].end_lineno if index else 0
        while first - 2 >= previous_end and lines[first - 2].lstrip().startswith('#'):
            first -= 1
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            key = node.name
        elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
              and isinstance(node.value.value, str)):
            key = '__doc__'
        else:
            key = '{}@{}'.format(type(node).__name__, lines[node.lineno - 1].strip())
        body = [l for l in lines[first - 1:node.end_lineno] if l.strip()]
        blocks.append((key, '\n'.join(body)))
    return _imports(tree), blocks


def _upstream_text(text):
    text = '\n'.join(_lines(text))
    text = re.sub(r'(?m)^(\s+)"tool": "[^"\n]*",$', r'\1"tool": APP_NAME,', text)
    text = re.sub(r'(?m)^(\s+)"version": "[^"\n]*",$', r'\1"version": __version__,', text)
    return text.replace('Revert Last Apply', 'Undo')


def _merge_prepare(text):
    """Undo the prepare_patch split: its head becomes apply_patch's head and
    the thin wrapper disappears."""
    if _PREPARE_HEAD.split('\n')[0] not in text or _PREPARE_TAIL not in text:
        return text
    text = text.replace(_PREPARE_TAIL, '')
    return text.replace(_PREPARE_HEAD, _APPLY_HEAD + '\n')


def normalise(upstream, vendored):
    """Both sources in comparable form: (imports, blocks) each."""
    up = _drop_local_annotations(_upstream_text(upstream))
    ven = '\n'.join(_lines(vendored))
    ven = re.sub(r'(?m)^from \.\. import APP_NAME, __version__$', '', ven)
    ven = _merge_prepare(ven)
    ven = _drop_local_annotations(ven)
    ven = re.sub(r'(?m)^(\s*)from \.(\w+) import ', r'\1from \2 import ', ven)
    return _blocks(up), _blocks(ven)


def compare_module(name, upstream, vendored):
    """Human-readable drift lines for one module; an empty list means it matches."""
    try:
        (up_imports, up_blocks), (ven_imports, ven_blocks) = normalise(upstream, vendored)
    except SyntaxError as exc:
        return ['cannot parse: {}'.format(exc)]
    problems = []
    extra = ven_imports - up_imports
    for module, symbol in sorted(extra):
        problems.append('import not in arxml_handler: from {} import {}'.format(module, symbol))
    omitted, added = OMITTED.get(name, set()), ADDED.get(name, set())
    up_map = dict(up_blocks)
    ven_map = dict(ven_blocks)
    for key, source in up_blocks:
        if key in omitted:
            continue
        if key not in ven_map:
            problems.append('missing in CodeGen Studio: {}'.format(key))
        elif ven_map[key] != source:
            diff = difflib.unified_diff(source.split('\n'), ven_map[key].split('\n'),
                                        'arxml_handler', 'vendored', n=1, lineterm='')
            problems.append('{} differs:\n    {}'.format(
                key, '\n    '.join(list(diff)[2:14])))
    for key, _source in ven_blocks:
        if key not in up_map and key not in added:
            problems.append('only in CodeGen Studio: {}'.format(key))
    for key in sorted(omitted & set(ven_map)):
        problems.append('{} is vendored but listed as omitted'.format(key))
    return problems


def check(upstream_root, vendored_root=VENDORED):
    """{file name: [problem, ...]} for every module that drifted."""
    drift = {}
    for name in MODULES:
        up_path, ven_path = Path(upstream_root) / name, Path(vendored_root) / name
        if not up_path.is_file():
            drift[name] = ['missing in arxml_handler: {}'.format(up_path)]
        elif not ven_path.is_file():
            drift[name] = ['missing in CodeGen Studio: {}'.format(ven_path)]
        else:
            problems = compare_module(name, up_path.read_text(encoding='utf-8'),
                                      ven_path.read_text(encoding='utf-8'))
            if problems:
                drift[name] = problems
    known = set(MODULES) | PACKAGE_ONLY
    for path in sorted(Path(vendored_root).glob('*.py')):
        if path.name not in known:
            drift[path.name] = ['vendored module not listed in check_vendored.MODULES']
    return drift


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('arxml_handler', help='path to an arxml_handler checkout')
    parser.add_argument('--vendored', default=str(VENDORED), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not Path(args.arxml_handler).is_dir() or not Path(args.vendored).is_dir():
        print('check_vendored: not a directory: {}'.format(
            args.arxml_handler if not Path(args.arxml_handler).is_dir() else args.vendored),
            file=sys.stderr)
        return 2
    try:
        drift = check(args.arxml_handler, args.vendored)
    except (OSError, UnicodeDecodeError) as exc:
        print('check_vendored: cannot read files: {}'.format(exc), file=sys.stderr)
        return 2
    if not drift:
        print('check_vendored: {} modules match arxml_handler'.format(len(MODULES)))
        return 0
    print('check_vendored: {} module(s) drifted from arxml_handler:'.format(len(drift)))
    for name in sorted(drift):
        for problem in drift[name]:
            print('  {}: {}'.format(name, problem))
    return 1


if __name__ == '__main__':
    sys.exit(main())
