"""The filter language of the Files tree, Code Check and the HTML report.

One grammar, implemented here and ported once to the report's inline script
(``report.py``, ``SEARCH_QUERY_JS``); ``tests/data/search_query_vectors.json``
holds the cases both must agree on.

- Tokens are separated by spaces. ``"a phrase"`` is one token; ``""`` inside a
  phrase is a literal quote. An unclosed phrase runs to the end of the text.
- A bare token is a case-insensitive substring of the ``text`` field. All
  tokens must match (AND).
- An unquoted token with ``*`` or ``?`` is a glob on the ``path`` field
  (``*`` any run of characters, ``?`` one; everything else literal). A glob
  without ``/`` also matches the base name.
- ``-token`` excludes. ``a OR b`` (upper-case ``OR``) matches either; ``OR``
  binds tighter than the implicit AND, and there are no parentheses.
- ``key:value`` (key case-insensitive, ``,`` = any of): ``status:`` (verdict,
  UI word or raw name, plus ``moved``), ``ext:``, ``path:`` (substring or
  glob), ``model:``, and for Code Check ``result:``, ``type:``, ``file:``.

A token that cannot be used (unknown key, missing value, a value outside a
closed set, a key the surface does not offer, a dangling ``OR``) is skipped
and reported in ``Query.problems``: a typo is shown, never silently turned
into "no results". Filtering only decides what is shown; it never changes a
verdict, a count or any result data.
"""

import re

from .messages import Message

STATUS_ALIASES = {
    'modified': 'real-change', 'real-change': 'real-change',
    'comment': 'comment-only', 'comment-only': 'comment-only',
    'unimportant': 'ignorable-only', 'ignorable': 'ignorable-only',
    'ignorable-only': 'ignorable-only',
    'added': 'added', 'deleted': 'deleted', 'identical': 'identical',
    'error': 'error', 'moved': 'moved',
}
RESULTS = ('FAIL', 'WARN', 'UNCHECKED', 'EXCEPTION', 'IGNORED', 'SKIPPED')
ALL_KEYS = frozenset({'status', 'ext', 'path', 'model', 'result', 'type', 'file'})

_KEY = re.compile(r'([A-Za-z]+):(?!:)')
_GLOB_CHARS = ('*', '?')
# what separates tokens: spelled out, the same set as the report's JS (its
# `\s`), because str.isspace() and JS `\s` disagree on a few characters
_SPACE = frozenset(' \t\n\r\f\v\u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff'
                   + ''.join(chr(c) for c in range(0x2000, 0x200b)))


def _tokens(text):
    """(raw, quote_start) per token; quote_start is the index in raw where
    the first phrase began, or None for an unquoted token."""
    out, buf, quote_start, in_quote, seen = [], [], None, False, False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_quote:
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    buf.append('"')
                    i += 1
                else:
                    in_quote = False
            else:
                buf.append(ch)
        elif ch == '"':
            in_quote, seen = True, True
            if quote_start is None:
                quote_start = len(buf)
        elif ch in _SPACE:
            if buf or seen:
                out.append((''.join(buf), quote_start))
            buf, quote_start, seen = [], None, False
        else:
            buf.append(ch)
        i += 1
    if buf or seen:
        out.append((''.join(buf), quote_start))
    return out


def _glob_regex(pattern):
    return re.compile(''.join('.*' if c == '*' else '.' if c == '?' else re.escape(c)
                              for c in pattern), re.S)


def _is_glob(value):
    return any(c in value for c in _GLOB_CHARS)


def _values(fields, name):
    value = fields.get(name)
    if value is None:
        return ()
    if isinstance(value, str):
        return (value.lower(),)
    return tuple(str(v).lower() for v in value)


def _path_matches(path, pattern):
    """Substring, or glob when the pattern has * or ?. Separators are '/'."""
    path = path.replace('\\', '/')
    if not _is_glob(pattern):
        return pattern in path
    regex = _glob_regex(pattern)
    if regex.fullmatch(path):
        return True
    return '/' not in pattern and regex.fullmatch(path.rsplit('/', 1)[-1]) is not None


def _ext(fields):
    explicit = _values(fields, 'ext')
    if explicit:
        return tuple(e.lstrip('.') for e in explicit)
    exts = []
    for path in _values(fields, 'path'):
        base = path.replace('\\', '/').rsplit('/', 1)[-1]
        exts.append(base.rsplit('.', 1)[1] if '.' in base else '')
    return tuple(exts)


