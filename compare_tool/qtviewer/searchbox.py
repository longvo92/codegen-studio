"""The viewer's side of the shared filter language (``search_query``): the
syntax help on a filter box and the line that names the tokens it skipped.

Both filter boxes (Files tree, Code Check) read these, so they explain the
language in the same words.
"""

from PySide6.QtWidgets import QLabel

# one line per rule; the last line lists the keys the box offers
SYNTAX_LINES = (
    'word: contains word (all words must match)',
    '"two words": exact phrase',
    '*.c, rte_*.h: file name pattern',
    '-word, -status:identical: exclude',
    'a OR b: either one',
)
TREE_KEYS_LINE = 'Keys: status:modified,comment,unimportant,added,deleted,identical,error,moved  ext:c,h  path:src  model:Name'
CHECK_KEYS_LINE = 'Keys: result:FAIL,WARN,UNCHECKED,IGNORED,EXCEPTION,SKIPPED  type:codegen  file:Rte  path:src  ext:c'


def syntax_tooltip(tr, keys_line):
    return '\n'.join(tr(line) for line in SYNTAX_LINES + (keys_line,))


def problem_text(tr, problems):
    """One line naming every skipped token, '' when there are none."""
    return tr('Ignored: {}', '; '.join(tr(p) for p in problems)) if problems else ''


def problem_label():
    """The one-line, error-coloured label under a filter box (QSS
    ``QLabel#filterProblems``); hidden while there is nothing to say."""
    label = QLabel()
    label.setObjectName('filterProblems')
    label.setWordWrap(True)
    label.hide()
    return label


def show_problems(label, tr, problems):
    text = problem_text(tr, problems)
    label.setText(text)
    label.setVisible(bool(text))
