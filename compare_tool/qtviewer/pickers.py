"""The Open dialog: CURRENT, and optionally a BASELINE to compare it with.

Each field takes a folder, a ZIP or a Git revision; what the text means is
decided by ``sources.classify_pair`` (a path wins, otherwise a revision of the
folder in the other field). Path-only classification is immediate; Git lookups
run on a worker so typing never waits for ``git``.
"""

from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QPushButton, QToolButton,
                               QVBoxLayout)

from .. import sources, theme
from ..sources import FOLDER, GIT, ZIP, OpenRequest
from .icons import app_icon
from .i18n import Texts
from .worker import TaskWorker

LOOKUP_DELAY_MS = 300


def _err_qss():
    """The error strip, in theme roles -- resolved when the dialog is built, so
    it reads on both the light and the dark chrome. A hard-coded near-white on
    dark-red was invisible-adjacent on the light theme."""
    return ('color:{}; background:{}; border:1px solid {}; padding:5px 8px; '
            'border-radius:3px;'.format(theme.c('err-fg'), theme.c('err-bg'),
                                        theme.c('err-border')))


def _muted_qss(role='fg-dim', extra=''):
    """A muted label colour from a theme role. The dialogs used a fixed light
    grey (#9aa1ad / #8a8f98) that all but vanished on the light theme's white;
    a role flips with the chrome and stays legible on both."""
    return 'color:{};{}'.format(theme.c(role), extra)


class _PathRow(QHBoxLayout):
    """Label, the path itself, a Browse button, and (optionally) a Zip button."""

    def __init__(self, label, path, on_browse, on_zip=None, *, texts=None):
        super().__init__()
        self._text = Texts() if texts is None else texts
        tag = QLabel(self._text(label))
        tag.setMinimumWidth(64)  # fits 'BASELINE', the longest row label
        tag.setStyleSheet(_muted_qss('fg-dim'))
        self.edit = QLineEdit(str(path) if path else '')
        self.edit.setPlaceholderText(self._text('Choose a folder or a .zip…'))
        self.browse_button = QPushButton(self._text('Browse…'))
        self.browse_button.clicked.connect(on_browse)
        self.addWidget(tag)
        self.addWidget(self.edit, 1)
        self.addWidget(self.browse_button)
        if on_zip is not None:
            zbtn = QPushButton(self._text('Zip…'))
            zbtn.clicked.connect(on_zip)
            self.addWidget(zbtn)

    def text(self):
        return self.edit.text().strip()

    def set_text(self, value):
        self.edit.setText(str(value))


def recent_paths(entries):
    """Distinct folder and ZIP paths of Recent sources entries, newest first."""
    seen, out = set(), []
    for entry in entries:
        if entry['kind'] == 'folder':
            paths = (entry['path'],)
        elif entry['kind'] == 'folders':
            paths = (entry['new'], entry['old'])
        else:
            paths = (entry['folder'],)
        for path in paths:
            if path not in seen:
                seen.add(path)
                out.append(path)
    return out


def fill_texts(request):
    """What the two fields hold when the dialog opens over ``request`` (the
    sources already open). Paths as given, never a temporary folder; a Git
    side as its revision when the other field is the folder it reads. Two
    revisions cannot be written here, so only CURRENT's folder is filled."""
    if request is None:
        return '', ''
    current, baseline = request.current, request.baseline
    if baseline is None:
        return current.path, ''
    if current.kind == GIT and baseline.kind == GIT:
        return current.path, ''
    if baseline.kind == GIT:
        return current.path, baseline.rev
    if current.kind == GIT:
        return current.rev, baseline.path
    return current.path, baseline.path


