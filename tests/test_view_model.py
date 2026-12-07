"""Shared view-model tests: char_span offsets and whole-file aligned_rows.

These back the Qt two-pane viewer (Phase 2) and guard that the extracted
char-span primitive stays byte-identical to the report's old highlighter."""

import unittest

from compare_tool.arxml_rules import SWC_CATEGORIES
from compare_tool.diff_engine import compare_pair
from compare_tool.textreport import summary_lines
from compare_tool.qtviewer.summary_model import summary_sections
from compare_tool.report import _char_diff, _swc_note
from compare_tool.scanner import summarize
from compare_tool.view_model import (A2L_KINDS, MUTED, SWC_DISPLAY, Row,
                                     a2l_kind_label, aligned_rows,
                                     char_span, has_visible_change, hunk_category,
                                     hunk_label, hunk_row_starts, mode_of,
                                     mute_rows, row_with, rule_tally,
                                     stop_indexes)


def _swc_change():
    """A per-file `swc` diff with every category populated. The fixtures only
    ever change ports and events, so a surface that dropped `runnables` would
    pass the whole suite -- which is the drift SWC_DISPLAY exists to stop."""
    return {'swcs': {'added': ['/Comp/New'], 'removed': []},
            'ports': {'added': [('/Comp/Ctrl', 'In1', 'uint8')],
                      'removed': [], 'changed': []},
            'runnables': {'added': [('/Comp/Ctrl', 'Run_Step', '10ms')],
                          'removed': [], 'changed': []},
            'events': {'added': [('/Comp/Ctrl', 'Ev_Init', 'init')],
                       'removed': [], 'changed': []}}


class TestCharSpan(unittest.TestCase):
    """char_span returns the offsets the report used to compute inline; it
    must agree with _char_diff (which now consumes it) on every case the
    report test suite pins."""

    def _apply(self, txt, span):
        lo, hi = span
        if lo >= hi:
            return txt
        return txt[:lo] + '[' + txt[lo:hi] + ']' + txt[hi:]

    def test_equal_chars_between_diffs_swallowed_into_one_span(self):
        # the whole string is one identifier (letters/digits/underscore, no
        # other punctuation), so the word-boundary grow (see
        # _expand_to_word) covers all of it, not just the differing letters
        o, n = char_span('rtb_Sum1_abc', 'rtb_Sum2_xbc')
        self.assertEqual(self._apply('rtb_Sum1_abc', o), '[rtb_Sum1_abc]')
        self.assertEqual(self._apply('rtb_Sum2_xbc', n), '[rtb_Sum2_xbc]')

    def test_pure_insertion_empty_span_on_old_side(self):
        # nothing changed on old -- an empty span is left alone, never grown
        (o_lo, o_hi), n = char_span('ab', 'axxb')
        self.assertEqual(o_lo, o_hi)
        # 'axxb' is one identifier, so the new side's non-empty span grows
        # to cover all of it
        self.assertEqual(self._apply('axxb', n), '[axxb]')

    def test_prefix_change(self):
        # 'Xmid' is one identifier -- the span grows past the trimmed
        # prefix/suffix boundary to the whole name
        o, _n = char_span('Xmid', 'Ymid')
        self.assertEqual(self._apply('Xmid', o), '[Xmid]')

    def test_suffix_change(self):
        o, _n = char_span('midX', 'midY')
        self.assertEqual(self._apply('midX', o), '[midX]')

    def test_word_boundary_stops_at_punctuation(self):
        # a real code line has punctuation around a name -- the grow must
        # stop there, not swallow the rest of the line
        o, n = char_span('rtb_A = rtU.In1;', 'rtb_B = rtU.In1;')
        self.assertEqual(self._apply('rtb_A = rtU.In1;', o), '[rtb_A] = rtU.In1;')
        self.assertEqual(self._apply('rtb_B = rtU.In1;', n), '[rtb_B] = rtU.In1;')

    def test_number_literal_boundary_is_the_dot(self):
        # '.' is punctuation, not a word character -- a changed digit must
        # not pull in the rest of a float literal on the other side of it
        o, n = char_span('x = 2.0;', 'x = 3.0;')
        self.assertEqual(self._apply('x = 2.0;', o), 'x = [2].0;')
        self.assertEqual(self._apply('x = 3.0;', n), 'x = [3].0;')

    def test_agrees_with_report_char_diff(self):
        # the report renderer must produce spans at exactly these offsets
        cases = [('rtb_Sum1_abc', 'rtb_Sum2_xbc'), ('ab', 'axxb'),
                 ('aXbYcZd', 'aQbWcRd'), ('Xmid', 'Ymid'), ('midX', 'midY')]
        for old, new in cases:
            (o_lo, o_hi), (n_lo, n_hi) = char_span(old, new)
            exp_old = (old if o_lo >= o_hi else
                       old[:o_lo] + '<span class="chg-seg">' + old[o_lo:o_hi]
                       + '</span>' + old[o_hi:])
            html_old, _ = _char_diff(old, new)
            self.assertEqual(html_old, exp_old, (old, new))


