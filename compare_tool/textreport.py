"""Terminal text rendering of a scan: the summary, the per-model Overview, the
current-tree consistency block and the ``--no-report`` diagnostics.

Everything here turns an already-computed scan (``results`` / ``counts`` /
a consistency check) into plain-text lines. It never scans, never writes and
never decides an exit code, so the CLI and its tests can render without the
rest of ``main``.
"""

import platform
import sys
from collections import Counter

from . import APP_NAME, __version__, consistency
from .diff_engine import ruleset_for
from .fix_suggestions import auto_fix_suggestion
from .report import consistency_advisories, model_overview
from .scanner import summarize_a2l, summarize_ifaces, summarize_rte, summarize_swcs
from .view_model import SWC_DISPLAY, iface_kind, rule_tally, swc_item


def _terminal_overview_lines(results):
    """Aligned per-model Overview using the report's renderer-neutral rows."""
    rows = model_overview(results)
    if not rows:
        return []

    def files_text(parts):
        return '  '.join('{} {}'.format(count, label)
                         if count is not None else label
                         for _status, count, label in parts)

    def autosar_text(parts):
        out = []
        for added, removed, changed, label in parts:
            counts = []
            if added:
                counts.append('+{}'.format(added))
            if removed:
                counts.append('-{}'.format(removed))
            if changed:
                counts.append('~{}'.format(changed))
            out.append('{} {}'.format('/'.join(counts), label))
        return ' | '.join(out) if out else '-'

    rendered = [(row.model, files_text(row.file_parts),
                 autosar_text(row.autosar_changes)) for row in rows]
    model_width = max([len('Model / SWC')] + [len(row[0]) for row in rendered])
    files_width = max([len('Files')] + [len(row[1]) for row in rendered])
    header = '  {:{}}  {:{}}  {}'.format(
        'Model / SWC', model_width, 'Files', files_width, 'AUTOSAR changes')
    lines = ['Overview:', header, '  ' + '-' * (len(header) - 2)]
    for model, files, changes in rendered:
        lines.append('  {:{}}  {:{}}  {}'.format(
            model, model_width, files, files_width, changes))
    return lines


def current_consistency_lines(check, auto_fix=None):
    """Compact terminal rendering for the CURRENT-tree RTE/ARXML check."""
    status = check.status
    lines = [
        '  Consistency: {} (exit: {})'.format(status, check.exit_code),
        '  Current tree: {} C file(s), {} ARXML file(s), {} RTE call(s), '
        '{} access point(s)'.format(
            check.c_files_scanned, check.arxml_files_scanned,
            check.rte_calls_detected, check.access_points_detected)
    ]
    for finding in check.findings:
        reason = finding['reason']
        file, line = consistency.finding_location(finding)
        location = '{}:{}'.format(file, line) if line is not None else (file or '-')
        detail = consistency.finding_detail(finding)
        severity = finding['severity'].upper()
        lines.append('  !! [{}] {} {} ({}) -- {}'.format(
            severity, reason, location,
            consistency.CATEGORY_LABEL[finding['category']], detail))
        fix = auto_fix_suggestion(finding, auto_fix)
        if fix:
            lines.append("     Suggested fix: " + fix)
    for item in check.skipped_accesses:
        call = item.get('call')
        location = '{}:{}'.format(call.file, call.line) if call else item.get('arxml_file', '-')
        detail = call.api if call else item.get('runnable', '-')
        lines.append('  !! [UNCHECKED] {} {} -- {}'.format(item['reason'], location, detail))
    ignored_items = check.ignored_items
    lines.append('  Coverage: {} / {} RTE call(s) checked; {} unchecked item(s); {} ignored item(s); '
                 '{} scoped exception(s).'.format(
                     check.checked_calls, check.rte_calls_detected,
                     len(check.skipped_accesses), len(ignored_items), len(check.exemptions)))
    ignored_summary = check.ignored_coverage_summary
    if ignored_summary:
        lines.append('  ' + ignored_summary)
    lines.append('  Findings: {} FAIL, {} WARN.'.format(
        sum(f['severity'] == 'fail' for f in check.findings),
        sum(f['severity'] == 'warn' for f in check.findings)))
    for label, items in (('EXCEPTION', check.exemptions), ('IGNORED', ignored_items),
                         ('SKIPPED', check.skipped_findings)):
        for item in items:
            if label == 'EXCEPTION':
                explanation = item['justification']
            elif label == 'IGNORED':
                explanation = consistency.ignored_explanation(item)
            else:
                explanation = 'Rule configured as skip.'
            lines.append('  [{}] {} {} -- {}'.format(
                label, item['reason'], _consistency_target(item), explanation))
    for note in check.notes:
        lines.append('  Policy: {}'.format(note))
    if check.skipped_rules:
        lines.append('  {} finding(s) skipped by rule configuration.'.format(
            check.skipped_rules))
    if check.ignored_accesses:
        lines.append('  {} RTE access(es) ignored by the configured port regex.'
                     .format(check.ignored_accesses))
    if status == 'NOT CHECKED':
        lines.append('  No RTE calls were checked against ARXML.')
    elif status == 'PASS' and not check.findings:
        lines.append('  No current-tree RTE/ARXML consistency findings.')
    lines.append('  ' + consistency.CHECKER_SCOPE)
    lines.append('  FAIL findings set exit code 1; consistency scan errors set '
                 'exit code 2; WARN findings do not change the exit code.')
    lines.append('  Missing input always exits 2. UNCHECKED items are reported without gating.')
    return lines


