"""The report's JavaScript port of search_query runs the shared vectors.

The parser is cut out of a rendered report (between /*sq:begin*/ and
/*sq:end*/), so what is tested is what ships. Needs `node` on PATH; without it
the test is skipped and says so.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from compare_tool.report import build_report
from compare_tool.scanner import scan

HERE = Path(__file__).resolve().parent
VECTORS = HERE / 'data' / 'search_query_vectors.json'
DEMO = HERE / 'fixtures' / 'demo'

RUNNER = r"""
var fs = require('fs');
var vectors = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
var out = [];
for (var i = 0; i < vectors.length; i++) {
  var v = vectors[i];
  var q = sqParse(v.query, v.allowed_keys);
  out.push({matches: sqMatch(q, v.fields), problems: q.problems, terms: q.textTerms});
}
process.stdout.write(JSON.stringify(out));
"""


def parser_js(page):
    start, end = page.index('/*sq:begin*/'), page.index('/*sq:end*/')
    return page[start:end + len('/*sq:end*/')]


class TestSearchQueryJs(unittest.TestCase):
    def test_js_port_agrees_with_the_vectors(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node not available')
        page = build_report(scan(DEMO / 'old', DEMO / 'new'), DEMO / 'old', DEMO / 'new')
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'run.js'
            script.write_text(parser_js(page) + RUNNER, encoding='utf-8')
            done = subprocess.run([node, str(script), str(VECTORS)], capture_output=True,
                                  text=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        got = json.loads(done.stdout)
        vectors = json.loads(VECTORS.read_text(encoding='utf-8'))
        from compare_tool.search_query import parse
        self.assertEqual(len(got), len(vectors))
        for vector, result in zip(vectors, got):
            with self.subTest(query=vector['query'], fields=vector['fields']):
                self.assertEqual(result['matches'], vector['expected'])
                self.assertEqual(result['problems'], vector['problems'])
                py = parse(vector['query'], allowed_keys=vector.get('allowed_keys'))
                self.assertEqual(tuple(result['terms']), py.text_terms)


if __name__ == '__main__':
    unittest.main()