class Term:
    """One usable token: kind is 'text', 'glob' or a key name."""

    __slots__ = ('kind', 'values', 'negate')

    def __init__(self, kind, values, negate):
        self.kind, self.values, self.negate = kind, tuple(values), negate

    def __repr__(self):
        return 'Term({!r}, {!r}, {!r})'.format(self.kind, self.values, self.negate)

    def _hit(self, fields):
        kind, values = self.kind, self.values
        if kind == 'text':
            return any(values[0] in t for t in _values(fields, 'text'))
        if kind == 'glob':
            return any(_path_matches(p, values[0]) for p in _values(fields, 'path'))
        if kind in ('path', 'file'):
            return any(_path_matches(p, v) for p in _values(fields, kind) for v in values)
        if kind in ('model', 'type'):
            return any(v in f for f in _values(fields, kind) for v in values)
        if kind == 'ext':
            return any(e in values for e in _ext(fields))
        if kind == 'result':
            return any(r.upper() in values for r in _values(fields, 'result'))
        # status
        if 'moved' in values and '1' in _values(fields, 'moved'):
            return True
        return any(s in values for s in _values(fields, 'status'))

    def matches(self, fields):
        return self._hit(fields) != self.negate


class Query:
    """A parsed filter: AND of groups, each group an OR of terms."""

    def __init__(self, groups, problems):
        self.groups = tuple(tuple(g) for g in groups)
        self.problems = problems
        self.empty = not self.groups
        self.keys_used = frozenset(t.kind for g in self.groups for t in g
                                   if t.kind in ALL_KEYS)
        self.text_terms = tuple(t.values[0] for g in self.groups for t in g
                                if t.kind == 'text' and not t.negate)

    def wanted(self, key):
        """The values a non-excluded ``key:`` term asks for (for example the
        results ``result:`` names), as a frozenset."""
        return frozenset(v for g in self.groups for t in g
                         if t.kind == key and not t.negate for v in t.values)

    def matches(self, fields):
        """Whether an item with these fields passes. ``fields`` maps a field
        name to a string or to a collection of strings (any may match)."""
        return all(any(t.matches(fields) for t in group) for group in self.groups)


def _term(raw, quote_start, allowed, problems):
    """A Term, or None when the token is unusable (problem recorded) or empty."""
    negate = False
    if raw.startswith('-') and len(raw) > 1 and quote_start != 0:
        negate, raw = True, raw[1:]
        quote_start = None if quote_start is None else quote_start - 1
    unquoted = raw if quote_start is None else raw[:quote_start]
    key = _KEY.match(unquoted)
    if key is None:
        value = raw.lower()
        if not value:
            return None
        kind = 'glob' if quote_start is None and _is_glob(value) else 'text'
        return Term(kind, [value], negate)
    name = key.group(1).lower()
    if name not in ALL_KEYS:
        problems.append(Message('Unknown key "{}:"', name))
        return None
    if name not in allowed:
        problems.append(Message('"{}:" is not available here', name))
        return None
    value = raw[key.end():]
    if quote_start is not None:
        values = [value.lower()] if value else []
    else:
        values = [v.strip().lower() for v in value.split(',')]
    values = [v for v in values if v]
    if name == 'ext':
        values = [v.lstrip('.') for v in values if v.lstrip('.')]
    if not values:
        problems.append(Message('"{}:" needs a value', name))
        return None
    if name == 'status':
        known = []
        for v in values:
            if v in STATUS_ALIASES:
                known.append(STATUS_ALIASES[v])
            else:
                problems.append(Message('Unknown status "{}"', v))
        values = known
    elif name == 'result':
        known = []
        for v in values:
            if v.upper() in RESULTS:
                known.append(v.upper())
            else:
                problems.append(Message('Unknown result "{}"', v))
        values = known
    if not values:
        return None
    return Term(name, values, negate)


def parse(text, allowed_keys=None):
    """Parse ``text`` into a Query. ``allowed_keys`` limits the keys a surface
    offers (default: all); any other known key is reported as a problem."""
    allowed = ALL_KEYS if allowed_keys is None else frozenset(allowed_keys)
    if not allowed <= ALL_KEYS:
        raise ValueError('unknown keys: {}'.format(sorted(allowed - ALL_KEYS)))
    problems = []
    items = []
    for raw, quote_start in _tokens(text or ''):
        if raw == 'OR' and quote_start is None:
            items.append('OR')
        else:
            items.append(_term(raw, quote_start, allowed, problems))
    groups, joining, dangling = [], False, False
    for i, item in enumerate(items):
        if item == 'OR':
            if i == 0 or items[i - 1] == 'OR' or i == len(items) - 1:
                dangling = True
            joining = True
            continue
        if joining and groups:
            groups[-1].append(item)
        else:
            groups.append([item])
        joining = False
    if dangling:
        problems.append(Message('"OR" needs a term on each side'))
    groups = [[t for t in g if t is not None] for g in groups]
    return Query([g for g in groups if g], problems)