def _consistency_target(item):
    call = item.get('call')
    if call:
        target = '{}:{} {}'.format(call.file, call.line, call.api)
        return target + ' in ' + call.function if call.function else target
    location = item.get('arxml_file') or item.get('file') or ', '.join(sorted(item.get('files', {})))
    target = (location, item.get('runnable'), item.get('port'), item.get('data_element'))
    return ' '.join(value for value in target if value) or '-'


def _custom_rule_lines(results):
    """Which custom rules explained hunks, and which were left out of a file
    (never changes a verdict or an exit code; empty with no rules)."""
    lines = []
    tally = rule_tally(results)
    if tally:
        lines.append('Custom rules: ' + '; '.join(
            '{} {} hunk(s) in {} file(s)'.format(t.rule, t.hunks, t.files) for t in tally))
    skipped = [(rel, skip) for rel, r in sorted(results.items())
               for skip in r.get('rule_skips', ())]
    if skipped:
        lines.append('Custom rules not applied:')
        for rel, skip in skipped:
            lines.append('  !! {} ({}): {} -- {}'.format(
                rel, skip['side'], skip['rule'], skip['reason']))
    return lines


def _hunk_key(hunk):
    """Hunk classification label: the kind, a custom hunk with its rule."""
    if hunk.get('kind') == 'custom':
        return 'custom ({})'.format(hunk.get('rule'))
    return hunk.get('kind', 'unknown')


def _kind_rank(key, order):
    return (order.get(key.split(' ', 1)[0], len(order)), key)


