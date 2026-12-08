"""CLI entry point.

Usage:
    python -m compare_tool <old_dir> <new_dir> [--report out.html] [--arxml-only]
    python -m compare_tool [--theme light]     # side-by-side viewer

Either folder argument may be a ``.zip`` (an Azure DevOps build artifact, say):
it is unpacked read-only into a temp directory and compared as if it had always
been a folder, then the temp directory is removed on exit.
"""

import argparse
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

from . import (APP_NAME, __version__, consistency, scanner, serialize, sources, theme,
               userrules, zipsource)
from .diff_engine import RULES
from .fileio import write_text_atomic
from .fix_suggestions import AutoFixError, apply_auto_fix, changed_files, plan_auto_fix
from .report import consistency_advisories, write_report
from .scanner import scan, summarize
from .textreport import current_consistency_lines, diagnostic_lines, summary_lines


class ReportWriteError(Exception):
    """The report path could not be written, so this run left no record.

    Carries the scan it could not write (``results`` / ``counts``, None when
    the failure came before the scan) so the caller can still print what was
    found instead of throwing the whole run away.
    """

    def __init__(self, message, results=None, counts=None):
        super().__init__(message)
        self.results = results
        self.counts = counts


def _write_hint(out, err):
    """Why a report path could not be written, in the reviewer's terms rather
    than as a traceback: the two everyday causes are a folder that does not
    exist and a report still open in a browser holding the file."""
    reason = err.strerror or str(err)
    if not out.parent.is_dir():
        reason += ' -- the folder {} does not exist'.format(out.parent)
    elif isinstance(err, PermissionError):
        reason += ' -- the file may be open in a browser or editor, or read-only'
    return '{}: {}'.format(out, reason)


def default_report_name(arxml_only):
    return 'arxml_update.html' if arxml_only else 'compare_report.html'


def run_compare(old_root, new_root, out, arxml_only=False, exclude=(),
                progress=None, theme_name=theme.DEFAULT,
                old_label=None, new_label=None, max_diff_lines=0, user_rules=(),
                diagnostics=None, workers=1, scan_diagnostics=None):
    """Scan two trees and optionally write the HTML report.

    ``out=None`` returns the raw scan without touching any report file.

    ``old_label`` / ``new_label`` name the two sides in the report header when
    their folder names do not (``--baseline-name`` / ``--current-name``).

    ``workers`` and ``scan_diagnostics`` go to :func:`scan` (a caller that
    wants worker processes passes ``scanner.configured_workers()``; the scan's
    pool outcome is appended to ``scan_diagnostics``). ``diagnostics`` collects
    the report's render errors.

    Returns (results, counts). Raises :class:`ReportWriteError` when a requested
    report could not be written -- that failure must not look like success."""
    out = Path(out) if out is not None else None
    # delete a leftover report from an earlier run BEFORE scanning: if this
    # run dies, a stale report must not pass for this run's result
    try:
        if out is not None and out.exists():
            out.unlink()
    # `from None` here and below: _write_hint already folds the OSError into a
    # sentence, and the caller prints that sentence and exits 2 -- the chained
    # cause would only add a traceback to an error that is handled
    except OSError as e:
        raise ReportWriteError(_write_hint(out, e)) from None
    include = tuple('*' + ext for ext, rs in RULES.items()
                    if rs in ('arxml', 'a2l')) if arxml_only else ()
    results = scan(old_root, new_root, progress=progress, exclude=exclude,
                   include=include, user_rules=user_rules, workers=workers,
                   diagnostics=scan_diagnostics)
    counts = summarize(results)
    if out is None:
        return results, counts
    # the arxml-only report is ALWAYS written: "no changes" must be an explicit
    # statement, never a silently absent file (indistinguishable from a run
    # that died)
    try:
        problems = write_report(results, old_root, new_root, out,
                                arxml_only=arxml_only,
                                theme_name=theme_name, old_label=old_label,
                                new_label=new_label, max_diff_lines=max_diff_lines)
    except OSError as e:
        raise ReportWriteError(_write_hint(out, e), results, counts) from None
    if diagnostics is not None:
        diagnostics.extend(problems)
    return results, counts


