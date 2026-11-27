"""User noise rules grouped by file format (``compare_tool.userrules``).

The built-in rules already fold Embedded Coder churn, so these tests use a
TargetLink-style ``<TL-CHECKSUM>`` element the built-in rules do not know, to
prove the user rule is what does the work. Every guard keeps a real change next
to the ignored region real."""

import json
import tempfile
import unittest
from functools import partial
from pathlib import Path

from compare_tool import c_rules, userrules
from compare_tool.diff_engine import _shadow, compare_pair
from compare_tool.userrules import RuleLayer


def kinds(result):
    return [h['kind'] for h in result['hunks']]


def fmt(rules, masks=('*',), name='All files', enabled=True):
    return {'name': name, 'masks': list(masks), 'enabled': enabled, 'rules': rules}


def doc(*formats):
    return {'version': 2, 'file_formats': list(formats)}


def rules_of(*formats, label='project'):
    """Compile v2 format items the way the CLI does."""
    parsed, warnings = userrules.parse_document(doc(*formats), strict=True)
    compiled, more = userrules.compile_layers([RuleLayer('project', label, parsed)])
    assert not warnings and not more, (warnings, more)
    return compiled


def _write(data):
    path = Path(tempfile.mkdtemp()) / 'rules.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


AX_OLD = '<X>\n<TL-CHECKSUM>aaaa</TL-CHECKSUM>\n<SHORT-NAME>Ctrl</SHORT-NAME>\n</X>\n'
AX_NEW = '<X>\n<TL-CHECKSUM>bbbb</TL-CHECKSUM>\n<SHORT-NAME>Ctrl</SHORT-NAME>\n</X>\n'
CHECKSUM = {'name': 'tl-checksum', 'type': 'replace',
            'pattern': r'<TL-CHECKSUM>[^<]*</TL-CHECKSUM>',
            'replacement': '<TL-CHECKSUM></TL-CHECKSUM>'}
SHADOW = partial(_shadow, ruleset='c')