class _KindLabel(QToolButton):
    """The line under a field: what the text was taken to be. When it could be
    two things it is a button that offers the other reading."""

    def __init__(self, texts, on_prefer):
        super().__init__()
        self._text = texts
        self._on_prefer = on_prefer
        self.setAutoRaise(True)
        self.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.setPopupMode(QToolButton.InstantPopup)
        self.setCursor(Qt.ArrowCursor)
        self.setStyleSheet('QToolButton {border:none; padding:0; text-align:left;} '
                           'QToolButton::menu-indicator {image:none;}')
        self.field = None

    def show_field(self, field, pending=False, commit=None):
        self.field = field
        self.setToolTip('')
        self.setMenu(None)
        self.setEnabled(False)
        if not field.text:
            self.setText(' ')
            return
        if pending:
            self.setText(self._text('Checking…'))
            self.setStyleSheet(_muted_qss('fg-dim'))
            return
        if field.error:
            # a long reason is cut to the dialog's width; the tooltip has it all
            reason = self._text(field.error)
            self.setText(self.fontMetrics().elidedText(reason, Qt.ElideRight, 580))
            self.setStyleSheet('color:{};'.format(theme.c('st-err')))
            self.setToolTip(reason)
            return
        chosen = field.chosen
        self.setStyleSheet(_muted_qss('fg-muted'))
        if chosen.kind == FOLDER:
            self.setText(self._text('Folder'))
        elif chosen.kind == ZIP:
            self.setText(self._text('ZIP'))
        elif commit is not None:
            self.setText(self._text('Git revision · {} {}', commit.short, commit.subject))
        else:
            self.setText(self._text('Git revision'))
        if field.ambiguous:
            menu = QMenu(self)
            for kind, label in ((FOLDER, 'Use as folder'), (GIT, 'Use as Git revision')):
                action = menu.addAction(self._text(label))
                action.setCheckable(True)
                action.setChecked(chosen.kind == kind)
                action.triggered.connect(lambda _c=False, k=kind: self._on_prefer(k))
            self.setMenu(menu)
            self.setEnabled(True)
            self.setText(self.text() + ' ▾')


