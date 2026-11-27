"""What a source is and how it becomes a folder (``compare_tool.sources``)."""

import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from test_gitsource import _git, _git_available

from compare_tool import sources
from compare_tool.sources import FOLDER, GIT, ZIP, SourceSpec


def _commit(root, message):
    _git(root, 'add', '-A')
    env = dict(os.environ, GIT_AUTHOR_DATE='2025-01-02T12:00:00+00:00',
               GIT_COMMITTER_DATE='2025-01-02T12:00:00+00:00')
    subprocess.run(['git', '-C', str(root), 'commit', '-qm', message], check=True, env=env)


class _Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def make_zip(self, name='drop.zip'):
        archive = self.dir / name
        with zipfile.ZipFile(archive, 'w') as out:
            out.writestr('gen/model.c', 'int limit = 1;\n')
        return archive


@unittest.skipUnless(_git_available(), 'git not installed')
class TestWithRepo(_Base):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / 'repo'
        gen = self.repo / 'gen'
        gen.mkdir(parents=True)
        _git(self.repo, 'init', '-qb', 'main')
        _git(self.repo, 'config', 'user.name', 'Demo')
        _git(self.repo, 'config', 'user.email', 'demo@example.com')
        (gen / 'model.c').write_text('int limit = 1;\n', encoding='utf-8')
        _commit(self.repo, 'first')
        (gen / 'model.c').write_text('int limit = 2;\n', encoding='utf-8')
        _commit(self.repo, 'second')
        self.gen = str(gen)

    def classify(self, current, baseline, prefer=(None, None)):
        return sources.classify_pair(current, baseline, prefer)

    def test_folder_zip_and_errors(self):
        archive = self.make_zip()
        folder, zipped = self.classify(self.gen, str(archive))
        self.assertEqual(folder.chosen, SourceSpec(FOLDER, os.path.abspath(self.gen)))
        self.assertEqual(zipped.chosen.kind, ZIP)
        plain = self.dir / 'plain.txt'
        plain.write_text('x', encoding='utf-8')
        _, bad = self.classify(self.gen, str(plain))
        self.assertIsNone(bad.chosen)
        self.assertIn('not a folder or a readable ZIP', bad.error)
        _, missing = self.classify(self.gen, str(self.dir / 'nope'))
        self.assertIsNone(missing.chosen)
        self.assertIn('Not a folder, ZIP or Git revision', missing.error)

    def test_a_revision_is_read_from_the_folder_in_the_other_field(self):
        current, baseline = self.classify(self.gen, 'HEAD~1')
        self.assertEqual(baseline.chosen, SourceSpec(GIT, os.path.abspath(self.gen), 'HEAD~1'))
        self.assertEqual(baseline.error, '')
        swapped, other = self.classify('HEAD~1', self.gen)
        self.assertEqual(swapped.chosen.kind, GIT)
        self.assertEqual(other.chosen.kind, FOLDER)

    def test_a_folder_named_like_a_branch_is_ambiguous_and_the_path_wins(self):
        named = self.dir / 'main'
        named.mkdir()
        old = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, old)
        _, baseline = self.classify(self.gen, 'main')
        self.assertTrue(baseline.ambiguous)
        self.assertEqual(baseline.chosen.kind, FOLDER)
        _, flipped = self.classify(self.gen, 'main', prefer=(None, GIT))
        self.assertEqual(flipped.chosen.kind, GIT)
        self.assertEqual(flipped.candidates, baseline.candidates)

    def test_a_revision_needs_a_repository_folder_in_the_other_field(self):
        archive = self.make_zip()
        elsewhere = self.dir / 'elsewhere'
        elsewhere.mkdir()
        for other in (str(archive), str(elsewhere), ''):
            with self.subTest(other=other):
                _, baseline = self.classify(other, 'HEAD~1')
                self.assertIsNone(baseline.chosen)
                self.assertIn('needs a folder inside a Git repository', baseline.error)
        current, baseline = self.classify('HEAD', 'HEAD~1')
        self.assertTrue(current.error and baseline.error)

    def test_unknown_revision_is_an_error(self):
        _, baseline = self.classify(self.gen, 'no-such-rev')
        self.assertIsNone(baseline.chosen)
        self.assertIn('no-such-rev', baseline.error)

    def test_resolve_git_at_a_revision_and_for_a_folder_deleted_from_the_work_tree(self):
        scratch = self.dir / 'scratch'
        old = sources.resolve(SourceSpec(GIT, self.gen, 'HEAD~1'), scratch)
        self.assertEqual((old.root / 'model.c').read_text(encoding='utf-8'), 'int limit = 1;\n')
        self.assertTrue(old.temporary)
        self.assertEqual(old.commit.subject, 'first')
        gone = Path(self.gen)
        for child in gone.iterdir():
            child.unlink()
        gone.rmdir()
        again = sources.resolve(SourceSpec(GIT, self.gen, 'HEAD'), scratch)
        self.assertEqual((again.root / 'model.c').read_text(encoding='utf-8'), 'int limit = 2;\n')

    def test_resolve_git_failures_are_source_errors(self):
        scratch = self.dir / 'scratch'
        with self.assertRaises(sources.SourceError):
            sources.resolve(SourceSpec(GIT, self.gen, 'no-such-rev'), scratch)
        outside = self.dir / 'outside'
        outside.mkdir()
        with self.assertRaises(sources.SourceError):
            sources.resolve(SourceSpec(GIT, str(outside), 'HEAD'), scratch)

    def test_previous_generation(self):
        commit = sources.previous_generation(self.gen)
        self.assertEqual(commit.subject, 'first')
        solo = self.dir / 'solo'
        (solo / 'gen').mkdir(parents=True)
        _git(solo, 'init', '-qb', 'main')
        _git(solo, 'config', 'user.name', 'Demo')
        _git(solo, 'config', 'user.email', 'demo@example.com')
        (solo / 'gen' / 'a.c').write_text('x\n', encoding='utf-8')
        _commit(solo, 'only')
        self.assertIsNone(sources.previous_generation(str(solo / 'gen')))