class TestDocuments(unittest.TestCase):
    def test_v2_round_trips_through_to_document(self):
        formats, warnings = userrules.parse_document(doc(
            fmt([CHECKSUM, {'name': 'banner', 'type': 'line', 'pattern': '^// gen'},
                 {'name': 'tool', 'type': 'block', 'start': 'BEGIN', 'end': 'END',
                  'enabled': False}], masks=['*.arxml', '*.xml'], name='AUTOSAR')), strict=True)
        self.assertEqual(warnings, [])
        again, _ = userrules.parse_document(userrules.to_document(formats), strict=True)
        self.assertEqual(again, formats)
        self.assertEqual(formats[0].rules[2].enabled, False)

    def test_legacy_files_apply_in_exactly_the_legacy_order(self):
        legacy = [
            {'name': 'a', 'pattern': 'x', 'extensions': ['.c']},
            {'name': 'b', 'pattern': 'y', 'extensions': ['.h']},
            {'name': 'c', 'pattern': 'z', 'extensions': ['.c']},
            {'name': 'd', 'pattern': 'w'},
        ]
        for data in (legacy, {'rules': legacy}):
            formats, warnings = userrules.parse_document(data, strict=True)
            self.assertEqual(warnings, [])
            self.assertEqual([(f.name, f.masks, [r.name for r in f.rules]) for f in formats],
                             [('*.c', ('*.c',), ['a']), ('*.h', ('*.h',), ['b']),
                              ('*.c (2)', ('*.c',), ['c']), ('All files', ('*',), ['d'])])
        compiled, _ = userrules.compile_layers([RuleLayer('project', 'p', formats)])
        self.assertEqual([r.name for r in compiled], ['a', 'b', 'c', 'd'])

    def test_legacy_extensions_group_by_set_and_normalise(self):
        formats, _ = userrules.parse_document(
            [{'name': 'a', 'pattern': 'x', 'extensions': ['H', '.c']},
             {'name': 'b', 'pattern': 'y', 'extensions': ['.c', 'h']}], strict=True)
        self.assertEqual(len(formats), 1)
        self.assertEqual(formats[0].masks, ('*.c', '*.h'))
        self.assertEqual(formats[0].name, '*.c;*.h')

    def test_strict_raises_and_lenient_warns_per_item(self):
        bad = [
            ({'name': 'a', 'pattern': 'x'}, {'name': 'a', 'pattern': 'y'}),         # duplicate name
            ({'name': 'a', 'pattern': '(['},),                                      # bad regex
            ({'name': 'a', 'pattern': '.*'},),                                      # matches ''
            ({'name': 'a', 'pattern': 'x', 'colour': 'red'},),                      # unknown field
            ({'name': 'a', 'type': 'line', 'pattern': 'x', 'replacement': 'y'},),   # type/field mismatch
            ({'name': 'a', 'type': 'block', 'start': 'x'},),                        # missing end
            ({'name': 'a', 'pattern': 'x', 'replacement': 'a\nb'},),                # newline
            ({'name': 'a', 'type': 'weird', 'pattern': 'x'},),                      # unknown type
        ]
        for rules in bad:
            with self.subTest(rules=rules):
                data = doc(fmt(list(rules)))
                with self.assertRaises(ValueError):
                    userrules.parse_document(data, strict=True)
                formats, warnings = userrules.parse_document(data, strict=False)
                self.assertTrue(warnings)
                self.assertLessEqual(len(formats[0].rules), 1)
        for masks in (['*/x.c'], ['a\\b'], [], [''], 'x'):
            with self.subTest(masks=masks):
                data = doc({'name': 'f', 'masks': masks, 'rules': []})
                with self.assertRaises(ValueError):
                    userrules.parse_document(data, strict=True)
                self.assertEqual(userrules.parse_document(data, strict=False)[0], ())
        twice = doc(fmt([], name='same'), fmt([], name='same'))
        with self.assertRaises(ValueError):
            userrules.parse_document(twice, strict=True)

    def test_structural_errors_always_raise(self):
        for data in ('text', 3, {'nothing': 1}, {'version': 2}, {'version': 3, 'file_formats': []},
                     {'version': 2, 'file_formats': {}}, {'version': 2, 'file_formats': [], 'x': 1},
                     {'rules': 'x'}):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    userrules.parse_document(data, strict=False)

    def test_unreadable_or_non_json_file_raises(self):
        path = Path(tempfile.mkdtemp()) / 'r.json'
        path.write_text('not json {', encoding='utf-8')
        with self.assertRaises(ValueError):
            userrules.load(path)
        self.assertEqual(userrules.load(_write(doc(fmt([CHECKSUM]))))[1], [])

    def test_validate_formats_is_strict(self):
        self.assertEqual(len(userrules.validate_formats([fmt([CHECKSUM])])), 1)
        with self.assertRaises(ValueError):
            userrules.validate_formats([fmt([{'name': 'a', 'pattern': '(['}])])
        with self.assertRaises(ValueError):
            userrules.validate_formats({})


class TestLayers(unittest.TestCase):
    def layer(self, label, *formats):
        parsed, _ = userrules.parse_document(doc(*formats), strict=True)
        return RuleLayer(label.split()[0], label, parsed)

    def test_global_rules_come_first_and_masks_match_names_case_insensitively(self):
        glob = self.layer('settings', fmt([CHECKSUM], masks=['*.ARXML'], name='A'))
        proj = self.layer('project', fmt([{'name': 'p', 'pattern': 'zz'}], name='B'))
        rules, warnings = userrules.compile_layers([glob, proj])
        self.assertEqual([r.name for r in rules], ['tl-checksum', 'p'])
        self.assertEqual(warnings, [])
        self.assertTrue(rules[0].applies_to('dir/Model.arxml'))
        self.assertTrue(rules[0].applies_to('dir\\model.ArXml'))
        self.assertFalse(rules[0].applies_to('model.c'))
        self.assertTrue(rules[1].applies_to('anything'))

    def test_disabled_formats_and_rules_are_not_compiled(self):
        off = {'name': 'off', 'type': 'replace', 'pattern': 'x', 'enabled': False}
        layer = self.layer('settings', fmt([off, CHECKSUM]), fmt([dict(CHECKSUM, name='other')], enabled=False, name='N'))
        rules, _ = userrules.compile_layers([layer])
        self.assertEqual([r.name for r in rules], ['tl-checksum'])

    def test_identical_duplicate_is_dropped_and_a_conflict_is_a_warning(self):
        a = self.layer('settings', fmt([CHECKSUM]))
        same = self.layer('project', fmt([CHECKSUM]))
        other = self.layer('project', fmt([dict(CHECKSUM, pattern='different')]))
        rules, warnings = userrules.compile_layers([a, same])
        self.assertEqual((len(rules), warnings), (1, []))
        rules, warnings = userrules.compile_layers([a, other])
        self.assertEqual(len(rules), 1)
        self.assertEqual(warnings, ["rule 'tl-checksum' from project skipped: "
                                    "the name is already used by settings"])

    def test_describe_has_the_type_fields(self):
        rule = rules_of(fmt([{'name': 'b', 'type': 'block', 'start': 's', 'end': 'e'}],
                            masks=['*.c'], name='C'))[0]
        self.assertEqual(userrules.describe(rule), {
            'name': 'b', 'type': 'block', 'format': 'C', 'masks': ['*.c'],
            'source': 'project', 'start': 's', 'end': 'e'})