def _parser():
    ap = argparse.ArgumentParser(
        prog='compare_tool',
        description='Compare two AUTOSAR codegen folders, filtering MATLAB noise '
                    '(comments, 1-1 renames, UUIDs, timestamps, whitespace). '
                    'With both folders given it writes a self-contained HTML '
                    'report (or a terminal summary with --no-report); without '
                    'them it opens the side-by-side viewer.')
    ap.add_argument('--version', action='version',
                    version='%(prog)s {}'.format(__version__))
    ap.add_argument('old_dir', nargs='?', default=None,
                    help='previous codegen output folder')
    ap.add_argument('new_dir', nargs='?', default=None,
                    help='new codegen output folder')
    inputs = ap.add_argument_group('inputs', 'folders, ZIPs or Git revisions to compare')
    compare = ap.add_argument_group('comparison')
    output = ap.add_argument_group('reports and machine output')
    check = ap.add_argument_group('CURRENT consistency check (Code Check)')
    settings = ap.add_argument_group('portable settings')
    inputs.add_argument('--qt', '--viewer', dest='qt', action='store_true',
                    help='open the side-by-side compare viewer (PySide6): a '
                         'folder tree with a two-pane BASELINE/CURRENT diff. '
                         'This is also what runs when no folders are given, so '
                         'the flag is only needed to view folders passed on the '
                         'command line instead of comparing them in the terminal')
    reports = output.add_mutually_exclusive_group()
    reports.add_argument('--report', metavar='OUT.html', default=None,
                    help='HTML report output path (default: compare_report.html, '
                         'or arxml_update.html with --arxml-only)')
    reports.add_argument('--no-report', action='store_true',
                         help='terminal summary and diagnostics only: show the '
                              'model Overview, AUTOSAR/A2L changes, effective '
                              'settings, hunk-kind totals and one summary per '
                              'non-identical file, without source diffs or an '
                              'HTML report. Requires both input paths; existing '
                              'reports are left untouched')
    compare.add_argument('--arxml-only', action='store_true',
                    help='compare only ARXML/XML and A2L files and write a '
                         'compact "what changed in the AUTOSAR model and '
                         'calibration surface" report instead of the full '
                         'diff report; unless --no-report is used, the report '
                         'is ALWAYS written -- when '
                         'nothing real changed it states "no changes" '
                         'explicitly per file type')
    # A pipeline stages the baseline into a fixed scratch directory, so the
    # header ends up naming the mechanism (`cg_temp`) instead of what was
    # compared. The folder path stays in the tooltip either way -- these rename
    # a side in the report, they never stand in for one.
    inputs.add_argument('--baseline-name', metavar='NAME', default=None,
                    help='name the BASELINE side in the report header instead '
                         'of using its folder name -- for a pipeline that '
                         'stages the previous codegen into a scratch directory, '
                         'where the folder name says nothing. Example: '
                         '--baseline-name "build 4821"')
    inputs.add_argument('--current-name', metavar='NAME', default=None,
                    help='same for the CURRENT side')
    inputs.add_argument('--baseline-rev', metavar='REV', default=None,
                    help='read old_dir from this Git revision (SHA, branch, tag or '
                         'expression such as HEAD~1) instead of the working tree. '
                         'old_dir must name a folder inside a Git repository; the '
                         'snapshot is exported read-only with git archive. '
                         'Example: out/gen out/gen --baseline-rev HEAD~1')
    inputs.add_argument('--current-rev', metavar='REV', default=None,
                    help='same for new_dir; without it CURRENT is the folder on disk')
    output.add_argument('--theme', choices=theme.THEMES, default=None,
                    help='initial viewer or HTML theme. Viewer uses its saved theme '
                         'or light if unset; CLI HTML defaults to dark. Change the '
                         'viewer theme in Settings, or switch it in the HTML report.')
    settings.add_argument('--config', metavar='SETTINGS.yaml', help='load portable application settings')
    settings.add_argument('--export-config', metavar='OUT.yaml', help='write resolved settings and exit')
    settings.add_argument('--clear-exclude', action='store_true', help='clear configured file exclusions')
    for name in ('arxml-only', 'check-consistency'):
        settings.add_argument('--no-' + name, dest=name.replace('-', '_'), action='store_false', default=None,
                        help='disable configured ' + name)
    compare.add_argument('--exclude', metavar='PATTERN', action='append',
                    help='skip files matching this glob (relative path or bare '
                         'file name); repeatable. Example: --exclude compare_report.html')
    compare.add_argument('--rules', metavar='RULES.json', default=None,
                    help='extra noise rules as a JSON file, applied ON TOP of the '
                         'built-in Embedded Coder rules (never replacing them) and '
                         'of the rules in --config. Rules are grouped by file '
                         'format: {"version": 2, "file_formats": [{"name", "masks" '
                         '(file-name globs), "rules": [...]}]}; a rule has a "type": '
                         '"replace" ("pattern", optional "replacement"), "line" '
                         '("pattern") or "block" ("start", "end" markers). The older '
                         'list of {"name", "pattern", "extensions"} rules still '
                         'loads. A rule that cannot compile or matches the empty '
                         'string is skipped with a warning; per file, a rule that '
                         'would change the line count, rewrite or ignore most of a '
                         'file, or whose block markers do not pair up is not '
                         'applied and the file gets a note. A rule still hides '
                         'whatever it matches, so keep patterns narrow. Applies to '
                         'both the report and the viewer')
    check.add_argument('--check-consistency', action='store_true',
                    help='enable the CLI-only CURRENT-tree RTE/ARXML '
                         'consistency check; disabled by default and not '
                         'included in the viewer or HTML report')
    check.add_argument('--auto-fix', action='store_true',
                       help='with --check-current on a folder: fix every codegen error by adding the '
                            'validated declarations from the generated ARXML to CURRENT, then check '
                            'again. All or nothing: when any codegen error cannot be fixed, nothing '
                            'is written and the reasons are printed. Rule violations are never '
                            'changed. No undo: keep CURRENT under version control')
    check.add_argument('--check-current', metavar='PATH', default=None,
                    help='check one CURRENT folder or ZIP without a baseline, '
                         'diff or HTML')
    check.add_argument('--consistency-config', metavar='CONFIG.yaml', default=None,
                    help='settings for --check-consistency: NVM/DEM packages, '
                         'forbidden functions/RTE prefixes, port and Rte_Call ignore regexes, and per-rule '
                         'fail/warn/skip/off severities. Uses a small YAML '
                         'subset, or JSON with scoped exceptions and function '
                         'mappings; also accepted with --check-current')
    check.add_argument('--ignore-access-port-regex', metavar='REGEX', default=None,
                    help='CLI-only extra regex for RTE Port/DataElement names '
                         'that the current-tree consistency check should skip; '
                         'OR-ed with patterns from --consistency-config')
    output.add_argument('--json', metavar='OUT.json', default=None,
                    help='also write the full scan as schema-versioned JSON for '
                         'a pipeline to read -- per-file verdict, hunks, renames, '
                         'AUTOSAR extras, the run summary, effective settings, '
                         'the consistency advisories and the exit code; with '
                         '--check-consistency or --check-current also the '
                         'CURRENT findings, coverage and exceptions')
    output.add_argument('--sarif', metavar='OUT.sarif', default=None,
                    help='also write a SARIF 2.1.0 log of the files that need '
                         'action (modified / added / deleted / error), plus '
                         'CURRENT findings (current/<RULE>) and unchecked items '
                         'when a consistency check ran, so GitHub or Azure DevOps '
                         'code scanning can annotate them inline')
    output.add_argument('--max-diff-lines', metavar='N', type=int,
                    help='cap the diff embedded PER FILE in the HTML report at '
                         'about N lines (0 = no cap, the default). A regenerate '
                         'that touched a whole tree can otherwise render one '
                         'file into hundreds of MB and hang the browser opening '
                         'the mailed report. A capped file keeps its verdict, '
                         'its counts and the exit code -- the cut is loud in the '
                         'report and points at the viewer for the full diff')
    ap.set_defaults(arxml_only=None, check_consistency=None)
    return ap