class TestWithoutRepo(_Base):
    def test_resolve_folder_and_zip(self):
        scratch = self.dir / 'scratch'
        folder = self.dir / 'f'
        folder.mkdir()
        self.assertEqual(sources.resolve(SourceSpec(FOLDER, str(folder)), scratch).root, folder)
        resolved = sources.resolve(SourceSpec(ZIP, str(self.make_zip())), scratch)
        self.assertTrue(resolved.temporary)
        self.assertEqual((resolved.root / 'model.c').read_text(encoding='utf-8'), 'int limit = 1;\n')

    def test_resolve_failures_are_source_errors_never_empty_folders(self):
        scratch = self.dir / 'scratch'
        with self.assertRaises(sources.SourceError):
            sources.resolve(SourceSpec(FOLDER, str(self.dir / 'missing')), scratch)
        broken = self.dir / 'broken.zip'
        broken.write_bytes(b'not a zip')
        with self.assertRaises(sources.SourceError):
            sources.resolve(SourceSpec(ZIP, str(broken)), scratch)

    def test_previous_generation_outside_a_repository(self):
        self.assertIsNone(sources.previous_generation(str(self.dir)))
        self.assertIsNone(sources.previous_generation(str(self.dir / 'missing')))
        self.assertIsNone(sources.previous_generation(''))

    def test_empty_texts_have_no_candidates_and_no_error(self):
        current, baseline = sources.classify_pair('', '')
        for field in (current, baseline):
            self.assertEqual((field.candidates, field.chosen, field.error), ((), None, ''))

    def test_browse_start(self):
        folder = self.dir / 'old'
        folder.mkdir()
        other = self.dir / 'new'
        other.mkdir()
        self.assertEqual(sources.browse_start('', str(folder)), str(self.dir))
        self.assertEqual(sources.browse_start(str(other), str(folder)), str(other))
        archive = self.make_zip()
        self.assertEqual(sources.browse_start(str(archive), ''), str(self.dir))
        self.assertEqual(sources.browse_start('', ''), '')


if __name__ == '__main__':
    unittest.main()
