"""The one filter language of the Files tree, Code Check and the HTML report.

The shared vectors in `tests/data/search_query_vectors.json` are the contract:
the report's JavaScript port runs the same file (test_search_query_js.py), so
the two implementations cannot drift apart unnoticed.
"""

import json
import unittest
from pathlib import Path

from compare_tool.messages import Message
from compare_tool.search_query import ALL_KEYS, parse

VECTORS = Path(__file__).resolve().parent / 'data' / 'search_query_vectors.json'


def load_vectors():
    return json.loads(VECTORS.read_text(encoding='utf-8'))


def _fields(raw):
    return {k: frozenset(v) if isinstance(v, list) else v for k, v in raw.items()}


class VectorTest(unittest.TestCase):
    def test_vectors(self):
        vectors = load_vectors()
        self.assertGreater(len(vectors), 50)
        for vector in vectors:
            with self.subTest(query=vector['query'], fields=vector['fields']):
                allowed = vector.get('allowed_keys')
                query = parse(vector['query'], allowed_keys=allowed)
                self.assertEqual(query.matches(_fields(vector['fields'])), vector['expected'])
                self.assertEqual([str(p) for p in query.problems], vector['problems'])


class GrammarTest(unittest.TestCase):
    def test_empty_and_whitespace_queries_match_everything(self):
        for text in ('', '   ', '\t'):
            query = parse(text)
            self.assertTrue(query.empty)
            self.assertTrue(query.matches({}))
            self.assertEqual(query.problems, [])

    def test_a_query_of_only_bad_tokens_is_empty_and_reports_them(self):
        query = parse('foo:bar status:nope')
        self.assertTrue(query.empty)
        self.assertEqual(len(query.problems), 2)
        self.assertTrue(query.matches({'text': 'anything'}))

    def test_problems_are_translatable_messages(self):
        problem = parse('foo:x').problems[0]
        self.assertIsInstance(problem, Message)
        self.assertEqual(problem.template, 'Unknown key "{}:"')
        self.assertEqual(problem.values, ('foo',))

    def test_keys_used_lists_valid_keys_only(self):
        query = parse('status:added -ext:c foo:x model: path:a')
        self.assertEqual(query.keys_used, frozenset({'status', 'ext', 'path'}))

    def test_disallowed_key_is_dropped_not_matched(self):
        query = parse('result:FAIL', allowed_keys={'status'})
        self.assertTrue(query.empty)
        self.assertEqual([p.template for p in query.problems], ['"{}:" is not available here'])

    def test_allowed_keys_must_be_known(self):
        with self.assertRaises(ValueError):
            parse('x', allowed_keys={'colour'})

    def test_all_keys(self):
        self.assertEqual(ALL_KEYS, frozenset(
            {'status', 'ext', 'path', 'model', 'result', 'type', 'file'}))

    def test_text_terms_are_the_positive_bare_values(self):
        query = parse('Foo "a b" -bar *.c status:added x OR y')
        self.assertEqual(query.text_terms, ('foo', 'a b', 'x', 'y'))

    def test_wanted_lists_values_asked_for_by_positive_keys(self):
        query = parse('result:IGNORED,fail -result:WARN x OR result:SKIPPED')
        self.assertEqual(query.wanted('result'), frozenset({'IGNORED', 'FAIL', 'SKIPPED'}))
        self.assertEqual(query.wanted('status'), frozenset())

    def test_moved_field_accepts_bool_like_strings_only_as_one(self):
        query = parse('status:moved')
        self.assertTrue(query.matches({'moved': '1'}))
        self.assertFalse(query.matches({'moved': ''}))
        self.assertFalse(query.matches({}))

    def test_missing_fields_never_match_a_positive_key(self):
        self.assertFalse(parse('model:a').matches({'text': 'a'}))
        self.assertTrue(parse('-model:a').matches({'text': 'a'}))


if __name__ == '__main__':
    unittest.main()
