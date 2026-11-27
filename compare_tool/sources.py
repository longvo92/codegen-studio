"""What a compare source is, and how it becomes a folder.

A source is a folder, a ZIP archive, or a Git revision of a folder. The CLI
and the viewer both turn what the reviewer names into folders through this
module, so one input gives one result everywhere. Stdlib only, no Qt.

``resolve`` materialises one source; ``classify_pair`` decides what the two
texts of an Open dialog mean (a path wins; otherwise the text is a Git
revision of the folder in the other field).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from . import gitsource, zipsource

FOLDER, ZIP, GIT = 'folder', 'zip', 'git'


@dataclass(frozen=True)
class SourceSpec:
    """One source. For ``git``, ``path`` is the folder whose content is read
    (the anchor) and ``rev`` the revision as given."""
    kind: str
    path: str
    rev: str = ''


@dataclass(frozen=True)
class OpenRequest:
    """CURRENT, and optionally the BASELINE it is compared with."""
    current: SourceSpec
    baseline: Optional[SourceSpec] = None


class SourceError(Exception):
    """A source could not be turned into a folder. Always surfaced: a source
    that failed must never fall through to an empty folder."""

    def __init__(self, spec, reason):
        super().__init__(reason)
        self.spec = spec
        self.reason = reason


@dataclass(frozen=True)
class Resolved:
    spec: SourceSpec
    root: Path
    commit: Optional[gitsource.Commit]   # the commit of a git source
    temporary: bool                      # root lives in the scratch folder


def resolve(spec, scratch):
    """The folder ``spec`` stands for. ZIP archives and Git snapshots are
    unpacked under ``scratch`` (reused when already there). Raises
    ``SourceError``."""
    if spec.kind == FOLDER:
        root = Path(spec.path)
        if not root.is_dir():
            raise SourceError(spec, 'not a folder: {}'.format(spec.path))
        return Resolved(spec, root, None, False)
    if spec.kind == ZIP:
        try:
            root = zipsource.extract(Path(spec.path), scratch)
        except zipsource.ZipError as exc:
            raise SourceError(spec, str(exc)) from None
        return Resolved(spec, Path(root), None, True)
    if spec.kind == GIT:
        return _resolve_git(spec, scratch)
    raise SourceError(spec, 'unknown source kind: {}'.format(spec.kind))


def _resolve_git(spec, scratch):
    # abspath first: before Python 3.10, Windows resolve() leaves a missing
    # relative path relative, and a folder deleted from the work tree is missing
    path = Path(os.path.abspath(spec.path)).resolve()
    probe = path
    while not probe.is_dir() and probe != probe.parent:
        probe = probe.parent  # the folder may be gone from the working tree
    try:
        root = gitsource.repo_root(probe, strict=True)
        if root is None:
            raise gitsource.GitError('not inside a Git repository')
        sub = gitsource.rel_in_repo(root, path)
        sha = gitsource.resolve_sha(root, spec.rev)
        # with its branch and tag names: the viewer labels a side by them
        refs = gitsource.decorations(root, gitsource.head_sha(root))
        commit = gitsource.history(root, (sha,), limit=1, refs=refs)[0]
        out = gitsource.export(root, sha, sub, scratch)
    except (gitsource.GitError, ValueError) as exc:
        raise SourceError(spec, str(exc)) from None
    return Resolved(spec, Path(out), commit, True)


def _repo_of(folder):
    """The Git work tree holding ``folder``, or None (never raises)."""
    try:
        return gitsource.repo_root(folder)
    except (OSError, ValueError):
        return None


def previous_generation(folder):
    """``HEAD~1`` of the repository containing ``folder`` as a commit, or
    None when there is no such suggestion (not in a repository, a root
    commit, an unreadable repository)."""
    if not folder or not Path(folder).is_dir() or _repo_of(folder) is None:
        return None
    try:
        return gitsource.resolve(_repo_of(folder), 'HEAD~1')
    except (gitsource.GitError, OSError, ValueError, IndexError):
        return None


def revision_commit(spec):
    """The commit a ``git`` spec names, or None (never raises)."""
    root = _repo_of(spec.path)
    if root is None:
        return None
    try:
        return gitsource.resolve(root, gitsource.resolve_sha(root, spec.rev))
    except (gitsource.GitError, OSError, ValueError, IndexError):
        return None


def browse_start(mine, other):
    """Where a browse dialog for the field holding ``mine`` should open.

    BASELINE and CURRENT are almost always siblings (``old/`` and ``new/``
    under one parent), so a field that is still empty opens in the other
    field's parent. Once a field has its own path, re-browsing stays there.
    """
    mine, other = (mine or '').strip(), (other or '').strip()
    if mine:
        p = Path(mine)
        return str(p if p.is_dir() else p.parent)
    return str(Path(other).parent) if other else ''


@dataclass(frozen=True)
class Field:
    """What one text of the Open dialog means."""
    text: str
    candidates: Tuple[SourceSpec, ...] = ()
    chosen: Optional[SourceSpec] = None
    error: str = ''

    @property
    def ambiguous(self):
        return len(self.candidates) > 1


_NEEDS_FOLDER = ('A Git revision needs a folder inside a Git repository in the other field')


def path_spec(text):
    """``text`` as a folder or ZIP spec, or None when it is neither."""
    p = Path(text)
    if p.is_dir():
        return SourceSpec(FOLDER, os.path.abspath(text))
    if zipsource.is_zip(p):
        return SourceSpec(ZIP, os.path.abspath(text))
    return None


def _git_candidate(text, other):
    """``text`` as a revision of the folder ``other`` stands for, or
    ``(None, reason)``."""
    if other is None or other.kind != FOLDER:
        return None, _NEEDS_FOLDER
    root = _repo_of(other.path)
    if root is None:
        return None, _NEEDS_FOLDER
    try:
        gitsource.resolve_sha(root, text)
    except gitsource.GitError:
        return None, 'Not a folder, ZIP or Git revision: {}'.format(text)
    return SourceSpec(GIT, other.path, text), ''


def classify_pair(current_text, baseline_text, prefer=(None, None)):
    """What the two Open-dialog texts mean, as ``(current, baseline)``
    fields. An existing folder or readable ZIP wins; otherwise the text is a
    Git revision of the folder in the *other* field (same sub-folder, like
    ``--baseline-rev``). When a text is both (a folder named ``main`` next to
    a repository with a branch ``main``) the path is chosen unless ``prefer``
    says ``'git'`` for that field. Deterministic and stateless; empty texts
    are fields with no candidates and no error."""
    texts = ((current_text or '').strip(), (baseline_text or '').strip())
    paths = [(path_spec(t) if t else None) for t in texts]
    fields = []
    for index in (0, 1):
        text = texts[index]
        if not text:
            fields.append(Field(text))
            continue
        other = paths[1 - index]
        git, reason = _git_candidate(text, other)
        candidates = tuple(c for c in (paths[index], git) if c is not None)
        if not candidates:
            if paths[index] is None and Path(text).exists():
                reason = 'not a folder or a readable ZIP: {}'.format(text)
            fields.append(Field(text, (), None, reason))
            continue
        chosen = candidates[0]
        if len(candidates) > 1 and prefer[index] == GIT:
            chosen = git
        fields.append(Field(text, candidates, chosen))
    return fields[0], fields[1]