def _wants_viewer(args):
    """The viewer is the default front end: the terminal compare runs only
    when both folders are named. --no-report keeps the console even for usage
    errors, so a missing input or conflicting viewer flag can be reported."""
    return not args.check_current and not args.no_report and bool(
        args.qt or not (args.old_dir and args.new_dir))


def viewer_requested(argv):
    """Whether this argv opens the viewer, decided WITHOUT running the compare.

    The frozen entry point calls it to hide the console window before Qt comes
    up, so that decision and :func:`main`'s use exactly one rule.
    """
    argv = list(argv)
    if any(a in ('-h', '--help', '--export-config') for a in argv):
        return False  # help and export need a visible console
    try:
        args = _parser().parse_args(argv)
        if (args.check_current or args.check_consistency or args.consistency_config or
                args.auto_fix or args.ignore_access_port_regex):
            return False  # CLI-only option: keep usage errors visible too
        return _wants_viewer(args)
    except SystemExit:
        return False  # bad usage: keep the console, argparse prints there


def _scratch(box):
    """The run's scratch folder for unpacked ZIPs and Git snapshots, created
    on first use and boxed so ``main`` can remove it however the run ends."""
    if box[0] is None:
        box[0] = tempfile.mkdtemp(prefix='codegen-compare-src-')
    return box[0]


def _cli_folder_or_zip(ap, arg, zip_temp):
    """A folder argument that may be a ``.zip``. Returns ``(root, label)``.

    A zip is unpacked read-only into the scratch folder and labelled by its
    file name -- the temp path names nothing a reviewer would recognise. A zip
    that cannot be read is loud and fatal, never a silent empty folder.
    """
    p = Path(arg)
    if not zipsource.is_zip(p):
        return p, None
    spec = sources.SourceSpec(sources.ZIP, str(p))
    try:
        return sources.resolve(spec, _scratch(zip_temp)).root, p.name
    except sources.SourceError as e:
        ap.error('cannot use {} as a compare source: {}'.format(arg, e.reason))