class OpenDialog(QDialog):
    """CURRENT (required) and Compare with (optional). With Compare with
    empty the sources are only checked; filled, they are checked and compared."""

    def __init__(self, parent, request=None, recent=(), texts=None):
        super().__init__(parent)
        self._text = tr = texts or getattr(parent, '_text', Texts())
        self.chosen = None
        self._recent = list(recent)
        self._prefer = [None, None]
        self._fields = (sources.Field(''), sources.Field(''))
        self._commits = (None, None)
        self._previous = None
        self._serial = 0
        self._worker = None
        self._pending = False
        self.setObjectName('openSources')
        self.setWindowTitle(tr('Open…'))
        self.setWindowIcon(app_icon())
        self.resize(640, 260)

        current, baseline = fill_texts(request)
        self.edits = []
        self.kinds = []
        layout = QVBoxLayout(self)
        layout.setSpacing(6)
        for index, (label, text) in enumerate((('CURRENT', current), ('Compare with', baseline))):
            tag = QLabel(tr(label))
            tag.setStyleSheet(_muted_qss('fg-dim'))
            edit = QLineEdit(text)
            edit.setPlaceholderText(tr('Folder, ZIP or Git revision…') if index == 0
                                    else tr('Optional: folder, ZIP or Git revision…'))
            edit.setClearButtonEnabled(True)
            edit.textChanged.connect(self._text_changed)
            self.edits.append(edit)
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            for caption, handler in (('Folder…', self._browse_folder), ('ZIP…', self._browse_zip)):
                button = QPushButton(tr(caption))
                button.clicked.connect(lambda _c=False, i=index, h=handler: h(i))
                row.addWidget(button)
            recent_button = QToolButton()
            recent_button.setObjectName('recentSource')
            recent_button.setText(tr('Recent'))
            recent_button.setPopupMode(QToolButton.InstantPopup)
            recent_menu = QMenu(recent_button)
            recent_menu.aboutToShow.connect(lambda m=recent_menu, i=index: self._fill_recent(m, i))
            recent_button.setMenu(recent_menu)
            row.addWidget(recent_button)
            kind = _KindLabel(tr, lambda k, i=index: self._prefer_kind(i, k))
            self.kinds.append(kind)
            layout.addWidget(tag)
            layout.addLayout(row)
            layout.addWidget(kind, 0, Qt.AlignLeft)
            if index == 0:
                swap = QPushButton(tr('Swap'))
                swap.setToolTip(tr('Swap CURRENT and Compare with'))
                swap.clicked.connect(self._swap)
                swap_row = QHBoxLayout()
                swap_row.addStretch(1)
                swap_row.addWidget(swap)
                layout.addLayout(swap_row)
        self.previous_link = QPushButton()
        self.previous_link.setFlat(True)
        self.previous_link.setCursor(Qt.PointingHandCursor)
        self.previous_link.setStyleSheet('QPushButton {border:none; text-align:left; padding:0; '
                                         'color:%s;}' % theme.c('accent'))
        self.previous_link.clicked.connect(self._use_previous)
        self.previous_link.hide()
        layout.addWidget(self.previous_link)
        layout.addStretch(1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Cancel).setText(tr('Cancel'))
        self.buttons.button(QDialogButtonBox.Ok).setObjectName('primary')
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(LOOKUP_DELAY_MS)
        self._timer.timeout.connect(self._lookup)
        self._classify_paths()
        self._start_lookup()   # the fields may arrive filled: look them up at once

    # --- classification ---

    def texts(self):
        return tuple(edit.text().strip() for edit in self.edits)

    def _text_changed(self, *_args):
        self._serial += 1
        self._previous = None
        self._classify_paths()
        self._timer.start()

    def _classify_paths(self):
        """Immediate, path-only reading of both fields; anything that is not a
        path waits for the Git lookup."""
        current_text, baseline_text = self.texts()
        fields = []
        for text in (current_text, baseline_text):
            spec = sources.path_spec(text) if text else None
            fields.append(sources.Field(text, (spec,), spec) if spec else sources.Field(text))
        self._fields = tuple(fields)
        self._commits = (None, None)
        # a field switched to Git revision waits for the lookup that honours it
        self._pending = any(f.text and f.chosen is None for f in fields) or any(self._prefer)
        self._show()

    def _lookup(self):
        """After the typing pause: Git lookups for the text that is not a path
        (and for the suggestion), on a worker. The result is dropped when the
        text changed meanwhile."""
        self._start_lookup()

    def _start_lookup(self):
        texts, prefer, serial = self.texts(), tuple(self._prefer), self._serial
        if not any(texts):
            self._pending = False
            self._show()
            return

        def task():
            return self._compute(texts, prefer)

        worker = TaskWorker(task, self)
        self._worker = worker
        worker.finished.connect(lambda w=worker, s=serial, t=texts: self._lookup_done(w, s, t))
        worker.start()

    @staticmethod
    def _compute(texts, prefer):
        fields = sources.classify_pair(texts[0], texts[1], prefer)
        commits = tuple(sources.revision_commit(f.chosen)
                        if f.chosen is not None and f.chosen.kind == GIT else None
                        for f in fields)
        previous = None
        if fields[0].chosen is not None and fields[0].chosen.kind == FOLDER and not texts[1]:
            previous = sources.previous_generation(fields[0].chosen.path)
        return fields, commits, previous

    def _lookup_done(self, worker, serial, texts):
        worker.deleteLater()
        if worker is not self._worker:
            return   # a newer lookup replaced this one
        self._worker = None
        if serial != self._serial or texts != self.texts():
            return   # the text changed meanwhile: a newer lookup is on its way
        if worker.error is not None:
            self._fields = tuple(sources.Field(t, (), None, str(worker.error)) if t else
                                 sources.Field(t) for t in texts)
            self._commits = (None, None)
            self._pending = False
            self._show()
            return
        self.apply_lookup(*worker.result)

    def apply_lookup(self, fields, commits, previous):
        self._fields = tuple(fields)
        self._commits = tuple(commits)
        self._previous = previous
        self._pending = False
        self._show()

    def refresh_now(self):
        """Run the lookup on this thread (what the worker runs); for callers
        that must not wait on a thread."""
        self._timer.stop()
        self._serial += 1
        self.apply_lookup(*self._compute(self.texts(), tuple(self._prefer)))

    def _show(self):
        current, baseline = self._fields
        for kind, field, commit in zip(self.kinds, self._fields, self._commits):
            kind.show_field(field, pending=self._pending and field.text and field.chosen is None,
                            commit=commit)
        previous = self._previous
        show_previous = (previous is not None and not baseline.text and current.chosen is not None
                         and current.chosen.kind == FOLDER)
        if show_previous:
            self.previous_link.setText(self._text('Previous generation: {}', 'HEAD~1 · {} {}'.format(
                previous.short, previous.subject)))
        self.previous_link.setVisible(show_previous)
        ok = bool(current.text) and current.chosen is not None and not self._pending
        if baseline.text:
            ok = ok and baseline.chosen is not None
        self.buttons.button(QDialogButtonBox.Ok).setText(
            self._text('Check and compare' if baseline.text else 'Check'))
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(ok)

    def _prefer_kind(self, index, kind):
        self._prefer[index] = kind
        self.refresh_now()

    def _swap(self):
        first, second = self.edits
        a, b = first.text(), second.text()
        with_blocked = [edit.blockSignals(True) for edit in self.edits]
        first.setText(b)
        second.setText(a)
        for edit, was in zip(self.edits, with_blocked):
            edit.blockSignals(was)
        self._prefer.reverse()
        self._serial += 1
        self._previous = None
        self._classify_paths()
        self._start_lookup()

    def _use_previous(self):
        self.edits[1].setText('HEAD~1')

    # --- browsing, recent ---

    def _browse_folder(self, index):
        mine, other = self.texts()[index], self.texts()[1 - index]
        picked = QFileDialog.getExistingDirectory(
            self, self._text('Select the {} folder', self._text(('CURRENT', 'Compare with')[index])),
            sources.browse_start(mine, other))
        if picked:
            self.edits[index].setText(picked)

    def _browse_zip(self, index):
        mine, other = self.texts()[index], self.texts()[1 - index]
        picked, _ = QFileDialog.getOpenFileName(
            self, self._text('Select the {} zip', self._text(('CURRENT', 'Compare with')[index])),
            sources.browse_start(mine, other), self._text('Zip artifact (*.zip)'))
        if picked:
            self.edits[index].setText(picked)

    def _fill_recent(self, menu, index):
        menu.clear()
        paths = recent_paths(self._recent)
        if not paths:
            menu.addAction(self._text('No recent sources')).setEnabled(False)
        for path in paths:
            action = menu.addAction(Path(path).name or path)
            action.setToolTip(path)
            action.setEnabled(Path(path).exists())
            action.triggered.connect(lambda _c=False, p=path: self.edits[index].setText(p))

    # --- result ---

    def done(self, result):
        """Never close over a running lookup: its thread is a child of the dialog."""
        self._timer.stop()
        self._serial += 1
        for worker in self.findChildren(TaskWorker):
            worker.wait()
        super().done(result)

    def _accept(self):
        current, baseline = self._fields
        if current.chosen is None or (baseline.text and baseline.chosen is None) or self._pending:
            return
        self.chosen = OpenRequest(current.chosen, baseline.chosen if baseline.text else None)
        self.accept()


def pick_open(parent, request=None, recent=()):
    """Run the Open dialog; return an ``OpenRequest`` or None."""
    dlg = OpenDialog(parent, request, recent)
    return dlg.chosen if dlg.exec() else None

