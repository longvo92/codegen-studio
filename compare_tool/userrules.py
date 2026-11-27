"""User-supplied noise rules, grouped by file format.

The built-in filters know Embedded Coder's naming (``rtb_*`` buffers,
``_DSTATE``, checksum suffixes). A team on TargetLink or DaVinci generates
different churn. A **file format** names a set of file masks (``*.c;*.h``) and
holds ordered rules for them; rules come from ``settings.yaml``
(``compare.file_formats``) and from a ``--rules`` file, additively.

Document shape (``--rules`` file and ``compare.file_formats``)::

    {"version": 2, "file_formats": [
        {"name": "C sources", "masks": ["*.c", "*.h"], "enabled": true,
         "rules": [
            {"name": "build-id", "type": "replace",
             "pattern": "BUILD_[0-9]+", "replacement": "BUILD_ID"},
            {"name": "banner", "type": "line", "pattern": "^// generated "},
            {"name": "tool-block", "type": "block",
             "start": "BEGIN TOOL", "end": "END TOOL"}]}]}

The pre-6.0 shapes (a list of rules, or ``{"rules": [...]}``, each with
``name``/``pattern``/``replacement``/``extensions``) still load and become
formats (:func:`from_legacy`).

Three rule types, each its own noise category in the viewer:

- ``replace``: every regex match is rewritten (``replacement`` default empty)
  in the text the verdict is decided on;
- ``line``: a raw line with a non-empty match is ignored;
- ``block``: the lines strictly between a ``start`` and an ``end`` marker are
  ignored. A start without end, an end without start, or a start inside an open
  block skips the rule for that file with the exact reason -- all or nothing.

A rule is trusted configuration: whatever it matches stops counting as a real
change, so a pattern that matches code hides that code. The guards stop the
broad mistakes and make every effect visible; they cannot judge intent:

- a rule whose regex does not compile, or that matches the empty string, is
  rejected when the file is loaded;
- a replacement that would change a file's line count is skipped for that file
  (the two-pass diff needs the shadow to stay line-for-line with the raw text);
- a rule that would rewrite or ignore more than :data:`MAX_SHARE` of the
  non-whitespace characters of a file with at least :data:`MIN_GUARDED_LINES`
  non-blank lines is skipped for that file (a one-line stamp file may still be
  blanked whole);
- a ``replace`` rule that changes how *other* lines are read (it deleted a
  ``*/`` or a quote) is skipped for that file, naming the first such line;
- every per-file skip is returned to the caller, which records it as a visible
  file note; it never changes a verdict or an exit code;
- anything a rule cannot fully explain stays a real change.

Only the standard library is used (``json``, ``re``, ``fnmatch``,
``collections``): these rules ship inside ``compare_tool.pyz``.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections import namedtuple
from pathlib import Path

# Largest share of a file's non-whitespace characters one rule may rewrite or
# ignore. Generator churn (ids, banners, timestamps) is a small part of a file.
MAX_SHARE = 0.5
# Files shorter than this (build stamps, version files) are often nothing but
# generator churn, so the share guard does not apply to them.
MIN_GUARDED_LINES = 3

TYPES = ('replace', 'line', 'block')
VERSION = 2
_TYPE_FIELDS = {'replace': ('pattern', 'replacement'), 'line': ('pattern',),
                'block': ('start', 'end')}
_RULE_COMMON = ('name', 'type', 'enabled')
_FORMAT_FIELDS = ('name', 'masks', 'enabled', 'rules')

# one rule as written; unused fields are ''
RuleSpec = namedtuple('RuleSpec', 'name type enabled pattern replacement start end')
FileFormat = namedtuple('FileFormat', 'name masks enabled rules')
# a group of formats from one place; ``source`` is 'settings' or 'project'
RuleLayer = namedtuple('RuleLayer', 'source label formats')


def _spec(name, type_='replace', enabled=True, pattern='', replacement='', start='', end=''):
    return RuleSpec(name, type_, enabled, pattern, replacement, start, end)


# ---------------------------------------------------------------- parsing

def _check_regex(text, what):
    try:
        regex = re.compile(text)
    except re.error as exc:
        raise ValueError('{}: bad regex ({})'.format(what, exc)) from None
    if regex.fullmatch('') is not None:
        raise ValueError('{}: pattern matches the empty string'.format(what))


def _rule_from_item(item):
    """A ``RuleSpec`` from one rule object, or ``ValueError`` saying why not."""
    if not isinstance(item, dict):
        raise ValueError('a rule is not an object')
    name = item.get('name')
    if not isinstance(name, str) or not name:
        raise ValueError('a rule has no "name"')
    if not name.isprintable():
        raise ValueError('rule {!r}: "name" has non-printable characters'.format(name))
    where = 'rule {!r}'.format(name)
    type_ = item.get('type', 'replace')
    if type_ not in TYPES:
        raise ValueError('{}: "type" must be one of {}'.format(where, ', '.join(TYPES)))
    enabled = item.get('enabled', True)
    if not isinstance(enabled, bool):
        raise ValueError('{}: "enabled" must be true or false'.format(where))
    allowed = _RULE_COMMON + _TYPE_FIELDS[type_]
    for key in item:
        if key not in allowed:
            if any(key in fields for fields in _TYPE_FIELDS.values()):
                raise ValueError('{}: field {!r} does not belong to type {}'.format(where, key, type_))
            raise ValueError('{}: unknown field {!r}'.format(where, key))
    values = {}
    for key in _TYPE_FIELDS[type_]:
        if key == 'replacement':
            continue
        value = item.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError('{}: no "{}" string'.format(where, key))
        _check_regex(value, '{} "{}"'.format(where, key))
        values[key] = value
    if type_ == 'replace':
        replacement = item.get('replacement', '')
        if not isinstance(replacement, str):
            raise ValueError('{}: "replacement" is not a string'.format(where))
        if '\n' in replacement:
            # a newline-adding replacement would misalign the two passes
            raise ValueError('{}: "replacement" spans lines'.format(where))
        values['replacement'] = replacement
    return _spec(name, type_, enabled, **values)


def rule_spec(item):
    """The :class:`RuleSpec` of one rule object, or ``ValueError`` saying why
    not (the Settings rule dialog validates a rule with this)."""
    return _rule_from_item(item)


def _format_from_item(item):
    """A ``FileFormat`` from one format object, or ``ValueError``."""
    if not isinstance(item, dict):
        raise ValueError('a file format is not an object')
    name = item.get('name')
    if not isinstance(name, str) or not name:
        raise ValueError('a file format has no "name"')
    if not name.isprintable():
        raise ValueError('file format {!r}: "name" has non-printable characters'.format(name))
    where = 'file format {!r}'.format(name)
    for key in item:
        if key not in _FORMAT_FIELDS:
            raise ValueError('{}: unknown field {!r}'.format(where, key))
    masks = item.get('masks')
    if not isinstance(masks, list) or not masks:
        raise ValueError('{}: "masks" must be a non-empty list'.format(where))
    for mask in masks:
        if not isinstance(mask, str) or not mask.strip():
            raise ValueError('{}: a mask is not a non-empty string'.format(where))
        if '/' in mask or '\\' in mask:
            raise ValueError('{}: mask {!r} has a path separator (masks match file names)'
                             .format(where, mask))
    enabled = item.get('enabled', True)
    if not isinstance(enabled, bool):
        raise ValueError('{}: "enabled" must be true or false'.format(where))
    raw = item.get('rules', [])
    if not isinstance(raw, list):
        raise ValueError('{}: "rules" must be a list'.format(where))
    return FileFormat(name, tuple(m.strip() for m in masks), enabled, raw)


def _build_formats(items, strict, warnings):
    """Formats from the ``file_formats`` list. Item errors raise when strict,
    else they are appended to ``warnings`` and the item is skipped."""
    formats, format_names, rule_names = [], set(), set()

    def problem(exc):
        if strict:
            raise exc
        warnings.append('{}, skipped'.format(exc))

    for item in items:
        try:
            fmt = _format_from_item(item)
            if fmt.name in format_names:
                raise ValueError('file format {!r} is listed twice'.format(fmt.name))
        except ValueError as exc:
            problem(exc)
            continue
        rules = []
        for raw in fmt.rules:
            try:
                rule = _rule_from_item(raw)
                if rule.name in rule_names:
                    raise ValueError('rule {!r} is listed twice'.format(rule.name))
            except ValueError as exc:
                problem(exc)
                continue
            rule_names.add(rule.name)
            rules.append(rule)
        format_names.add(fmt.name)
        formats.append(fmt._replace(rules=tuple(rules)))
    return tuple(formats)


def validate_formats(items):
    """Strictly validate a ``file_formats`` list and return it as
    :class:`FileFormat` tuples. ``ValueError`` on the first problem."""
    if not isinstance(items, list):
        raise ValueError('file_formats must be a list')
    return _build_formats(items, True, [])


def _legacy_ext(value):
    value = str(value).lower()
    return value if value.startswith('.') else '.' + value


_LEGACY_FIELDS = ('name', 'pattern', 'replacement', 'extensions')


def _legacy_item(item, strict, taken, warnings):
    """One pre-6.0 rule as the old loader read it: fields it never read are
    dropped (kept when ``strict`` so a settings file still reports them) and a
    repeated name is renamed, so every old rule keeps applying."""
    item = dict(item)
    if not strict:
        item = {k: v for k, v in item.items() if k in _LEGACY_FIELDS}
    name = item.get('name')
    if isinstance(name, str) and name:
        unique, n = name, 1
        while unique in taken:
            n += 1
            unique = '{} ({})'.format(name, n)
        taken.add(unique)
        if unique != name:
            warnings.append('rule {!r} is listed twice; the later one is named {!r}'
                            .format(name, unique))
            item['name'] = unique
    return item


def from_legacy(items, strict=False, warnings=None):
    """Formats from a pre-6.0 list of rule objects. Consecutive rules with the
    same extension set share a format, so the legacy order is kept exactly;
    masks are ``*`` + each extension (none: ``*``)."""
    warnings = [] if warnings is None else warnings
    groups = []   # [(masks tuple, [rule item])]
    taken = set()
    for item in items:
        if isinstance(item, dict):
            item = _legacy_item(item, strict, taken, warnings)
        masks = ('*',)
        if isinstance(item, dict):
            exts = item.get('extensions')
            if isinstance(exts, list) and exts:
                try:
                    masks = tuple(sorted({'*' + _legacy_ext(e) for e in exts}))
                except (TypeError, ValueError):
                    masks = ('*',)
            elif exts not in (None, '*', []):
                msg = 'rule {!r}: "extensions" must be a list'.format(item.get('name'))
                if strict:
                    raise ValueError(msg)
                warnings.append(msg + ', skipped')
                continue
        rule = {k: v for k, v in (item.items() if isinstance(item, dict) else ())
                if k != 'extensions'}
        if groups and groups[-1][0] == masks:
            groups[-1][1].append(rule if isinstance(item, dict) else item)
        else:
            groups.append((masks, [rule if isinstance(item, dict) else item]))
    used, items_out = set(), []
    for masks, rules in groups:
        base = ';'.join(masks) if masks != ('*',) else 'All files'
        name, n = base, 1
        while name in used:
            n += 1
            name = '{} ({})'.format(base, n)
        used.add(name)
        items_out.append({'name': name, 'masks': list(masks), 'rules': rules})
    return _build_formats(items_out, strict, warnings)


def parse_document(data, strict=False, label='rules'):
    """``(formats, warnings)`` from a decoded document: a legacy list,
    ``{"rules": [...]}`` or the version 2 shape. A structurally wrong document
    raises ``ValueError``; a bad rule or format raises when ``strict``, else it
    is skipped and reported."""
    warnings = []
    if isinstance(data, list):
        return from_legacy(data, strict, warnings), warnings
    if not isinstance(data, dict):
        raise ValueError('{}: expected a list of rules or an object with "file_formats"'
                         .format(label))
    if 'file_formats' in data:
        version = data.get('version')
        if version != VERSION:
            raise ValueError('{}: unsupported "version" {!r} (expected {})'
                             .format(label, version, VERSION))
        extra = set(data) - {'version', 'file_formats'}
        if extra:
            raise ValueError('{}: unknown field {!r}'.format(label, sorted(extra)[0]))
        items = data['file_formats']
        if not isinstance(items, list):
            raise ValueError('{}: "file_formats" must be a list'.format(label))
        return _build_formats(items, strict, warnings), warnings
    if 'rules' in data:
        items = data['rules']
        if not isinstance(items, list):
            raise ValueError('{}: "rules" must be a list'.format(label))
        return from_legacy(items, strict, warnings), warnings
    raise ValueError('{}: expected a list of rules or an object with "file_formats"'.format(label))


def read_document(path):
    """The decoded JSON of a rules file. ``OSError`` / ``ValueError`` as raised."""
    return json.loads(Path(path).read_text(encoding='utf-8'))


def load(path, strict=False):
    """Parse a ``--rules`` file into ``(formats, warnings)``."""
    return parse_document(read_document(path), strict, str(path))


def to_document(formats):
    """The version 2 document for ``formats`` (what Export and
    ``--export-config`` write); ``parse_document`` reads it back unchanged."""
    out = []
    for fmt in formats:
        item = {'name': fmt.name, 'masks': list(fmt.masks)}
        if not fmt.enabled:
            item['enabled'] = False
        item['rules'] = [_rule_item(rule) for rule in fmt.rules]
        out.append(item)
    return {'version': VERSION, 'file_formats': out}


def _rule_item(rule):
    item = {'name': rule.name, 'type': rule.type}
    if not rule.enabled:
        item['enabled'] = False
    for key in _TYPE_FIELDS[rule.type]:
        value = getattr(rule, key)
        if key != 'replacement' or value:
            item[key] = value
    return item


def formats_as_items(formats):
    """The ``file_formats`` list of :func:`to_document` (for ``settings.yaml``)."""
    return to_document(formats)['file_formats']


# ---------------------------------------------------------------- compiling

class CompiledRule:
    """One enabled rule of one enabled format, ready to run."""

    __slots__ = ('name', 'type', 'regexes', 'replacement', 'masks', 'format',
                 'source', 'label', 'spec')

    def __init__(self, spec, masks=('*',), format_name='', source='', label=''):
        self.spec = spec
        self.name = spec.name
        self.type = spec.type
        if spec.type == 'block':
            self.regexes = (re.compile(spec.start), re.compile(spec.end))
        else:
            self.regexes = (re.compile(spec.pattern),)
        self.replacement = spec.replacement
        self.masks = tuple(masks)
        self.format = format_name
        self.source = source
        self.label = label

    @property
    def regex(self):
        return self.regexes[0]

    def applies_to(self, path):
        """True when the file's name matches one of the format's masks
        (case-insensitive; masks never contain a path separator)."""
        base = str(path).replace('\\', '/').rsplit('/', 1)[-1].lower()
        return any(fnmatch.fnmatchcase(base, mask.lower()) for mask in self.masks)

    def definition(self):
        return (self.type, self.spec.pattern, self.replacement, self.spec.start,
                self.spec.end, self.masks)


def compile_spec(spec, masks=('*',), format_name='', source='', label=''):
    return CompiledRule(spec, masks, format_name, source, label)


def compile_layers(layers):
    """``(rules, warnings)``: every enabled rule of every enabled format, the
    first layer first, formats and rules in listed order. An identical rule
    repeated by a later layer is dropped silently; a different rule that reuses
    a name is skipped with a warning (so a name always means one rule)."""
    rules, warnings, seen = [], [], {}
    for layer in layers:
        for fmt in layer.formats:
            if not fmt.enabled:
                continue
            for spec in fmt.rules:
                if not spec.enabled:
                    continue
                rule = CompiledRule(spec, fmt.masks, fmt.name, layer.source, layer.label)
                earlier = seen.get(rule.name)
                if earlier is None:
                    seen[rule.name] = rule
                    rules.append(rule)
                elif earlier.definition() != rule.definition():
                    warnings.append('rule {!r} from {} skipped: the name is already used by {}'
                                    .format(rule.name, layer.label, earlier.label))
    return tuple(rules), warnings


def merge_layers(layers):
    """``(formats, warnings)``: the formats of every layer as one list for
    ``--export-config`` (the first layer first). Same name rules as
    :func:`compile_layers`, but disabled rules and formats are kept; a format
    whose name is already taken is renamed ``<name> (<layer source>)``."""
    formats, warnings, seen, used = [], [], {}, set()
    for layer in layers:
        for fmt in layer.formats:
            rules = []
            for spec in fmt.rules:
                earlier = seen.get(spec.name)
                active = fmt.enabled and spec.enabled
                if earlier is None:
                    seen[spec.name] = (spec, fmt.masks, active, layer.label)
                elif earlier[:3] != (spec, fmt.masks, active):
                    warnings.append('rule {!r} from {} skipped: the name is already used by {}'
                                    .format(spec.name, layer.label, earlier[3]))
                    continue
                else:
                    continue
                rules.append(spec)
            if not rules and fmt.rules:
                continue
            name, n = fmt.name, 1
            if name in used:
                name = '{} ({})'.format(fmt.name, layer.source)
            while name in used:
                n += 1
                name = '{} ({} {})'.format(fmt.name, layer.source, n)
            used.add(name)
            formats.append(fmt._replace(name=name, rules=tuple(rules)))
    return tuple(formats), warnings


def describe(rule):
    """The JSON/``--export`` view of a compiled rule."""
    out = {'name': rule.name, 'type': rule.type, 'format': rule.format,
           'masks': list(rule.masks), 'source': rule.source}
    for key in _TYPE_FIELDS[rule.type]:
        out[key] = getattr(rule.spec, key)
    return out


def skip_note(name, side, reason):
    return 'custom rule {!r} not applied to {}: {}'.format(name, side, reason)


# ------------------------------------------------------------------ engine

def _nonspace(text):
    return sum(1 for ch in text if not ch.isspace())


def _rewritten_part(old, new):
    """The part of ``old`` a substitution actually changes: ``old`` without
    the prefix and suffix it shares with ``new`` (a replacement that keeps
    the surrounding tags only rewrites the value between them)."""
    start = 0
    limit = min(len(old), len(new))
    while start < limit and old[start] == new[start]:
        start += 1
    end = 0
    while end < limit - start and old[-1 - end] == new[-1 - end]:
        end += 1
    return old[start:len(old) - end]


def _guarded(lines):
    return sum(1 for line in lines if line.strip()) >= MIN_GUARDED_LINES


def apply_replace(rule, text):
    """``(new_text, reason)``: the rewritten text, or the input and why the
    rule was not applied (line count, share)."""
    changed = [0]
    regex = rule.regexes[0]

    def sub(match):
        old = match.group(0)
        out = match.expand(rule.replacement)
        changed[0] += _nonspace(_rewritten_part(old, out))
        return out

    new = regex.sub(sub, text)
    if new == text:
        return text, None
    if new.count('\n') != text.count('\n'):
        return text, 'would change the line count'
    total = _nonspace(text)
    if _guarded(text.split('\n')) and changed[0] > MAX_SHARE * total:
        return text, 'would rewrite {:.0%} of the file (limit {:.0%})'.format(
            changed[0] / total, MAX_SHARE)
    return new, None


def _hit(regex, line):
    """True on a non-empty match (a pattern like ``\\b`` matches nothing real)."""
    return any(m.group(0) for m in regex.finditer(line))


def line_mask(rule, lines):
    """``(indexes, reason)``: the raw lines the rule ignores."""
    regex = rule.regexes[0]
    return {i for i, line in enumerate(lines) if _hit(regex, line)}, None


def block_mask(rule, lines):
    """``(indexes, reason)``: lines strictly between the markers, or ``(set(),
    reason)`` when the markers do not pair up (the rule is then skipped)."""
    start, end = rule.regexes
    masked, opened = set(), None
    for i, line in enumerate(lines):
        if opened is None:
            if _hit(start, line):
                opened = i
            elif _hit(end, line):
                return set(), 'end marker on line {} has no start marker'.format(i + 1)
        elif _hit(end, line):
            opened = None
        elif _hit(start, line):
            return set(), 'start marker on line {} is inside the block opened on line {}'.format(
                i + 1, opened + 1)
        else:
            masked.add(i)
    if opened is not None:
        return set(), 'start marker on line {} has no end marker'.format(opened + 1)
    return masked, None


def _mask_guard(lines, masked):
    """A reason when ignoring ``masked`` lines would hide too much of the file."""
    if not masked or not _guarded(lines):
        return None
    total = _nonspace('\n'.join(lines))
    hidden = sum(_nonspace(lines[i]) for i in masked)
    if hidden > MAX_SHARE * total:
        return 'would ignore {:.0%} of the file (limit {:.0%})'.format(hidden / total, MAX_SHARE)
    return None


# What can open or close a comment or a string in some supported language. A
# replacement must leave these exactly as they were on every line it rewrites:
# deleting a `*/` or a quote would turn the rest of the line into a comment or a
# string the shadow no longer reads, hiding real code on that very line.
_DELIMITERS = re.compile(r'/\*|\*/|//|<!--|-->|[\"\'`]|#|\\')


def _first_delimiter_change(old_text, new_text):
    """The 1-based first rewritten line whose comment/string delimiters differ
    from the original line's, or None."""
    for i, (a, b) in enumerate(zip(old_text.split('\n'), new_text.split('\n'))):
        if a != b and _DELIMITERS.findall(a) != _DELIMITERS.findall(b):
            return i + 1
    return None