class TestAlignedRows(unittest.TestCase):
    def _rows(self, old, new, path='f.c'):
        r = compare_pair(old, new, path)
        return r, aligned_rows(old.split('\n'), new.split('\n'), r['hunks'])

    def test_real_change_rows_carry_both_sides(self):
        r, rows = self._rows("int lim = 5;\nint keep = 0;\n",
                             "int lim = 10;\nint keep = 0;\n")
        real = [row for row in rows if row.mode == 'real']
        self.assertTrue(real)
        row = real[0]
        self.assertEqual(row.old_txt, 'int lim = 5;')
        self.assertEqual(row.new_txt, 'int lim = 10;')
        # inline highlight offsets resolve against the same row text
        (o_lo, o_hi), _ = char_span(row.old_txt, row.new_txt)
        self.assertEqual(row.old_txt[o_lo:o_hi], '5')

    def test_context_rows_advance_both_sides_in_lockstep(self):
        _r, rows = self._rows("a\nCHANGED_OLD\nb\n", "a\nCHANGED_NEW\nb\n")
        for row in rows:
            if row.mode == 'ctx':
                self.assertEqual(row.old_txt, row.new_txt)
                self.assertIsNotNone(row.old_no)
                self.assertIsNotNone(row.new_no)

    def test_insertion_pads_old_side_with_none(self):
        # new file gains a line -> the extra new row has no old counterpart
        _r, rows = self._rows("x = 1;\ny = 2;\n", "x = 1;\nz = 9;\ny = 2;\n", 'f.c')
        padded = [row for row in rows if row.old_txt is None and row.new_txt is not None]
        self.assertTrue(padded)
        self.assertTrue(all(row.old_no is None for row in padded))

    def test_every_old_and_new_line_appears_exactly_once(self):
        old = "l1\nl2\nl3\nl4\nl5\n"
        new = "l1\nX2\nl3\nl4\nX5\n"
        _r, rows = self._rows(old, new)
        got_old = [row.old_txt for row in rows if row.old_no is not None]
        got_new = [row.new_txt for row in rows if row.new_no is not None]
        self.assertEqual(got_old, old.split('\n'))
        self.assertEqual(got_new, new.split('\n'))

    def test_line_numbers_are_monotonic_and_gapless(self):
        old = "a\nb\nc\nd\n"
        new = "a\nB\nc\nD\n"
        _r, rows = self._rows(old, new)
        old_nos = [row.old_no for row in rows if row.old_no is not None]
        new_nos = [row.new_no for row in rows if row.new_no is not None]
        self.assertEqual(old_nos, list(range(1, len(old.split('\n')) + 1)))
        self.assertEqual(new_nos, list(range(1, len(new.split('\n')) + 1)))

    def test_comment_hunk_rows_get_their_own_mode(self):
        _r, rows = self._rows("/* gen Mon */\nint x = 1;\n",
                             "/* gen Tue */\nint x = 1;\n")
        self.assertTrue(any(row.mode == 'comment' for row in rows))
        self.assertFalse(any(row.mode == 'minor' for row in rows))

    def test_other_noise_rows_stay_minor(self):
        _r, rows = self._rows('<A UUID="1">\n<B>x</B>\n</A>\n',
                              '<A UUID="9">\n<B>x</B>\n</A>\n', 'f.arxml')
        self.assertTrue(any(row.mode == 'minor' for row in rows))
        self.assertFalse(any(row.mode == 'comment' for row in rows))

    def test_moved_block_rows_tagged_moved(self):
        old = ("void Alpha(void)\n{\n  a = 1;\n  b = 2;\n}\n"
               "void Beta(void)\n{\n  c = 3;\n}\n")
        new = ("void Beta(void)\n{\n  c = 3;\n}\n"
               "void Alpha(void)\n{\n  a = 1;\n  b = 2;\n}\n")
        _r, rows = self._rows(old, new)
        self.assertTrue(any(row.mode == 'moved' for row in rows))


