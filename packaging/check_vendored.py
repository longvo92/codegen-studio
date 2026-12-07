"""Check that compare_tool/arxml_handler/ is still a faithful copy of arxml_handler.

arxml_handler is the source of truth for the ARXML patch engine; CodeGen Studio
vendors a copy (see AGENTS.md, "Vendored ARXML engine"). This script compares
every vendored module with the matching module of an arxml_handler checkout
after undoing the adaptations AGENTS.md allows, and exits 1 listing every
drifted or missing module.

    python packaging/check_vendored.py <path-to-arxml_handler-checkout>
    python packaging/check_vendored.py <checkout> --ref <rev-or-tree>

Without --ref the working tree of the checkout is read. With --ref the files
come from `git show <rev>:<file>`, so uncommitted edits in the checkout never
change the answer; <rev> may be a commit, a branch or the tree printed by
`git merge-tree --write-tree`.

Exit codes: 0 no drift, 1 drift, 2 the checkout, the ref or the vendored folder
cannot be read (including a checkout with none of the engine modules).
Standard library only, Python 3.8 syntax.

The allowed adaptations, applied before comparing and only where named:

* relative imports (`from .x import y` is `from x import y`);
* `from .. import APP_NAME, __version__` replaces the literal tool name and
  version in the plan header, `Plan.report` of diff_engine.py;
* the user-facing word "Undo" replaces "Revert Last Apply" (file_transaction.py);
* the report-export functions of patch_engine are not vendored (OMITTED), and
  the imports only they used may be dropped; every other upstream import must
  stay, `from __future__` imports always;
* annotations of local variables (never evaluated, they only feed mypy) may
  differ; annotations of class fields may not;
* the package `__init__.py` has no upstream counterpart.

Everything else must match: the ordered top-level statements of each module,
including whitespace inside a statement and inside multi-line strings. Line
endings, trailing spaces and blank lines between statements are ignored.
"""

import argparse
import ast
import difflib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDORED = ROOT / 'compare_tool' / 'arxml_handler'

# The upstream state the vendored copy was last synced from. Printed on every
# run so a pass or a failure always says which upstream it speaks about.
SYNCED_FROM = ('arxml_handler dev/sr-architecture-additions 4e27ad9 '
               'merged with main 0054cb3')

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
# modules where the user-facing word differs
UNDO_MODULES = {'file_transaction.py'}
# (module, class, function) of the plan header carrying tool name and version
HEADER = ('diff_engine.py', 'Plan', 'report')

_PACKAGE_IMPORT = re.compile(r'(?m)^from \.\. import APP_NAME, __version__$')
_RELATIVE_IMPORT = re.compile(r'(?m)^(\s*)from \.(\w+) import ')
_TOOL = re.compile(r'^(\s+)"tool": "[^"\n]*",$')
_VERSION = re.compile(r'^(\s+)"version": "[^"\n]*",$')


class CheckError(Exception):
    """The inputs cannot be compared (exit 2), as opposed to drift (exit 1)."""


def _newlines(text):
    if '\x00' in text:
        raise ValueError('NUL byte in source')
    return text.replace('\r\n', '\n')


def _function_lines(tree, class_name, function_name):
    """1-based inclusive line range of `class_name.function_name`, or None."""
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == function_name:
                    return item.lineno, item.end_lineno
    return None


def _rewrite_header(text):
    """Upstream's literal tool name and version become APP_NAME/__version__,
    inside the plan header function only (one line stays one line)."""
    span = _function_lines(ast.parse(text), HEADER[1], HEADER[2])
    if span is None:
        return text
    lines = text.split('\n')
    for index in range(span[0] - 1, span[1]):
        lines[index] = _TOOL.sub(r'\1"tool": APP_NAME,', lines[index])
        lines[index] = _VERSION.sub(r'\1"version": __version__,', lines[index])
    return '\n'.join(lines)


def _local_annotation_edits(tree):
    """(line, start, end) of `x: T = v` assignments inside function bodies,
    skipping nested classes, whose annotated names are fields."""
    edits = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        stack = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, ast.ClassDef):
                continue
            if (isinstance(node, ast.AnnAssign) and node.value is not None
                    and isinstance(node.target, ast.Name)
                    and node.target.end_lineno == node.annotation.lineno
                    and node.annotation.end_lineno == node.annotation.lineno):
                edits.add((node.annotation.lineno, node.target.end_col_offset,
                           node.annotation.end_col_offset))
            stack.extend(ast.iter_child_nodes(node))
    return edits


def _drop_local_annotations(text):
    """`x: T = v` inside a function becomes `x = v`: only the `: T` span is
    cut, the rest of the line (parentheses included) stays as written."""
    lines = [l.encode('utf-8') for l in text.split('\n')]
    for lineno, start, end in sorted(_local_annotation_edits(ast.parse(text)),
                                     reverse=True):
        line = lines[lineno - 1]
        lines[lineno - 1] = line[:start] + line[end:]
    return '\n'.join(l.decode('utf-8') for l in lines)