def _share_reason(total, hidden, verb):
    if total and hidden > MAX_SHARE * total:
        return 'would {} {:.0%} of the file (limit {:.0%})'.format(verb, hidden / total, MAX_SHARE)
    return None


def _first_reread_line(old_text, new_text, old_shadow, new_shadow):
    """The 1-based first line a rewrite left untouched but whose shadow (how
    comments and strings are read) changed, or None."""
    old_lines, new_lines = old_text.split('\n'), new_text.split('\n')
    old_sh, new_sh = old_shadow.split('\n'), new_shadow.split('\n')
    for i, (a, b) in enumerate(zip(old_lines, new_lines)):
        if a == b and i < len(old_sh) and i < len(new_sh) and old_sh[i] != new_sh[i]:
            return i + 1
    return None


def run_rules(text, path, rules, shadow=None, skips=None):
    """Apply every rule that matches ``path``: ``(rewritten_text, masked)``
    where ``masked`` is the set of raw line indexes to ignore. Replace rules
    run first (in order), then line and block rules on the raw text. A rule
    that fails a guard is left out and ``(name, reason)`` goes to ``skips``.
    ``shadow`` (text -> text, line count kept) enables the containment guard
    for replace rules."""
    skips = [] if skips is None else skips
    mine = [r for r in rules if r.applies_to(path)]
    raw = text
    cur_shadow = None
    for rule in mine:
        if rule.type != 'replace':
            continue
        new, reason = apply_replace(rule, text)
        if reason is None and new != text and shadow is not None:
            if cur_shadow is None:
                cur_shadow = shadow(text)
            new_shadow = shadow(new)
            line = (_first_delimiter_change(text, new)
                    or _first_reread_line(text, new, cur_shadow, new_shadow))
            if line is not None:
                reason = 'would change how comments or strings are read on line {}'.format(line)
            elif _guarded(text.split('\n')):
                # the verdict is decided on the shadow, so the share is too:
                # in a comment-heavy file a rule can hide all the code
                hidden = sum(_nonspace(_rewritten_part(a, b)) for a, b in
                             zip(cur_shadow.split('\n'), new_shadow.split('\n')) if a != b)
                reason = _share_reason(_nonspace(cur_shadow), hidden, 'rewrite')
            if reason is None:
                cur_shadow = new_shadow
        if reason is not None:
            skips.append((rule.name, reason))
            continue
        text = new
    masked = set()
    lines = raw.split('\n')
    raw_shadow = None
    for rule in mine:
        if rule.type == 'replace':
            continue
        indexes, reason = (line_mask if rule.type == 'line' else block_mask)(rule, lines)
        if reason is None:
            reason = _mask_guard(lines, indexes)
        if reason is None and indexes and shadow is not None and _guarded(lines):
            if raw_shadow is None:
                raw_shadow = shadow(raw).split('\n')
            hidden = sum(_nonspace(raw_shadow[i]) for i in indexes if i < len(raw_shadow))
            reason = _share_reason(_nonspace('\n'.join(raw_shadow)), hidden, 'ignore')
        if reason is not None:
            skips.append((rule.name, reason))
            continue
        masked |= indexes
    return text, masked