class TestHunkRowStarts(unittest.TestCase):
    """The viewer scrolls to a change by hunk index, and a review note is
    attached by hunk. If these row positions ever drifted from aligned_rows,
    the pane would jump to one change while the note bar edited another."""

    def _case(self, old, new, path='m.c'):
        r = compare_pair(old, new, path)
        rows = aligned_rows(old.split('\n'), new.split('\n'), r['hunks'])
        return r, rows, hunk_row_starts(r['hunks'])

    def test_start_row_is_the_first_row_of_each_hunk(self):
        old = 'a\nb\nc\nd\ne\nf\ng\n'
        new = 'a\nB\nc\nd\ne\nF\ng\n'
        r, rows, starts = self._case(old, new)
        self.assertEqual(len(starts), len(r['hunks']))
        for h, row in zip(r['hunks'], starts):
            # the hunk's first old line lands exactly on that row
            self.assertEqual(rows[row].old_no, h['old_range'][0] + 1)
            self.assertNotEqual(rows[row].mode, 'ctx')

    def test_insert_only_hunk_starts_on_its_padded_row(self):
        old = 'a\nb\n'
        new = 'a\nx\ny\nb\n'
        r, rows, starts = self._case(old, new)
        row = starts[0]
        self.assertIsNone(rows[row].old_txt)  # padded side
        self.assertEqual(rows[row].new_no, r['hunks'][0]['new_range'][0] + 1)

    def test_no_hunks_no_starts(self):
        self.assertEqual(hunk_row_starts([]), [])


class TestMuteRows(unittest.TestCase):
    """Unticking a compare category plays its lines down in the panes. What
    must hold: the lines stay (they are the context the surviving changes are
    read in), they lose their diff colour, and a real change can never be
    muted."""

    def _rows(self, *specs):
        return [Row(i + 1, 'o{}'.format(i), i + 1, 'n{}'.format(i), mode, kind)
                for i, (mode, kind) in enumerate(specs)]

    def test_muted_rows_keep_their_place_text_and_numbers(self):
        rows = self._rows(('ctx', 'equal'), ('minor', 'uuid'), ('minor', 'uuid'),
                          ('minor', 'uuid'), ('ctx', 'equal'))
        out = mute_rows(rows, ['minor'])
        self.assertEqual([r.mode for r in out],
                         ['ctx', MUTED, MUTED, MUTED, 'ctx'])
        self.assertEqual(len(out), len(rows))
        for before, after in zip(rows, out):
            self.assertEqual((before.old_no, before.old_txt,
                              before.new_no, before.new_txt),
                             (after.old_no, after.old_txt,
                              after.new_no, after.new_txt))

    def test_a_muted_row_still_says_why(self):
        # the kind survives, so the pane and the map can still tell a muted
        # comment from a muted uuid without going back to the hunks
        out = mute_rows(self._rows(('minor', 'uuid')), ['minor'])
        self.assertEqual(out[0].kind, 'uuid')

    def test_real_and_moved_can_never_be_muted(self):
        rows = self._rows(('real', 'real'), ('moved', 'moved'))
        out = mute_rows(rows, ['real', 'moved', 'minor'])
        self.assertEqual([r.mode for r in out], ['real', 'moved'])

    def test_only_the_unticked_category_is_muted(self):
        rows = self._rows(('comment', 'comment'), ('minor', 'uuid'))
        out = mute_rows(rows, ['comment'])
        self.assertEqual([r.mode for r in out], [MUTED, 'minor'])
        out = mute_rows(rows, ['comment', 'minor'])
        self.assertEqual([r.mode for r in out], [MUTED, MUTED])

    def test_row_indices_are_untouched_so_navigation_stops_still_point_home(self):
        rows = self._rows(('minor', 'uuid'), ('minor', 'uuid'),
                          ('real', 'real'), ('minor', 'uuid'), ('real', 'real'))
        out = mute_rows(rows, ['minor'])
        self.assertEqual([i for i, r in enumerate(out) if r.mode == 'real'],
                         [i for i, r in enumerate(rows) if r.mode == 'real'])

    def test_no_modes_is_the_identity(self):
        rows = self._rows(('minor', 'uuid'), ('real', 'real'))
        self.assertEqual(mute_rows(rows, []), rows)

    def test_the_input_is_left_alone(self):
        rows = self._rows(('minor', 'uuid'))
        mute_rows(rows, ['minor'])
        self.assertEqual(rows[0].mode, 'minor')