def _upstream_text(name, text):
    text = _newlines(text)
    if name == HEADER[0]:
        text = _rewrite_header(text)
    if name in UNDO_MODULES:
        text = text.replace('Revert Last Apply', 'Undo')
    return _drop_local_annotations(text)


def _vendored_text(name, text):
    text = _newlines(text)
    if name == HEADER[0]:
        text = _PACKAGE_IMPORT.sub('', text)
    text = _RELATIVE_IMPORT.sub(r'\1from \2 import ', text)
    return _drop_local_annotations(text)


def _bound_names(node):
    """(module, name, asname) triples of an import, plus the names it binds."""
    if isinstance(node, ast.Import):
        triples = [(a.name, '', a.asname or '') for a in node.names]
        bound = [(a.asname or a.name.split('.')[0]) for a in node.names]
    else:
        module = '.' * node.level + (node.module or '')
        triples = [(module, a.name, a.asname or '') for a in node.names]
        bound = [(a.asname or a.name) for a in node.names]
    return list(zip(triples, bound))


def _protected_lines(tree):
    """Lines that belong to a multi-line string literal: whitespace there is
    data and is compared exactly."""
    protected = set()
    for node in ast.walk(tree):
        is_text = ((isinstance(node, ast.Constant) and isinstance(node.value, str))
                   or isinstance(node, ast.JoinedStr))
        if is_text and node.end_lineno > node.lineno:
            protected.update(range(node.lineno, node.end_lineno + 1))
    return protected


def _used_names(tree):
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
    return used


def _exported_names(tree):
    """Names listed in a top-level `__all__ = [...]`."""
    names = set()
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == '__all__' for t in node.targets)
                and isinstance(node.value, (ast.List, ast.Tuple))):
            names.update(e.value for e in node.value.elts
                         if isinstance(e, ast.Constant) and isinstance(e.value, str))
    return names


def _parse(text):
    """(imports, exported, ordered [(key, source, used names)]) of one module.

    Imports come back as {(module, name, asname): bound name}; every other
    top-level statement keeps its own text, with the comment lines directly
    above it, in source order, plus the names it uses.
    """
    tree = ast.parse(text)
    lines = text.split('\n')
    protected = _protected_lines(tree)
    imports = {}
    blocks = []
    kinds = {}
    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.update(_bound_names(node))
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
        elif isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) for t in node.targets):
            key = ', '.join(t.id for t in node.targets)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            key = node.target.id
        else:
            kinds[type(node).__name__] = kinds.get(type(node).__name__, 0) + 1
            key = '{} #{}'.format(type(node).__name__, kinds[type(node).__name__])
        body = []
        for number in range(first, node.end_lineno + 1):
            line = lines[number - 1]
            if number in protected:
                body.append(line)
            elif line.strip():
                body.append(line.rstrip())
        blocks.append((key, '\n'.join(body), _used_names(node)))
    return imports, _exported_names(tree), blocks


def _unique(blocks):
    """[(key, source)] with repeated keys numbered, and {key: count}."""
    seen, result = {}, []
    for key, source in blocks:
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = '{} (occurrence {})'.format(key, seen[key])
        result.append((key, source))
    return result, seen


def _dropped_import_ok(triple, name, up_bound, kept_names, exported):
    """An upstream import the copy lacks is allowed only when the module omits
    functions (OMITTED), nothing kept uses the name, it is no `x as x`
    re-export and no `__all__` entry."""
    module, symbol, asname = triple
    if module == '__future__' or not OMITTED.get(name):
        return False
    if asname and asname == symbol:
        return False
    return up_bound not in kept_names and up_bound not in exported