def truth_shadow(text, path, rules, shadow, skips=None):
    """The text the verdict is decided on: replaces applied, then ``shadow``
    (comments, whitespace, ...), then ignored raw lines blanked by index (the
    shadow keeps the raw line count, so the index is safe)."""
    new, masked = run_rules(text, path, rules, shadow, skips)
    out = shadow(new)
    if not masked:
        return out
    lines = out.split('\n')
    for i in masked:
        if i < len(lines):
            lines[i] = ''
    return '\n'.join(lines)


def variant_lines(text, path, rule, shadow, collapse):
    """Lines of ``text`` under this one rule alone, for labelling a hunk.
    Same guards as :func:`truth_shadow`; ``collapse`` (not the full shadow)
    normalises whitespace so the raw text still shows through."""
    new, masked = run_rules(text, path, [rule], shadow)
    lines = collapse(new).split('\n')
    for i in masked:
        if i < len(lines):
            lines[i] = ''
    return lines


def preview(spec, text, masks=('*',)):
    """For the Settings Test button: what ``spec`` would ignore in ``text``.
    ``{'lines': [1-based indexes], 'reason': str | None}``. The containment
    guard needs the file's real shadow and is not checked here."""
    rule = CompiledRule(spec, masks)
    lines = text.split('\n')
    if spec.type == 'replace':
        new, reason = apply_replace(rule, text)
        hit = [i + 1 for i, (a, b) in enumerate(zip(lines, new.split('\n'))) if a != b]
        return {'lines': hit if reason is None else [], 'reason': reason}
    indexes, reason = (line_mask if spec.type == 'line' else block_mask)(rule, lines)
    if reason is None:
        reason = _mask_guard(lines, indexes)
    return {'lines': sorted(i + 1 for i in indexes) if reason is None else [], 'reason': reason}