def _hunk(kind, rule=None, start=0):
    hunk = {'kind': kind, 'old_range': [start, start + 1], 'new_range': [start, start + 1]}
    if rule:
        hunk['rule'] = rule
    return hunk


class TestCustomRuleCategories(unittest.TestCase):
    """Each custom rule is its own category: Unimportant never mutes it, and
    muting one rule leaves the others and the built-in noise alone."""

    def _rows(self):
        return [Row(1, 'a', 1, 'b', 'minor', 'uuid'),
                Row(2, 'a', 2, 'b', 'minor', 'custom', 'a'),
                Row(3, 'a', 3, 'b', 'minor', 'custom', 'b'),
                Row(4, 'a', 4, 'b', 'real', 'real')]

    def test_categories_of_hunks(self):
        self.assertEqual([hunk_category(h) for h in (
            _hunk('real'), _hunk('moved'), _hunk('comment'), _hunk('uuid'),
            _hunk('mixed'), _hunk('custom', 'a'))],
            ['real', 'moved', 'comment', 'minor', 'minor', 'rule:a'])
        self.assertEqual(mode_of('custom'), 'minor')
        self.assertEqual(hunk_label(_hunk('custom', 'a')), 'a')
        self.assertEqual(hunk_label(_hunk('uuid')), 'uuid')

    def test_minor_leaves_custom_rows_and_a_rule_mutes_only_itself(self):
        self.assertEqual([r.mode for r in mute_rows(self._rows(), ['minor'])],
                         [MUTED, 'minor', 'minor', 'real'])
        self.assertEqual([r.mode for r in mute_rows(self._rows(), ['rule:a'])],
                         ['minor', MUTED, 'minor', 'real'])
        self.assertEqual([r.mode for r in mute_rows(self._rows(), ['rule:a', 'rule:b'])],
                         ['minor', MUTED, MUTED, 'real'])

    def test_real_moved_and_junk_categories_are_never_muted(self):
        out = mute_rows(self._rows(), ['real', 'moved', 'rule:', 'nonsense'])
        self.assertEqual([r.mode for r in out], ['minor', 'minor', 'minor', 'real'])

    def test_stop_indexes_skip_only_muted_categories(self):
        hunks = [_hunk('real', start=0), _hunk('custom', 'a', 2), _hunk('uuid', start=4),
                 _hunk('custom', 'b', 6)]
        starts = [0, 2, 4, 6]
        self.assertEqual(stop_indexes(hunks, starts), [0, 2, 4, 6])
        self.assertEqual(stop_indexes(hunks, starts, ['minor']), [0, 2, 6])
        self.assertEqual(stop_indexes(hunks, starts, ['rule:a']), [0, 4, 6])
        self.assertEqual(stop_indexes(hunks, starts, ['real']), [0, 2, 4, 6])

    def test_has_visible_change(self):
        only_a = {'status': 'ignorable-only', 'hunks': [_hunk('custom', 'a')]}
        mixed = {'status': 'ignorable-only', 'hunks': [_hunk('custom', 'a'), _hunk('uuid')]}
        line_endings = {'status': 'ignorable-only', 'hunks': [], 'notes': ['line-endings']}
        comments = {'status': 'comment-only', 'hunks': [_hunk('comment')]}
        self.assertTrue(has_visible_change(only_a))
        self.assertFalse(has_visible_change(only_a, ['rule:a']))
        self.assertTrue(has_visible_change(only_a, ['minor']))
        self.assertTrue(has_visible_change(mixed, ['rule:a']))
        self.assertFalse(has_visible_change(mixed, ['rule:a', 'minor']))
        self.assertTrue(has_visible_change(line_endings))
        self.assertFalse(has_visible_change(line_endings, ['minor']))
        self.assertFalse(has_visible_change(comments, ['comment']))
        for status in ('real-change', 'added', 'deleted', 'error'):
            self.assertTrue(has_visible_change({'status': status, 'hunks': []},
                                               ['comment', 'minor', 'rule:a']))
        self.assertFalse(has_visible_change({'status': 'identical', 'hunks': []}))

    def test_rule_tally_is_deterministic_over_insertion_order(self):
        results = {
            'b.c': {'hunks': [_hunk('custom', 'y'), _hunk('custom', 'y', 3), _hunk('real')]},
            'a.c': {'hunks': [_hunk('custom', 'x'), _hunk('uuid')]},
            'c.c': {'hunks': [_hunk('custom', 'y')]},
        }
        expected = [('x', 1, 1), ('y', 3, 2)]
        for order in (['a.c', 'b.c', 'c.c'], ['c.c', 'b.c', 'a.c'], ['b.c', 'c.c', 'a.c']):
            shuffled = {rel: results[rel] for rel in order}
            self.assertEqual([tuple(t) for t in rule_tally(shuffled)], expected)
        self.assertEqual(rule_tally({}), [])

    def test_aligned_rows_carry_the_rule(self):
        hunks = [dict(_hunk('custom', 'a'), old_range=[1, 2], new_range=[1, 2])]
        rows = aligned_rows(['x', 'old', 'z'], ['x', 'new', 'z'], hunks)
        self.assertEqual([(r.kind, r.rule) for r in rows],
                         [('equal', None), ('custom', 'a'), ('equal', None)])