def compare_module(name, upstream, vendored):
    """Human-readable drift lines for one module; an empty list means it matches.

    Raises ValueError for text that is not source code at all (NUL bytes).
    """
    try:
        up_imports, up_exported, up_blocks = _parse(_upstream_text(name, upstream))
    except SyntaxError as exc:
        return ['cannot parse arxml_handler module: {}'.format(exc)]
    try:
        ven_imports, _ven_exported, ven_blocks = _parse(_vendored_text(name, vendored))
    except SyntaxError as exc:
        return ['cannot parse vendored module: {}'.format(exc)]
    problems = []
    omitted = OMITTED.get(name, set())

    for triple in sorted(set(ven_imports) - set(up_imports)):
        problems.append('import not in arxml_handler: {}'.format(_describe(triple)))
    kept_names = set()
    for key, _source, names in up_blocks:
        if key not in omitted:
            kept_names |= names
    for triple in sorted(set(up_imports) - set(ven_imports)):
        if not _dropped_import_ok(triple, name, up_imports[triple], kept_names, up_exported):
            problems.append('import dropped from arxml_handler: {}'.format(_describe(triple)))

    up_blocks = [(k, src) for k, src, _names in up_blocks if k not in omitted]
    ven_blocks = [(k, src) for k, src, _names in ven_blocks]
    up_blocks, up_counts = _unique(up_blocks)
    ven_blocks, ven_counts = _unique(ven_blocks)
    for key in sorted(set(up_counts) | set(ven_counts)):
        up_n, ven_n = up_counts.get(key, 0), ven_counts.get(key, 0)
        if ven_n > max(up_n, 1):
            problems.append('defined more than once in CodeGen Studio: {} ({} vs {} in '
                            'arxml_handler)'.format(key, ven_n, up_n))
        elif up_n > max(ven_n, 1):
            problems.append('defined more than once in arxml_handler: {} ({} vs {} in '
                            'CodeGen Studio)'.format(key, up_n, ven_n))
    up_map, ven_map = dict(up_blocks), dict(ven_blocks)
    for key, source in up_blocks:
        if key not in ven_map:
            problems.append('missing in CodeGen Studio: {}'.format(key))
        elif ven_map[key] != source:
            diff = difflib.unified_diff(source.split('\n'), ven_map[key].split('\n'),
                                        'arxml_handler', 'vendored', n=1, lineterm='')
            problems.append('{} differs:\n    {}'.format(key, '\n    '.join(list(diff)[2:14])))
    for key, _source in ven_blocks:
        if key not in up_map:
            problems.append('only in CodeGen Studio: {}'.format(key))
    for key in sorted(omitted & {k for k, _ in ven_blocks}):
        problems.append('{} is vendored but listed as omitted'.format(key))
    up_order = [k for k, _ in up_blocks if k in ven_map]
    ven_order = [k for k, _ in ven_blocks if k in up_map]
    if up_order != ven_order:
        problems.append('statement order differs: arxml_handler {} vs vendored {}'.format(
            up_order, ven_order))
    return problems


def _describe(triple):
    module, name, asname = triple
    text = 'import {}'.format(module) if not name else 'from {} import {}'.format(module, name)
    return text + (' as {}'.format(asname) if asname else '')


def _read_working_tree(root, name):
    path = Path(root) / name
    return path.read_text(encoding='utf-8') if path.is_file() else None


def _git(root, *args):
    try:
        return subprocess.run(('git', '-C', str(root)) + args,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise CheckError('cannot run git: {}'.format(exc)) from exc


def _resolve_ref(root, ref):
    """The tree object id `ref` (commit, branch, tag or tree) points to."""
    if ref.startswith('-'):
        raise CheckError('{}: a revision cannot start with "-"'.format(ref))
    if _git(root, 'rev-parse', '--git-dir').returncode != 0:
        raise CheckError('{}: not a git repository'.format(root))
    done = _git(root, 'rev-parse', '--verify', '--quiet', ref + '^{tree}')
    if done.returncode != 0:
        raise CheckError('{}: not a revision or tree of {}'.format(ref, root))
    return done.stdout.decode('ascii').strip()


def _read_ref(root, tree, name):
    """File `name` of the tree object `tree`, or None when it has no such file."""
    done = _git(root, 'show', '{}:./{}'.format(tree, name))
    return done.stdout.decode('utf-8') if done.returncode == 0 else None


def check(upstream_root, vendored_root=VENDORED, ref=None):
    """{file name: [problem, ...]} for every module that drifted.

    Raises CheckError when nothing can be compared and ValueError/OSError for
    unreadable files; the caller reports those as exit code 2.
    """
    tree = _resolve_ref(upstream_root, ref) if ref else None
    upstream = {}
    for name in MODULES:
        upstream[name] = (_read_ref(upstream_root, tree, name) if ref
                          else _read_working_tree(upstream_root, name))
    if all(text is None for text in upstream.values()):
        raise CheckError('none of the engine modules found in {}{}'.format(
            upstream_root, ' at ' + ref if ref else ''))
    drift = {}
    for name in MODULES:
        ven_path = Path(vendored_root) / name
        if upstream[name] is None:
            drift[name] = ['missing in arxml_handler']
        elif not ven_path.is_file():
            drift[name] = ['missing in CodeGen Studio: {}'.format(ven_path)]
        else:
            problems = compare_module(name, upstream[name],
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
    parser.add_argument('--ref', help='read the files from this git revision or tree '
                                      'instead of the working tree')
    parser.add_argument('--vendored', default=str(VENDORED), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    for folder in (args.arxml_handler, args.vendored):
        if not Path(folder).is_dir():
            print('check_vendored: not a directory: {}'.format(folder), file=sys.stderr)
            return 2
    print('check_vendored: vendored copy synced from {}'.format(SYNCED_FROM))
    try:
        drift = check(args.arxml_handler, args.vendored, args.ref)
    except (CheckError, OSError, ValueError) as exc:
        print('check_vendored: cannot compare: {}'.format(exc), file=sys.stderr)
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