class TestEngine(unittest.TestCase):
    def test_replace_keeps_the_line_count_and_blanks_the_value(self):
        rules = rules_of(fmt([CHECKSUM]))
        text, masked = userrules.run_rules(AX_OLD, 'f.arxml', rules)
        self.assertNotIn('aaaa', text)
        self.assertEqual((text.count('\n'), masked), (AX_OLD.count('\n'), set()))

    def test_a_rule_for_another_mask_does_nothing_and_no_rules_is_a_no_op(self):
        rules = rules_of(fmt([CHECKSUM], masks=['*.arxml']))
        self.assertEqual(userrules.run_rules(AX_OLD, 'f.c', rules), (AX_OLD, set()))
        self.assertEqual(userrules.run_rules(AX_OLD, 'f.arxml', ()), (AX_OLD, set()))

    def test_line_rule_blanks_only_non_empty_matches(self):
        rules = rules_of(fmt([{'name': 'l', 'type': 'line', 'pattern': r'^// stamp'}]))
        _, masked = userrules.run_rules('int a = 1;\n// stamp 1\nint b = 2;\nint c = 3;\n',
                                        'x.c', rules)
        self.assertEqual(masked, {1})
        rules = rules_of(fmt([{'name': 'w', 'type': 'line', 'pattern': r'\b'}]))
        _, masked = userrules.run_rules('a\nb\n', 'x.c', rules)
        self.assertEqual(masked, set())      # \b matches the empty string only

    def block(self, text):
        rule = rules_of(fmt([{'name': 'blk', 'type': 'block', 'start': 'BEGIN', 'end': 'END'}]))
        skips = []
        _, masked = userrules.run_rules(text, 'x.c', rule, None, skips)
        return masked, skips

    def test_block_masks_only_between_markers_and_never_the_markers(self):
        masked, skips = self.block('a\nBEGIN\nx\ny\nEND\nb\nBEGIN\nz\nEND\n')
        self.assertEqual((sorted(masked), skips), ([2, 3, 7], []))

    def test_each_block_error_gives_its_exact_reason_and_masks_nothing(self):
        cases = {
            'a\nEND\nb\nc\nd\n': 'end marker on line 2 has no start marker',
            'a\nBEGIN\nb\nBEGIN\nc\nEND\n': 'start marker on line 4 is inside the block opened on line 2',
            'a\nb\nBEGIN\nc\nd\n': 'start marker on line 3 has no end marker',
        }
        for text, reason in cases.items():
            with self.subTest(reason=reason):
                masked, skips = self.block(text)
                self.assertEqual((masked, skips), (set(), [('blk', reason)]))

    def test_equal_start_and_end_markers_toggle(self):
        rule = rules_of(fmt([{'name': 't', 'type': 'block', 'start': '---', 'end': '---'}]))
        _, masked = userrules.run_rules('a\n---\nx\n---\nb\n', 'x.c', rule)
        self.assertEqual(masked, {2})

    def test_share_guard_skips_a_big_line_rule_on_a_long_file_not_a_stamp_file(self):
        rules = rules_of(fmt([{'name': 'most', 'type': 'line', 'pattern': 'x'}]))
        skips = []
        _, masked = userrules.run_rules('x\nx\nx\ny\n', 'f.c', rules, None, skips)
        self.assertEqual(masked, set())
        self.assertEqual(skips[0][0], 'most')
        self.assertTrue(skips[0][1].startswith('would ignore 75% of the file'))
        skips = []
        _, masked = userrules.run_rules('x\nx\n', 'f.c', rules, None, skips)   # 2 lines: a stamp file
        self.assertEqual((masked, skips), ({0, 1}, []))

    def test_replace_share_and_line_count_guards(self):
        rules = rules_of(fmt([{'name': 'all', 'pattern': '.+'}, {'name': 'nl', 'pattern': r'\n'}]))
        skips = []
        text = 'aa\nbb\ncc\n'
        self.assertEqual(userrules.run_rules(text, 'f.c', rules, None, skips)[0], text)
        self.assertEqual([s[0] for s in skips], ['all', 'nl'])
        self.assertIn('would change the line count', skips[1][1])

    def test_containment_guard_names_the_first_reread_line_and_value_edits_pass(self):
        eat = rules_of(fmt([{'name': 'eat', 'pattern': r'\*/'}]))
        text = '/* note */\nint a = 1;\nint b = 2;\nint c = 3;\n'
        skips = []
        out, _ = userrules.run_rules(text, 'x.c', eat, SHADOW, skips)
        self.assertEqual(out, text)
        self.assertEqual(skips, [('eat', 'would change how comments or strings are read on line 1')])
        value = rules_of(fmt([{'name': 'v', 'pattern': r'id \d+', 'replacement': 'id N'}]))
        for line in ('/* id 123 */', 'int id_x = "id 7";'):
            text = line + '\nint a = 1;\nint b = 2;\n'
            skips = []
            out, _ = userrules.run_rules(text, 'x.c', value, SHADOW, skips)
            self.assertEqual(skips, [], line)
            self.assertNotEqual(out, text, line)

    def test_truth_shadow_blanks_masked_lines_by_raw_index_and_keeps_markers(self):
        rule = rules_of(fmt([{'name': 'blk', 'type': 'block', 'start': 'BEGIN', 'end': 'END'}]))
        text = 'int a;\n/* BEGIN */\nint b;\n/* END */\nint c;\n'
        out = userrules.truth_shadow(text, 'x.c', rule, SHADOW)
        lines = out.split('\n')
        self.assertEqual(len(lines), text.count('\n') + 1)
        self.assertEqual(lines[2], '')
        self.assertIn('int a;', lines[0])

    def test_variant_lines_use_the_same_guards(self):
        rule = rules_of(fmt([CHECKSUM]))[0]
        lines = userrules.variant_lines(AX_OLD, 'f.arxml', rule, SHADOW, c_rules.collapse_ws)
        self.assertEqual(len(lines), AX_OLD.count('\n') + 1)
        self.assertNotIn('aaaa', '\n'.join(lines))

    def test_preview_reports_indexes_and_the_guard_reason(self):
        spec = userrules._spec('l', 'line', pattern='x')
        self.assertEqual(userrules.preview(spec, 'a\nx\nb\n'), {'lines': [2], 'reason': None})
        self.assertEqual(userrules.preview(userrules._spec('l', 'line', pattern='x'),
                                           'x\nx\nx\ny\n')['lines'], [])
        block = userrules._spec('b', 'block', start='BEGIN', end='END')
        result = userrules.preview(block, 'BEGIN\nx\n')
        self.assertEqual(result, {'lines': [], 'reason': 'start marker on line 1 has no end marker'})
        replace = userrules._spec('r', 'replace', pattern='aaaa', replacement='A')
        self.assertEqual(userrules.preview(replace, 'k\naaaa\n'), {'lines': [2], 'reason': None})

    def test_compare_pair_without_rules_is_the_same_as_before(self):
        self.assertEqual(compare_pair(AX_OLD, AX_NEW, 'f.arxml')['status'], 'real-change')