def _cli_git(ap, arg, rev, temp_box, side):
    """``old_dir``/``new_dir`` read from a Git revision. Returns
    ``(root, label)``; every Git or path failure is a usage error (exit 2),
    never an empty tree."""
    spec = sources.SourceSpec(sources.GIT, arg, rev)
    try:
        resolved = sources.resolve(spec, _scratch(temp_box))
    except sources.SourceError as e:
        ap.error('cannot read {} {} at {}: {}'.format(side, arg, rev, e.reason))
    return resolved.root, '{} @ {} ({})'.format(Path(arg).as_posix(), rev, resolved.commit.sha[:12])


def _viewer_path(ap, arg):
    """A viewer argument as a path string: an existing folder or a readable
    ZIP (the window unpacks it). ``None`` (no folder given) passes through."""
    if not arg:
        return arg
    if not (Path(arg).is_dir() or zipsource.is_zip(arg)):
        ap.error('{} is not a folder or a readable ZIP'.format(arg))
    return str(arg)


def main(argv=None):
    """Run the tool and return its exit code (0 clean, 1 real changes, 2
    incomplete or error).

    A terminal run that is interrupted (Ctrl+C) or hits an unexpected
    exception returns 2, never the interpreter's default 1: exit 1 means "real
    changes found", so a CI gate could not tell a crashed compare from a
    finished one. ``SystemExit`` (usage errors, ``--help``) passes through. The
    viewer keeps its own crash handling and is not wrapped.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = _parser()
    args = ap.parse_args(argv)
    if _wants_viewer(args) and not args.export_config:
        return _main(ap, args, argv)
    try:
        return _main(ap, args, argv)
    except KeyboardInterrupt:
        print('!! interrupted: compare incomplete', file=sys.stderr)
        return 2
    except Exception:
        traceback.print_exc()
        print('!! crashed: compare incomplete', file=sys.stderr)
        return 2


def _main(ap, args, argv):
    if args.clear_exclude:
        args.exclude = []
    from . import config as app_config
    try:
        settings = app_config.load(args.config) if args.config else None
        if settings is not None or args.export_config:
            settings = settings or app_config.defaults()
            compare = settings['compare']
            explicit = set(arg.split('=', 1)[0] for arg in argv if arg.startswith('--'))
            viewer_mode = _wants_viewer(args)
            current_mode = bool(args.check_current)
            for key in ('arxml_only', 'check_consistency'):
                if getattr(args, key) is not None:
                    compare[key] = getattr(args, key)
                elif not current_mode and not (viewer_mode and key == 'check_consistency'):
                    setattr(args, key, compare[key])
            scope = settings['code_check'] if current_mode else compare
            if args.exclude is None:
                args.exclude = list(scope['exclude'])
            else:
                scope['exclude'] = list(args.exclude)
            if args.check_current:
                if args.ignore_access_port_regex is None:
                    args.ignore_access_port_regex = settings['code_check']['ignore_regex'] or None
            if args.theme is None:
                args.theme = settings['appearance']['theme'] if viewer_mode else settings['report']['theme']
            elif viewer_mode:
                settings['appearance']['theme'] = args.theme
            else:
                settings['report']['theme'] = args.theme
            if args.max_diff_lines is not None:
                settings['report']['max_diff_lines'] = args.max_diff_lines
            elif not current_mode:
                args.max_diff_lines = settings['report']['max_diff_lines']
            if args.consistency_config:
                settings['code_check']['policy'] = consistency.load_checker_config(Path(args.consistency_config))
            if args.ignore_access_port_regex is not None:
                settings['code_check']['ignore_regex'] = args.ignore_access_port_regex
            if '--no-report' not in explicit and '--report' not in explicit and not viewer_mode and not current_mode:
                args.no_report = not settings['report']['enabled']
            elif '--no-report' in explicit:
                settings['report']['enabled'] = False
            elif '--report' in explicit:
                settings['report']['enabled'] = True
            if args.export_config:
                if args.rules:
                    compare['file_formats'] = _merged_formats(ap, args, settings)
                app_config.save(args.export_config, settings)
                return 0
        args._app_config = settings
    except (OSError, UnicodeError, ValueError) as exc:
        ap.error('application config is invalid: {}'.format(exc))
    if args.max_diff_lines is None:
        args.max_diff_lines = 0
    if args.auto_fix and not args.check_current:
        ap.error('--auto-fix requires --check-current')
    if not _wants_viewer(args):
        if args.exclude is None:
            args.exclude = []
        args.arxml_only = bool(args.arxml_only)
        print('{} {}'.format(APP_NAME, __version__))
    # boxed so _cli_folder_or_zip can create the extraction dir lazily; removed in
    # the finally whichever way this run exits
    zip_temp = [None]
    try:
        return _run(ap, args, zip_temp)
    finally:
        if zip_temp[0]:
            shutil.rmtree(zip_temp[0], ignore_errors=True)


def _read_project_formats(ap, args):
    """``(formats, warnings)`` of the ``--rules`` file. A file that cannot be
    read or is structurally wrong is fatal (exit 2): the user asked for these
    filters, so silently running without them could show the wrong verdict. A
    single MALFORMED rule inside a readable file is not fatal -- it is skipped
    and warned about, so one typo does not throw the whole file away."""
    try:
        return userrules.load(args.rules)
    except (OSError, ValueError) as e:
        ap.error('--rules could not be read: {}'.format(e))


def _merged_formats(ap, args, settings):
    """``compare.file_formats`` for ``--export-config``: the settings formats,
    then the ``--rules`` formats. A rule name used twice with different
    definitions is a conflict (exit 2); the file would not mean what its
    sources meant."""
    from . import config as app_config
    formats, load_warnings = _read_project_formats(ap, args)
    layers = [app_config.settings_layer(settings),
              userrules.RuleLayer('project', args.rules, formats)]
    merged, conflicts = userrules.merge_layers(layers)
    problems = load_warnings + conflicts
    if problems:
        ap.error('--rules cannot be exported: {}'.format('; '.join(problems)))
    return userrules.formats_as_items(merged)


def _load_user_rules(ap, args):
    """``(rules, project_layer, warnings)``: the rules in force. The personal
    settings (``--config``) and the ``--rules`` file are layers that add up;
    ``project_layer`` is the ``--rules`` layer (None when not given) and is
    never merged into the settings. Every warning (a skipped item, a name
    clash) goes to stderr; ``warnings`` returns only the file's own, because
    the viewer compiles the layers again and finds the clashes itself."""
    layers, project, warnings = [], None, []
    if args._app_config:
        from .config import settings_layer
        layers.append(settings_layer(args._app_config))
    if args.rules:
        formats, load_warnings = _read_project_formats(ap, args)
        project = userrules.RuleLayer('project', args.rules, formats)
        layers.append(project)
        warnings.extend(load_warnings)
    rules, conflicts = userrules.compile_layers(layers)
    for w in warnings + conflicts:
        print('!! custom rules: {}'.format(w), file=sys.stderr)
    if project is not None and not any(spec.enabled for fmt in project.formats
                                        if fmt.enabled for spec in fmt.rules):
        print('note: --rules loaded no usable rules from {}'.format(args.rules),
              file=sys.stderr)
    return rules, project, warnings


def _run_current(ap, args, zip_temp):
    """Single-source validation; old positional comparison syntax stays intact."""
    incompatible = {
        'old_dir/new_dir': args.old_dir or args.new_dir,
        '--qt/--viewer': args.qt, '--report': args.report,
        '--arxml-only': args.arxml_only, '--baseline-name': args.baseline_name,
        '--rules': args.rules,
        '--max-diff-lines': args.max_diff_lines,
        '--baseline-rev/--current-rev': args.baseline_rev or args.current_rev,
    }
    conflicts = [name for name, value in incompatible.items() if value]
    if conflicts:
        ap.error('--check-current cannot be combined with {}'.format(', '.join(conflicts)))
    try:
        config = (consistency.load_checker_config(Path(args.consistency_config))
                  if args.consistency_config else
                  args._app_config['code_check']['policy'] if args._app_config else
                  consistency.load_checker_config(None))
        consistency.validate_checker_regex(config, args.ignore_access_port_regex)
    except (OSError, UnicodeError, ValueError) as exc:
        ap.error('consistency configuration is invalid: {}'.format(exc))
    root, label = _cli_folder_or_zip(ap, args.check_current, zip_temp)
    if not root.is_dir():
        ap.error('CURRENT is not a directory or readable ZIP: {}'.format(args.check_current))
    if args.auto_fix and label:
        ap.error('--auto-fix writes to a CURRENT folder; a ZIP is only a temporary copy: {}'
                 .format(args.check_current))
    from . import config as app_config
    repair = (getattr(args, '_app_config', None) or app_config.defaults())['repair']
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    check = consistency.current_tree_check(
        root, config, exclude=args.exclude,
        ignore_access_port_regex=args.ignore_access_port_regex)
    print('CURRENT: {}'.format(args.current_name or label or args.check_current))
    # the same engine and the same all-or-nothing rule as the Code Check button;
    # read-only unless --auto-fix asked for the write
    fix = plan_auto_fix(root, check, config, args.exclude, args.ignore_access_port_regex,
                        codegen_root=repair['codegen_root'], xsd=repair['xsd'] or None,
                        writable=not label)
    auto_fix = {'requested': bool(args.auto_fix), 'available': fix.available,
                'applied': False, 'count': fix.count, 'changed_files': [],
                'blockers': [str(b) for b in fix.blockers]}
    code = None
    try:
        for line in current_consistency_lines(check, fix):
            print(line)
        print('  ' + fix.summary())
        for blocker in fix.blockers:
            print('    - ' + blocker)
        if args.auto_fix and fix.available:
            try:
                written = apply_auto_fix(fix)
            except AutoFixError as exc:
                # exit 2, and the machine outputs are still written: a missing
                # JSON must never be what a failed write looks like
                code = 2
                auto_fix['error'] = str(exc.message)
                print('!! AUTO FIX FAILED -- {}'.format(exc.message), file=sys.stderr)
                result = exc.result
                if result is not None and result.can_revert:
                    files = changed_files(result, root)
                    auto_fix['recovery_files'] = files
                    detail = '; '.join(result.report.get('recovery_errors') or ()) or 'recovery required'
                    print('!! Recovery is incomplete ({}). Check these ARXML files against version '
                          'control: {}'.format(detail, ', '.join(files)), file=sys.stderr)
                else:
                    print('!! Nothing was written.', file=sys.stderr)
                written = None
            if written is not None:
                auto_fix.update(applied=True, changed_files=changed_files(written, root))
                print('Auto Fix applied: {} codegen error(s) fixed; {} ARXML file(s) changed:'.format(
                    fix.count, len(auto_fix['changed_files'])))
                for rel in auto_fix['changed_files']:
                    print('  ' + rel)
                check = consistency.current_tree_check(
                    root, config, exclude=args.exclude,
                    ignore_access_port_regex=args.ignore_access_port_regex)
                print('Code Check after Auto Fix:')
                for line in current_consistency_lines(check):
                    print(line)
    finally:
        fix.close()
    if code is None:
        code = check.exit_code
    if args.json or args.sarif:
        settings = _run_settings(args, ())
        try:
            if args.json:
                write_text_atomic(args.json, serialize.dumps_current(
                    check, root, code, args.current_name or label, config, settings,
                    auto_fix=auto_fix))
                print('JSON written: {}'.format(Path(args.json).resolve()))
            if args.sarif:
                write_text_atomic(args.sarif, serialize.dumps_sarif(None, check))
                print('SARIF written: {}'.format(Path(args.sarif).resolve()))
        except OSError as e:
            print('!! MACHINE OUTPUT NOT WRITTEN -- {}'.format(_write_hint(
                Path(args.json or args.sarif), e)), file=sys.stderr)
            return 2
    return code


def _run_settings(args, user_rules):
    """Effective options recorded in machine outputs, so a delivery record
    shows what was excluded, which custom rules ran and which options
    were on -- not only the verdicts they produced."""
    return {
        'arxml_only': bool(args.arxml_only),
        'exclude': list(args.exclude),
        'custom_rules': [userrules.describe(r) for r in user_rules],
        'check_consistency': bool(args.check_consistency or args.check_current),
        'consistency_config': args.consistency_config,
        'ignore_access_port_regex': args.ignore_access_port_regex,
        'config': args.config,
        'baseline_rev': getattr(args, 'baseline_rev', None),
        'current_rev': getattr(args, 'current_rev', None),
    }


def _run(ap, args, zip_temp):
    """Dispatch to the mode the arguments select: a current-tree check, the
    side-by-side viewer, or the terminal compare (with or without a report).
    The checks run in the order the modes always ran them, so the first
    complaint a user sees does not change."""
    if args.check_current:
        return _run_current(ap, args, zip_temp)
    _check_no_report(ap, args)
    user_rules, project_rules, rules_warnings = _load_user_rules(ap, args)
    wants_viewer = _wants_viewer(args)
    _check_compare_options(ap, args, wants_viewer)
    checker_config = _load_checker_config(ap, args)
    if wants_viewer:
        return _run_viewer(ap, args, project_rules, rules_warnings)
    return _run_terminal(ap, args, zip_temp, user_rules, checker_config)


def _check_no_report(ap, args):
    if args.no_report:
        if args.qt:
            ap.error('--no-report cannot be combined with --qt/--viewer')
        if not (args.old_dir and args.new_dir):
            ap.error('--no-report requires both old_dir and new_dir')


def _check_compare_options(ap, args, wants_viewer):
    """Option combinations a comparison (viewer or terminal) cannot honour."""
    if wants_viewer and (args.check_consistency or args.consistency_config or
                         args.ignore_access_port_regex):
        ap.error('--check-consistency and its options are CLI-only; give both '
                 'folders without --qt/--viewer')
    if wants_viewer and (args.baseline_rev or args.current_rev):
        ap.error('--baseline-rev/--current-rev are CLI-only; the viewer picks '
                 'commits with Git Compare')
    if not args.check_consistency and (args.consistency_config or args.ignore_access_port_regex):
        ap.error('--consistency-config and --ignore-access-port-regex require '
                 '--check-consistency or --check-current')
    if args.check_consistency and args.arxml_only:
        ap.error('--check-consistency cannot be combined with --arxml-only '
                 'because generated C is outside that comparison scope')


def _load_checker_config(ap, args):
    """The consistency policy for ``--check-consistency``, None without it."""
    if not args.check_consistency:
        return None
    try:
        checker_config = (consistency.load_checker_config(Path(args.consistency_config))
                          if args.consistency_config else
                          args._app_config['code_check']['policy'] if args._app_config else
                          consistency.load_checker_config(None))
        consistency.validate_checker_regex(
            checker_config, args.ignore_access_port_regex)
    except (OSError, UnicodeError, ValueError) as e:
        ap.error('--check-consistency configuration is invalid: {}'.format(e))
    return checker_config


def _run_viewer(ap, args, project_rules, rules_warnings):
    """The side-by-side viewer; returns the application's exit code."""
    from .qtviewer import run_viewer  # deferred: PySide6 may be absent
    old_dir = _viewer_path(ap, args.old_dir)
    new_dir = _viewer_path(ap, args.new_dir)
    try:
        return run_viewer(old_dir, new_dir, exclude=args.exclude,
                          arxml_only=args.arxml_only, theme_name=args.theme,
                          project_rules=project_rules,
                          rules_warnings=rules_warnings,
                          app_config=args._app_config)
    except ImportError as e:
        # a stdlib-only install (the .pyz, a locked-down box) has no Qt.
        # Say so plainly instead of dumping a traceback.
        ap.error('the side-by-side viewer needs PySide6 -- install it with '
                 'pip install "codegen-studio[viewer]", or name both '
                 'folders to compare them in the terminal instead ({})'
                 .format(e))