def summary_lines(results, counts, terminal=False, current_check=None):
    """Scan summary as plain-text lines the CLI prints: counts, uncompared
    paths, modified files and the AUTOSAR/A2L semantic rollups.

    ``terminal=True`` adds the per-model Overview and a semantic-section
    heading for ``--no-report``. Per-file diagnostics are rendered separately.
    """
    lines = []
    lines.append('Summary: {real-change} modified, {comment-only} comment-only, '
                 '{ignorable-only} unimportant, {added} added, {deleted} deleted, '
                 '{identical} identical, {error} error(s)'.format(**counts))
    if counts['error']:
        lines.append('!! COMPARE INCOMPLETE: {} path(s) could NOT be compared -- '
                     'treat them as potentially changed:'.format(counts['error']))
        for rel, r in sorted(results.items()):
            if r['status'] == 'error':
                for note in r['notes']:
                    lines.append('  !! {} -- {}'.format(rel, note))
    lines.extend(_custom_rule_lines(results))
    if terminal:
        overview = _terminal_overview_lines(results)
        if overview:
            lines.append('')
            lines.extend(overview)
    modified_files = () if terminal else sorted(results.items())
    for rel, r in modified_files:
        if r['status'] == 'real-change':
            n_real = sum(1 for h in r['hunks'] if h['kind'] == 'real')
            if 'binary' in r['notes']:
                n_real = 1
            n_moved = sum(1 for h in r['hunks'] if h['kind'] == 'moved')
            lines.append('  MODIFIED  {} ({} hunk(s){})'.format(
                rel, n_real, ', {} moved'.format(n_moved) if n_moved else ''))

    if terminal:
        lines.append('')
        lines.append('AUTOSAR / A2L changes:')
    semantic_start = len(lines)
    if_added, if_removed = summarize_ifaces(results)
    if if_added or if_removed:
        lines.append('ARXML interfaces: {} added, {} removed'.format(
            len(if_added), len(if_removed)))
        for rel, p, tag in if_added:
            lines.append('  + {} ({}) in {}'.format(p, iface_kind(tag), rel))
        for rel, p, tag in if_removed:
            lines.append('  - {} ({}) in {}'.format(p, iface_kind(tag), rel))
    elif any('ifaces' in r for r in results.values()):
        lines.append('ARXML interfaces: none added or removed')

    swc_sum = summarize_swcs(results)
    behavior = []
    for rel, s in swc_sum['swcs']['added']:
        behavior.append('  + SWC {} in {}'.format(s, rel))
    for rel, s in swc_sum['swcs']['removed']:
        behavior.append('  - SWC {} in {}'.format(s, rel))
    for cat in SWC_DISPLAY:
        for rel, s, n, d in swc_sum[cat.key]['added']:
            behavior.append('  + {} {}{} in {}'.format(
                cat.noun, swc_item(s, n), ' ({})'.format(d) if d else '', rel))
        for rel, s, n, d in swc_sum[cat.key]['removed']:
            behavior.append('  - {} {}{} in {}'.format(
                cat.noun, swc_item(s, n), ' ({})'.format(d) if d else '', rel))
        for rel, s, n, od, nd in swc_sum[cat.key]['changed']:
            behavior.append('  ~ {} {} ({} -> {}) in {}'.format(
                cat.noun, swc_item(s, n), od, nd, rel))
    if behavior:
        lines.append('AUTOSAR behavior: {} change(s)'.format(len(behavior)))
        lines.extend(behavior)

    rte_added, rte_removed = summarize_rte(results)
    if rte_added or rte_removed:
        lines.append('RTE access points: {} added, {} removed'.format(
            len(rte_added), len(rte_removed)))
        for rel, n in rte_added:
            lines.append('  + {} in {}'.format(n, rel))
        for rel, n in rte_removed:
            lines.append('  - {} in {}'.format(n, rel))

    a2l_added, a2l_removed = summarize_a2l(results)
    if a2l_added or a2l_removed:
        lines.append('A2L objects: {} added, {} removed'.format(
            len(a2l_added), len(a2l_removed)))
        for rel, n, kind in a2l_added:
            lines.append('  + {} ({}) in {}'.format(n, kind, rel))
        for rel, n, kind in a2l_removed:
            lines.append('  - {} ({}) in {}'.format(n, kind, rel))

    if terminal and len(lines) == semantic_start:
        lines.append('  No extracted AUTOSAR/A2L changes.')

    # cross-artifact heads-up: a model whose ARXML and C did not change
    # together. Advisory only -- it never moves a count or the exit code
    advisories = consistency_advisories(results)
    if advisories or current_check is not None:
        lines.append('Consistency check:')
        for model, msg in advisories:
            lines.append('  !! {}: {}'.format(model, msg))
        if current_check is not None:
            lines.extend(current_consistency_lines(current_check))
    return lines


_HUNK_KIND_ORDER = (
    'real', 'moved', 'comment', 'rename', 'reorder',
    'uuid', 'timestamp', 'sw-version', 'description', 'whitespace', 'custom', 'mixed',
)