def c_text(*lines):
    return '\n'.join(('int a;',) + lines + ('int b;', 'int c;')) + '\n'


BUILD = {'name': 'build', 'type': 'replace', 'pattern': r'BUILD \d+', 'replacement': 'BUILD N'}
STAMP = {'name': 'stamp', 'type': 'line', 'pattern': r'^#pragma stamp'}
TOOL = {'name': 'tool', 'type': 'block', 'start': r'^TOOL_BEGIN', 'end': r'^TOOL_END'}


class TestEngineIntegration(unittest.TestCase):
    """compare_pair with rules: a rule-only difference is ignorable-only, and a
    real change beside the ignored region stays real."""

    def pair(self, old, new, *rules, path='x.c'):
        return compare_pair(old, new, path, rules_of(fmt(list(rules))) if rules else ())

    def test_each_type_folds_its_own_noise_as_custom_with_the_rule_name(self):
        cases = [
            (BUILD, c_text('#define BUILD 111'), c_text('#define BUILD 222')),
            (STAMP, c_text('#pragma stamp 1'), c_text('#pragma stamp 2')),
            (TOOL, c_text('TOOL_BEGIN', 'x = 1;', 'TOOL_END'), c_text('TOOL_BEGIN', 'x = 2;', 'TOOL_END')),
        ]
        for rule, old, new in cases:
            with self.subTest(rule=rule['name']):
                self.assertEqual(self.pair(old, new)['status'], 'real-change')
                result = self.pair(old, new, rule)
                self.assertEqual(result['status'], 'ignorable-only')
                self.assertEqual([(h['kind'], h.get('rule')) for h in result['hunks']],
                                 [('custom', rule['name'])])
                self.assertNotIn('rule_skips', result)

    def test_a_real_change_next_to_the_ignored_region_stays_real(self):
        cases = [
            (BUILD, ('#define BUILD 111',), ('#define BUILD 222',)),
            (STAMP, ('#pragma stamp 1',), ('#pragma stamp 2',)),
            (TOOL, ('TOOL_BEGIN', 'x = 1;', 'TOOL_END'), ('TOOL_BEGIN', 'x = 2;', 'TOOL_END')),
        ]
        for rule, old, new in cases:
            for where in ('before', 'after'):
                with self.subTest(rule=rule['name'], where=where):
                    o, n = c_text(*old), c_text(*new)
                    if where == 'before':
                        o, n = o.replace('int a;', 'int a = 1;'), n.replace('int a;', 'int a = 2;')
                    else:
                        o, n = o.replace('int c;', 'int c = 1;'), n.replace('int c;', 'int c = 2;')
                    result = self.pair(o, n, rule)
                    self.assertEqual(result['status'], 'real-change')
                    self.assertIn('real', kinds(result))
                    self.assertIn('custom', kinds(result))

    def test_a_changed_block_marker_is_a_real_change(self):
        result = self.pair(c_text('TOOL_BEGIN', 'x = 1;', 'TOOL_END'),
                           c_text('TOOL_BEGIN 2', 'x = 1;', 'TOOL_END'), TOOL)
        self.assertEqual(result['status'], 'real-change')
        self.assertIn('real', kinds(result))

    def test_unpaired_markers_skip_the_rule_for_that_side_with_the_exact_reason(self):
        closed = c_text('TOOL_BEGIN', 'x = 1;', 'TOOL_END')
        cases = {
            c_text('TOOL_BEGIN', 'x = 2;'): 'start marker on line 2 has no end marker',
            c_text('TOOL_END', 'x = 2;'): 'end marker on line 2 has no start marker',
            c_text('TOOL_BEGIN', 'TOOL_BEGIN', 'x = 2;', 'TOOL_END'):
                'start marker on line 3 is inside the block opened on line 2',
        }
        for new, reason in cases.items():
            with self.subTest(reason=reason):
                result = self.pair(closed, new, TOOL)
                self.assertEqual(result['status'], 'real-change')
                self.assertEqual(result['rule_skips'],
                                 [{'rule': 'tool', 'side': 'CURRENT', 'reason': reason}])
                self.assertIn("custom rule 'tool' not applied to CURRENT: " + reason, result['notes'])

    def test_skips_list_baseline_first(self):
        result = self.pair(c_text('TOOL_BEGIN', 'x = 1;'), c_text('TOOL_BEGIN', 'x = 2;'), TOOL)
        self.assertEqual([s['side'] for s in result['rule_skips']], ['BASELINE', 'CURRENT'])

    def test_adjacent_hunks_of_two_rules_are_not_merged(self):
        old = c_text('#pragma stamp 1', '#define BUILD 111')
        new = c_text('#pragma stamp 2', '#define BUILD 222')
        result = self.pair(old, new, STAMP, BUILD)
        self.assertEqual(result['status'], 'ignorable-only')
        self.assertEqual([(h['kind'], h['rule']) for h in result['hunks']],
                         [('custom', 'stamp'), ('custom', 'build')])

    def test_rules_named_comment_or_real_cannot_fake_those_categories(self):
        for name in ('comment', 'real'):
            with self.subTest(name=name):
                result = self.pair(c_text('#define BUILD 1'), c_text('#define BUILD 2'),
                                   dict(BUILD, name=name))
                self.assertEqual(result['status'], 'ignorable-only')   # never comment-only
                self.assertEqual([(h['kind'], h['rule']) for h in result['hunks']],
                                 [('custom', name)])

    def test_a_replace_that_eats_a_comment_end_keeps_the_next_change_real(self):
        eat = {'name': 'eat', 'type': 'replace', 'pattern': r'\*/'}
        old = '/* note */\nint a = 1;\nint b = 2;\nint c = 3;\n'
        new = old.replace('int b = 2;', 'int b = 9;')
        result = self.pair(old, new, eat)
        self.assertEqual(result['status'], 'real-change')
        self.assertIn('real', kinds(result))
        self.assertEqual([s['reason'] for s in result['rule_skips']],
                         ['would change how comments or strings are read on line 1'] * 2)

    def test_a_replace_that_changes_delimiters_on_its_own_line_is_skipped(self):
        # `/* id 123 */ foo();` -> `/* id  foo();` would turn the code into a comment
        old = '/* id 123 */ foo();\n/* next */\nint a = 1;\n'
        new = '/* id 124 */ launch_missile();\n/* next */\nint a = 1;\n'
        eat = {'name': 'eat', 'type': 'replace', 'pattern': r'\d+ \*/'}
        result = self.pair(old, new, eat)
        self.assertEqual(result['status'], 'real-change')
        self.assertEqual([(s['rule'], s['side']) for s in result['rule_skips']],
                         [('eat', 'BASELINE'), ('eat', 'CURRENT')])
        self.assertIn('line 1', result['rule_skips'][0]['reason'])
        # a zero-width pattern that inserts a comment opener is refused the same way
        opener = {'name': 'open', 'type': 'replace', 'pattern': r'(?=launch)', 'replacement': '//'}
        result = self.pair(old, new, opener)
        self.assertEqual(result['status'], 'real-change')
        self.assertTrue(result['rule_skips'])
        # a balanced rewrite of a comment or string still works
        value = {'name': 'v', 'type': 'replace', 'pattern': r'id \d+', 'replacement': 'id N'}
        result = self.pair('/* id 1 */ int a;\nint b;\nint c;\n',
                           '/* id 2 */ int a;\nint b;\nint c;\n', value)
        self.assertNotIn('rule_skips', result)

    def test_names_must_be_printable(self):
        for name in ('a\nb', 'a\x1b[31m'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    userrules.rule_spec({'name': name, 'pattern': 'x1'})
                with self.assertRaises(ValueError):
                    userrules.validate_formats([{'name': name, 'masks': ['*'], 'rules': []}])

    def test_the_share_guard_counts_code_not_comment_banners(self):
        banner = '/* generated by\n * the tool\n * do not edit */\n'
        old, new = banner + 'x = 1; y = 2;\n', banner + 'x = 7; y = 9;\n'
        semi = {'name': 'semi', 'type': 'line', 'pattern': ';'}
        result = self.pair(old, new, semi)
        self.assertEqual(result['status'], 'real-change')
        self.assertIn('would ignore', result['rule_skips'][0]['reason'])
        digits = {'name': 'digits', 'type': 'replace', 'pattern': r'\d', 'replacement': '0'}
        result = self.pair(old, new, digits)
        self.assertEqual(result['status'], 'real-change')
        self.assertIn('would rewrite', result['rule_skips'][0]['reason'])

    def test_no_rules_changes_nothing(self):
        old, new = c_text('#define BUILD 111'), c_text('#define BUILD 222')
        self.assertEqual(compare_pair(old, new, 'x.c'), compare_pair(old, new, 'x.c', ()))
        self.assertNotIn('rule_skips', compare_pair(old, new, 'x.c'))
        self.assertEqual(kinds(compare_pair(old, new, 'x.c')), ['real'])

    def test_masks_match_the_file_name_only(self):
        rules = rules_of(fmt([BUILD], masks=['*.h']))
        old, new = c_text('#define BUILD 111'), c_text('#define BUILD 222')
        self.assertEqual(compare_pair(old, new, 'x.c', rules)['status'], 'real-change')
        self.assertEqual(compare_pair(old, new, 'dir/x.h', rules)['status'], 'ignorable-only')


if __name__ == '__main__':
    unittest.main()