def _resolve_sources(ap, args, zip_temp):
    """``(old_root, old_zip, new_root, new_zip, kinds)`` of the two compared
    sides, each a folder, a ZIP unpacked into ``zip_temp`` or a Git revision."""
    kinds = []
    sides = []
    for arg, rev, side in ((args.old_dir, args.baseline_rev, 'old_dir'),
                           (args.new_dir, args.current_rev, 'new_dir')):
        if rev:
            if zipsource.is_zip(Path(arg)):
                ap.error('--{}-rev needs a folder, not a ZIP: {}'.format(
                    'baseline' if side == 'old_dir' else 'current', arg))
            sides.append(_cli_git(ap, arg, rev, zip_temp, side))
            kinds.append('git')
        else:
            sides.append(_cli_folder_or_zip(ap, arg, zip_temp))
            kinds.append('zip' if sides[-1][1] else 'folder')
    (old_root, old_zip), (new_root, new_zip) = sides
    for p, name in ((old_root, 'old_dir'), (new_root, 'new_dir')):
        if not p.is_dir():
            ap.error('{} is not a directory: {}'.format(name, p))
    return old_root, old_zip, new_root, new_zip, kinds


def _warn_pool_failure(pool):
    """Say on stderr when the scan's worker processes failed and the file
    pairs meant for them were compared in this process instead. The results
    are complete, so the exit code does not change; the run is only slower."""
    outcome = pool[0] if pool else None
    if outcome is not None and outcome.failure:
        print('warning: worker processes failed ({}); {} compared in one process'
              .format(outcome.failure,
                      '1 pair' if outcome.redone == 1 else '{} pairs'.format(outcome.redone)),
              file=sys.stderr)