def diagnostic_lines(results, arxml_only=False, exclude=(), user_rules=(),
                     source_kinds=('folder', 'folder'), pool=None):
    """Technical terminal trace included by ``--no-report``.

    The trace explains the effective compare settings, aggregate hunk
    classifications and one summary line per non-identical path without
    printing source content. It is deliberately derived from the raw scan
    result so it cannot change a verdict, count or exit code. ``pool`` is the
    scan's :class:`~compare_tool.scanner.PoolOutcome`, shown as the worker
    count and the pairs that had to be compared in this process.
    """
    hunk_counts = Counter(
        _hunk_key(h)
        for result in results.values()
        for h in result.get('hunks', ())
    )
    differences = sum(
        result['status'] not in ('identical', 'error')
        for result in results.values()
    )
    errors = sum(result['status'] == 'error' for result in results.values())
    binary_changes = sum(
        bool(result.get('binary')) for result in results.values()
    )
    rule_names = [rule.name for rule in user_rules]

    lines = [
        '',
        'Diagnostics:',
        '  Runtime: {} {} | Python {} | {}'.format(
            APP_NAME, __version__, platform.python_version(), sys.platform),
        '  Sources: BASELINE {}; CURRENT {}'.format(*source_kinds),
        '  Scope: {}'.format(
            'ARXML/XML/A2L only' if arxml_only else 'all matched files'),
        '  Excludes: {}'.format(', '.join(exclude) if exclude else 'none'),
        '  Custom noise rules: {}'.format(
            ', '.join(rule_names) if rule_names else 'none'),
        '  Paths: {} scanned; {} with differences; {} not compared; '
        '{} binary change(s)'.format(
            len(results), differences, errors, binary_changes),
    ]
    if pool is not None:
        lines.append('  Workers: {}, redone in-process: {}'.format(pool.workers, pool.redone))

    lines.append('Hunk classification: {} total'.format(sum(hunk_counts.values())))
    if hunk_counts:
        order = {kind: index for index, kind in enumerate(_HUNK_KIND_ORDER)}
        for kind, count in sorted(hunk_counts.items(),
                                  key=lambda item: _kind_rank(item[0], order)):
            lines.append('  {}: {}'.format(kind, count))
    else:
        lines.append('  (no text hunks; one-sided, binary or identical files only)')

    order = {kind: index for index, kind in enumerate(_HUNK_KIND_ORDER)}

    lines.append('File summary:')
    traced = [(rel, result) for rel, result in sorted(results.items())
              if result['status'] != 'identical']
    if not traced:
        lines.append('  (no differences or compare errors)')
        return lines

    for rel, result in traced:
        hunks = result.get('hunks', ())
        content = 'binary' if result.get('binary') else 'text'
        per_file = Counter(_hunk_key(h) for h in hunks)
        hunk_summary = ', '.join(
            '{}={}'.format(kind, count)
            for kind, count in sorted(per_file.items(),
                                      key=lambda item: _kind_rank(item[0], order)))
        details = [
            'ruleset={}'.format(ruleset_for(rel)),
            content,
            '{} hunk(s){}'.format(
                len(hunks), ': ' + hunk_summary if hunk_summary else ''),
        ]
        if result.get('renames'):
            details.append('{} rename(s)'.format(len(result['renames'])))
        if result.get('moved_from'):
            details.append('move from BASELINE {} ({:.1%}, {})'.format(
                result['moved_from'], result.get('move_similarity', 0),
                result.get('move_status', 'unknown')))
        if result.get('moved_to'):
            details.append('move to CURRENT {} ({:.1%}, {})'.format(
                result['moved_to'], result.get('move_similarity', 0),
                result.get('move_status', 'unknown')))
        if result.get('notes'):
            details.append('notes: {}'.format('; '.join(result['notes'])))
        lines.append('  {} [{}] {}'.format(
            rel, result['status'], '; '.join(details)))
    return lines