if __name__ == '__main__':
    unittest.main()


class TestRowWith(unittest.TestCase):
    """Locating the line a quick-changes row is about."""

    @staticmethod
    def _rows(*specs):
        return [Row(i + 1, o, i + 1, n, mode, mode)
                for i, (o, n, mode) in enumerate(specs)]

    def test_prefers_a_changed_row(self):
        rows = self._rows(
            ('  CHARACTERISTIC K_Gain 1', '  CHARACTERISTIC K_Gain 1', 'ctx'),
            ('  K_Gain = 2', '  K_Gain = 3', 'real'))
        self.assertEqual(row_with(rows, 'K_Gain'), 1)

    def test_falls_back_to_context_when_the_name_line_is_untouched(self):
        # an event whose period moved still declares its SHORT-NAME unchanged
        rows = self._rows(
            ('<SHORT-NAME>TE_Step</SHORT-NAME>', '<SHORT-NAME>TE_Step</SHORT-NAME>',
             'ctx'),
            ('<PERIOD>0.01</PERIOD>', '<PERIOD>0.02</PERIOD>', 'real'))
        self.assertEqual(row_with(rows, 'TE_Step'), 0)

    def test_does_not_match_a_longer_name(self):
        rows = self._rows(('  x = In20;', '  x = In21;', 'real'))
        self.assertIsNone(row_with(rows, 'In2'))
        rows = self._rows(('  y = Prev_In2;', '  y = Next_In2;', 'real'))
        self.assertIsNone(row_with(rows, 'In2'))

    def test_matches_between_punctuation(self):
        rows = self._rows(('<SHORT-NAME>In2</SHORT-NAME>', None, 'real'))
        self.assertEqual(row_with(rows, 'In2'), 0)

    def test_absent_name_and_empty_key(self):
        rows = self._rows(('a', 'b', 'real'))
        self.assertIsNone(row_with(rows, 'Nope'))
        self.assertIsNone(row_with(rows, ''))


class TestSwcDisplayVocabulary(unittest.TestCase):
    """One list of SWC categories, three surfaces spelling it. The report, the
    quick-changes panel and the terminal summary each used to carry their own
    copy, so a category added to the rules could reach two of them and be
    missing from the third with nothing failing."""

    def test_display_covers_exactly_the_categories_the_rules_produce(self):
        self.assertEqual(tuple(c.key for c in SWC_DISPLAY), SWC_CATEGORIES)

    def test_the_report_note_names_every_category(self):
        note = _swc_note({'swc': _swc_change()})
        for cat in SWC_DISPLAY:
            self.assertIn(cat.noun, note)

    def test_the_quick_changes_panel_has_a_section_per_category(self):
        sections = dict(summary_sections({'a.arxml': {'swc': _swc_change()}}))
        for cat in SWC_DISPLAY:
            self.assertIn(cat.title, sections)

    def test_the_terminal_summary_names_every_category(self):
        results = {'a.arxml': {'status': 'real-change', 'swc': _swc_change(),
                               'hunks': [], 'notes': [], 'binary': False,
                               'renames': {}}}
        text = '\n'.join(summary_lines(results, summarize(results)))
        for cat in SWC_DISPLAY:
            self.assertIn(cat.noun, text)


class TestA2lKindLabel(unittest.TestCase):
    def test_capitalised_for_a_chip(self):
        self.assertEqual(a2l_kind_label('CHARACTERISTIC'), 'Characteristic')
        self.assertEqual(a2l_kind_label('MEASUREMENT'), 'Measurement')

    def test_kinds_are_the_a2l_object_kinds(self):
        self.assertEqual(tuple(A2L_KINDS), ('CHARACTERISTIC', 'MEASUREMENT'))