def _print_report_written(out, args, counts):
    if out is not None and args.arxml_only:
        if counts['real-change'] or counts['added'] or counts['deleted']:
            print('ARXML/A2L update report written: {}'.format(out.resolve()))
        elif counts['error']:
            print('ARXML/A2L compare incomplete -- report written: {}'
                  .format(out.resolve()))
        else:
            print('No ARXML/A2L changes -- report written: {}'.format(out.resolve()))
    elif out is not None:
        print('Report written: {}'.format(out.resolve()))


def _run_terminal(ap, args, zip_temp, user_rules, checker_config):
    """Compare two sources in the terminal: scan, optional report, summary,
    optional machine outputs; returns the process exit code."""
    # Windows consoles often run a legacy codepage (cp1252/cp437) that cannot
    # encode every character in codegen identifiers/paths; a print must never
    # kill the run, so degrade unencodable characters instead of raising
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    if args.report is None and not args.no_report:
        args.report = default_report_name(args.arxml_only)

    try:
        workers = scanner.configured_workers()
    except ValueError as e:
        ap.error(str(e))

    old_root, old_zip, new_root, new_zip, kinds = _resolve_sources(ap, args, zip_temp)

    out = Path(args.report) if args.report is not None else None
    if args.no_report:
        print('BASELINE: {}'.format(args.baseline_name or (old_zip if args.baseline_rev else None)
                                    or args.old_dir))
        print('CURRENT:  {}'.format(args.current_name or (new_zip if args.current_rev else None)
                                    or args.new_dir))
    print('Scanning...')

    current_check = None
    if args.check_consistency:
        try:
            current_check = consistency.current_tree_check(
                new_root, checker_config, exclude=args.exclude,
                ignore_access_port_regex=args.ignore_access_port_regex)
        except ValueError as e:
            ap.error(str(e))

    def progress(done, total, rel):
        if done % 50 == 0 or done == total:
            print('  {}/{} {}'.format(done, total, rel))

    render_errors = []
    pool = []
    try:
        results, counts = run_compare(old_root, new_root, out, args.arxml_only,
                                      exclude=args.exclude,
                                      progress=None if args.no_report else progress,
                                      theme_name=args.theme or theme.DEFAULT,
                                      old_label=args.baseline_name or old_zip,
                                      new_label=args.current_name or new_zip,
                                      max_diff_lines=args.max_diff_lines,
                                      user_rules=user_rules,
                                      diagnostics=render_errors,
                                      workers=workers, scan_diagnostics=pool)
    except ReportWriteError as e:
        _warn_pool_failure(pool)
        # what WAS scanned still goes to the terminal -- the compare itself may
        # have been fine, it is only the record that is missing
        if e.results is not None:
            for line in summary_lines(e.results, e.counts,
                                      current_check=current_check):
                print(line)
        print('!! REPORT NOT WRITTEN -- {}'.format(e), file=sys.stderr)
        print('!! This run left no record: treat it as INCOMPLETE.',
              file=sys.stderr)
        # exit 2, never 1: 1 is the gate's "real changes found", a perfectly
        # normal outcome, and a run that produced no report must not be
        # indistinguishable from it
        return 2
    _warn_pool_failure(pool)
    for line in summary_lines(results, counts, terminal=args.no_report,
                              current_check=current_check):
        print(line)
    if args.no_report:
        for line in diagnostic_lines(
                results, arxml_only=args.arxml_only, exclude=args.exclude,
                user_rules=user_rules,
                source_kinds=tuple(kinds), pool=pool[0] if pool else None):
            print(line)
    _print_report_written(out, args, counts)

    code = 2 if render_errors else _exit_code(counts, current_check)
    for error in render_errors:
        print('!! REPORT INCOMPLETE -- ' + error, file=sys.stderr)
    # the machine outputs carry the SAME exit code the process returns, so a
    # pipeline reading the JSON and a pipeline reading $? cannot disagree
    if args.json or args.sarif:
        try:
            _write_machine(args, results, counts, old_root, new_root, code,
                           args.baseline_name or old_zip,
                           args.current_name or new_zip,
                           _run_settings(args, user_rules), current_check,
                           checker_config)
        except OSError as e:
            # a machine output a pipeline asked for is a record; failing to
            # write it leaves the run without the file it will gate on
            print('!! MACHINE OUTPUT NOT WRITTEN -- {}'.format(_write_hint(
                Path(args.json or args.sarif), e)), file=sys.stderr)
            return 2
    return code


def _exit_code(counts, current_check=None):
    """The process exit code for a completed scan: ``2`` for an incomplete
    compare or consistency scan, ``1`` for real changes or a current-tree
    consistency finding configured as ``fail``, ``0`` otherwise."""
    if counts['error']:
        return 2
    if current_check is not None:
        if current_check.exit_code:
            return current_check.exit_code
    return 1 if counts['real-change'] or counts['added'] or counts['deleted'] else 0


def _write_machine(args, results, counts, old_root, new_root, code,
                   old_label, new_label, settings=None, current_check=None,
                   policy=None):
    """Write the JSON and/or SARIF outputs the CLI was asked for. Raises
    ``OSError`` on a failed write, which the caller turns into exit 2."""
    if args.json:
        advisories = consistency_advisories(results)
        text = serialize.dumps(results, counts, old_root, new_root, code,
                               old_label, new_label, advisories, settings,
                               current_check, policy)
        write_text_atomic(args.json, text)
        print('JSON written: {}'.format(Path(args.json).resolve()))
    if args.sarif:
        write_text_atomic(args.sarif, serialize.dumps_sarif(results, current_check))
        print('SARIF written: {}'.format(Path(args.sarif).resolve()))


if __name__ == '__main__':
    sys.exit(main())