class TestVerdictTable(unittest.TestCase):
    """One priority, one aggregation and one spelling table for the HTML
    report's tree and the viewer's tree. They kept a copy each once."""

    def test_every_verdict_is_defined_on_every_surface(self):
        from compare_tool.qtviewer.tree import STATUS
        from compare_tool.report import _LABEL, _STATUS_TITLE, _TREE
        from compare_tool.view_model import (VERDICT_MARK, VERDICT_PRIORITY,
                                             VERDICT_TEXT)
        verdicts = set(VERDICT_PRIORITY)
        self.assertEqual(verdicts, {'identical', 'comment-only', 'ignorable-only',
                                    'real-change', 'added', 'deleted', 'error'})
        for table in (VERDICT_MARK, VERDICT_TEXT, STATUS, _TREE, _STATUS_TITLE):
            self.assertEqual(set(table), verdicts)
        # a file header is never opened for an identical file
        self.assertEqual(set(_LABEL), verdicts - {'identical'})
        for verdict in verdicts:
            text = VERDICT_TEXT[verdict]
            self.assertTrue(all(text), verdict)
            self.assertEqual(STATUS[verdict][1], text.tree)
            self.assertEqual(_STATUS_TITLE[verdict], text.tooltip)
            if verdict in _LABEL:
                self.assertEqual(_LABEL[verdict][0], text.report)

    def test_the_spelling_each_surface_shows_is_unchanged(self):
        from compare_tool.view_model import VERDICT_TEXT
        self.assertEqual(
            {v: tuple(t) for v, t in VERDICT_TEXT.items()},
            {'real-change': ('Modified', 'Modified', 'Modified'),
             'comment-only': ('Comment', 'Comment changes only', 'Comment'),
             'ignorable-only': ('Unimportant', 'Unimportant (noise only)',
                                'Unimportant'),
             'added': ('Added', 'Added', 'Added'),
             'deleted': ('Deleted', 'Deleted', 'Deleted'),
             'identical': ('Identical', 'Identical', 'Identical'),
             'error': ('Error', 'Error — NOT compared', 'NOT compared')})

    def test_worst_verdict_ranks_and_ties(self):
        from compare_tool.view_model import worst_verdict
        self.assertEqual(worst_verdict([]), 'identical')
        self.assertEqual(worst_verdict(['identical', 'comment-only']), 'comment-only')
        self.assertEqual(worst_verdict(['comment-only', 'ignorable-only']), 'ignorable-only')
        self.assertEqual(worst_verdict(['added', 'real-change', 'error']), 'error')
        # an uncompared path outranks a real change, which outranks noise
        self.assertEqual(worst_verdict(['real-change', 'ignorable-only']), 'real-change')
        # no ties: the answer never depends on the order the children are met
        self.assertEqual(worst_verdict(['deleted', 'added']), 'deleted')
        self.assertEqual(worst_verdict(['added', 'deleted']), 'deleted')
        from compare_tool.view_model import VERDICT_PRIORITY
        self.assertEqual(len(set(VERDICT_PRIORITY.values())), len(VERDICT_PRIORITY))

    def test_report_and_viewer_aggregate_a_mixed_folder_the_same_way(self):
        import itertools
        from compare_tool.qtviewer.tree import build_nodes
        from compare_tool.report import _agg_status
        from compare_tool.view_model import VERDICT_PRIORITY, worst_verdict
        verdicts = sorted(VERDICT_PRIORITY)
        for combo in itertools.product(verdicts, repeat=3):
            # one file at the top, one in a folder, one in a nested folder
            results = {'a.c': {'status': combo[0]},
                       'sub/b.c': {'status': combo[1]},
                       'sub/deep/c.c': {'status': combo[2]}}
            tree = {'a.c': 'a.c', 'sub/': {'b.c': 'sub/b.c',
                                           'deep/': {'c.c': 'sub/deep/c.c'}}}
            expected = worst_verdict(combo)
            self.assertEqual(_agg_status(tree['sub/'], results),
                             worst_verdict(combo[1:]), combo)
            self.assertEqual(_agg_status(tree, results), expected, combo)
            nodes = {n.name: n for n in build_nodes(results)}
            self.assertEqual(nodes['sub'].status, worst_verdict(combo[1:]), combo)
            self.assertEqual(worst_verdict(n.status for n in nodes.values()),
                             expected, combo)
