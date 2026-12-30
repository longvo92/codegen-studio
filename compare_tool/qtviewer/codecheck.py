"""Independent CURRENT-source check workspace; checker policy stays in consistency.py."""

from dataclasses import dataclass
from copy import deepcopy
from pathlib import Path
from pprint import pformat

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFontDatabase, QIcon, QTextCursor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QPlainTextEdit, QProgressBar,
                               QPushButton, QStackedWidget, QStyledItemDelegate, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import config as app_config
from .. import theme
from ..messages import Message
from ..fix_suggestions import (AutoFixError, apply_auto_fix, auto_fix_suggestion, fail_counts,
                               finding_key,
                               plan_auto_fix, undo_auto_fix)
from ..consistency import (CATEGORY_LABEL, CHECKER_SCOPE, finding_detail, finding_location,
                           ignored_explanation)
from ..scanner import read_text
from ..search_query import parse as parse_query
from ..syntax import language_for
from .diffpane import DiffEditor
from .i18n import Texts
from .highlight import CodeHighlighter
from .icons import icon
from .searchbox import CHECK_KEYS_LINE, problem_label, show_problems, syntax_tooltip
from .worker import CodeCheckWorker, TaskWorker


_RESULT_ROLES = {
    'FAIL': 'state-error', 'WARN': 'accent', 'UNCHECKED': 'state-busy',
    'EXCEPTION': 'fg-dim', 'IGNORED': 'fg-dim', 'SKIPPED': 'fg-dim',
}
# rows that explain coverage rather than report a problem: hidden until
# "Show ignored" is on (UNCHECKED always shows -- it makes a result INCOMPLETE)
_QUIET = frozenset(('IGNORED', 'EXCEPTION', 'SKIPPED'))
# the filter keys Code Check offers (search_query); the Files-only keys
# (status:, model:) are reported as problems here
CHECK_KEYS = frozenset({'result', 'type', 'file', 'path', 'ext'})
_COLUMNS = ['Result', 'Type', 'Problem', 'Location']


class _LocationDelegate(QStyledItemDelegate):
    """Keep the filename and line visible when the path is long."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.textElideMode = Qt.ElideMiddle


@dataclass(frozen=True)
class CheckContext:
    source: str
    exclude: tuple
    ignore: str


class CodeCheckPage(QWidget):
    """Own inputs/results independently of Compare, including incomplete coverage."""

    activity_changed = Signal()
    # an Auto Fix or Undo wrote into this folder (Compare results there are stale)
    written = Signal(str)

    def __init__(self, parent=None, texts=None, *, check_settings=None,
                 may_check=lambda: True, temporary_source=lambda _path: False,
                 may_write=lambda: False, repair_settings=lambda: {'codegen_root': '', 'xsd': ''}):
        super().__init__(parent)
        self._text = Texts() if texts is None else texts
        # the ``code_check`` section of the settings in use: scope and policy
        self.check_settings = check_settings or (lambda: app_config.defaults()['code_check'])
        self._status_text = 'NOT RUN'
        self._summary_text = 'Drop a folder or ZIP here, or use Ctrl+O.'
        self._count_text = 'No results yet'
        self._source_message = ''
        self._result_path = ''
        # the one CURRENT this page checks: set by File > Open…, Git
        # compare, Recent sources or a drop (``set_source``)
        self._source = ''
        self._display = ''   # what to call it when the folder is a ZIP's or a revision's
        self._queued = False   # a source change waiting for the running check
        self.worker = None
        # Auto Fix: the decision for the shown result (``plan_auto_fix`` on a
        # worker), the running write (apply or undo), and the last write of
        # this session that Undo reverts. One writer: this page.
        self.fix_worker = None
        self.write_worker = None
        self.auto_fix = None
        self.undo_record = None
        self._undo_context = None   # (CheckContext, policy) the undo record wrote into
        self._pending_recheck = None   # a write's recheck skipped while closing
        self._fix_message = ''
        self.may_check = may_check
        self.may_write = may_write
        self.repair_settings = repair_settings
        self.temporary_source = temporary_source
        self.context = None
        self._recheck_baseline = None
        self.check = None
        self.root = None
        self._rows = []
        self._status_role = 'state-idle'

        # The page itself is the Code Check view's centre: verdict, findings and
        # coverage. Its other parts -- setup, evidence and the suggested fix --
        # are separate panels the main window docks around it.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(8)
        self.status = QLabel(self._text(self._status_text))
        self.status.setObjectName('checkStatus')

        # a running check: a thin busy bar beside the verdict
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setMaximumWidth(160)
        self.progress.setTextVisible(False)
        self.progress.hide()

        self.summary = QLabel(self._text(self._summary_text))
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.PlainText)
        summary_row = QHBoxLayout()
        summary_row.addWidget(self.summary, 1)
        summary_row.addWidget(self.progress, 0, Qt.AlignTop)
        summary_row.addWidget(self.status, 0, Qt.AlignTop)
        layout.addLayout(summary_row)
        self.result_source = QLabel()
        self.result_source.setObjectName('resultSource')
        self.result_source.setMinimumWidth(1)
        self.result_source.setTextFormat(Qt.PlainText)
        self.result_source.setWordWrap(True)
        self.result_source.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result_source.hide()
        layout.addWidget(self.result_source)
        self.landing = QWidget()
        welcome = QVBoxLayout(self.landing)
        welcome.setSpacing(12)
        welcome.addStretch()
        heading = self._text.widget(QLabel, 'Check generated code')
        heading.setObjectName('welcomeTitle')
        welcome.addWidget(heading, 0, Qt.AlignHCenter)
        hint = self._text.widget(QLabel, 'Open CURRENT for Code Check. Add a BASELINE to compare changes.')
        hint.setAlignment(Qt.AlignCenter)
        hint.setWordWrap(True)
        welcome.addWidget(hint)
        self.open_button = QToolButton()
        self.open_button.setObjectName('startReview')
        self.open_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.open_button.setFocusPolicy(Qt.StrongFocus)
        welcome.addWidget(self.open_button, 0, Qt.AlignHCenter)
        welcome.addStretch()
        layout.addWidget(self.landing, 1)
        findings = self.results_panel = QWidget()
        findings.hide()
        finding_layout = QVBoxLayout(findings)
        finding_layout.setContentsMargins(0, 8, 0, 0)
        filters = QHBoxLayout()
        self.severity = QComboBox()
        self.severity.addItem(self._text('All results'), '')
        for result in _RESULT_ROLES:
            self.severity.addItem(result, result)
        self._text.bind(self.severity.setItemText, 'All results', 0)
        self.severity.currentIndexChanged.connect(self._filter_rows)
        self.severity.setEnabled(False)
        self.search = QLineEdit()
        self._text.bind(self.search.setPlaceholderText, 'Filter: rule, file, result:FAIL, -type:…')
        self._text.bind_rendered(self.search.setToolTip,
                                 lambda tr: syntax_tooltip(tr, CHECK_KEYS_LINE))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter_rows)
        self.search.setEnabled(False)
        self.show_ignored = self._text.widget(QCheckBox, 'Show ignored')
        self._text.bind(self.show_ignored.setToolTip,
                        'Also list IGNORED, EXCEPTION and SKIPPED rows: coverage limits, '
                        'scoped exceptions and skipped rules.')
        self.show_ignored.toggled.connect(self._filter_rows)
        filters.addWidget(self.severity)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.show_ignored)
        self.visible_count = QLabel(self._text(self._count_text))
        self.visible_count.setObjectName('filterCount')
        # the whole repair: one button that fixes every codegen error at once,
        # and one that reverts the last such write of this session
        self.auto_fix_button = QPushButton()
        self.auto_fix_button.setObjectName('autoFix')
        self.auto_fix_button.clicked.connect(self._apply_fix)
        self.undo_button = self._text.widget(QPushButton, 'Undo')
        self.undo_button.setObjectName('undoFix')
        self.undo_button.clicked.connect(self._undo_fix)
        finding_layout.addLayout(filters)
        self.filter_problems = problem_label()
        finding_layout.addWidget(self.filter_problems)
        # why Auto Fix is off, or what the last write did -- never a path
        self.fix_status = QLabel()
        self.fix_status.setObjectName('fixStatus')
        self.fix_status.setWordWrap(True)
        self.fix_status.setTextFormat(Qt.PlainText)
        self.fix_status.hide()
        fix_row = QHBoxLayout()
        fix_row.addWidget(self.auto_fix_button)
        fix_row.addWidget(self.undo_button)
        fix_row.addStretch()
        fix_row.addWidget(self.visible_count, 0, Qt.AlignRight)
        self.findings = QTreeWidget()
        self.findings.setItemDelegateForColumn(3, _LocationDelegate(self.findings))
        self._text.bind_labels(self.findings.setHeaderLabels, _COLUMNS)
        self.findings.setRootIsDecorated(False)
        self.findings.setAlternatingRowColors(True)
        self.findings.setUniformRowHeights(True)
        self.findings.header().setSectionResizeMode(QHeaderView.Interactive)
        self.findings.header().setStretchLastSection(False)
        self.findings.header().setSectionResizeMode(2, QHeaderView.Stretch)
        for col, width in ((0, 94), (1, 112), (3, 148)):
            self.findings.setColumnWidth(col, width)
        self.findings.itemSelectionChanged.connect(self._select_finding)
        self.result_stack = QStackedWidget()
        self.result_stack.addWidget(self.findings)
        self.notice = QLabel()
        self.notice.setObjectName('resultsNotice')
        self.notice.setAlignment(Qt.AlignCenter)
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.PlainText)
        self.result_stack.addWidget(self.notice)
        finding_layout.addWidget(self.result_stack, 1)
        self.problem = QLabel()
        self.problem.setObjectName('selectedProblem')
        self.problem.setTextFormat(Qt.PlainText)
        self.problem.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.problem.setWordWrap(True)
        self.problem.setMinimumWidth(1)
        self.problem.hide()
        finding_layout.addWidget(self.problem)
        finding_layout.addWidget(self.fix_status)
        finding_layout.addLayout(fix_row)
        layout.addWidget(findings, 1)

        # the code at the selected result; its reason is the row's tooltip
        self.evidence_panel = QWidget()
        self.evidence_panel.setObjectName('checkEvidence')
        source_layout = QVBoxLayout(self.evidence_panel)
        source_layout.setContentsMargins(0, 0, 0, 0)
        self.source_location = QLabel()
        self.source_location.hide()
        self.source_location.setTextFormat(Qt.PlainText)
        self.source_location.setWordWrap(True)
        self.source_location.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # a deep path cannot wrap; it must not widen the docked panel (and with
        # it the window) -- the full path is in the tooltip
        self.source_location.setMinimumWidth(1)
        self.source_preview = DiffEditor()
        self._text.bind(self.source_preview.setPlaceholderText, 'Source context appears here.')
        self.source_preview.zoomStep.connect(self.source_preview.zoom_by)
        self.source_highlighter = CodeHighlighter(self.source_preview.document())
        source_layout.addWidget(self.source_location)
        source_layout.addWidget(self.source_preview, 1)

        self._refresh_fix()
        self.apply_theme()

    def panels(self):
        """The parts the main window docks around this page."""
        return (self.evidence_panel,)

    def _text_box(self, placeholder):
        box = QPlainTextEdit()
        box.setReadOnly(True)
        box.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        box.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self._text.bind(box.setPlaceholderText, placeholder)
        return box

    @property
    def source_path(self):
        """The CURRENT folder this page checks ('' before one is opened)."""
        return self._source

    def set_source(self, path, *, display=None, run=True):
        """Check ``path`` now. Every way of opening a source ends here, so a
        check always follows: a running check finishes first and the new
        source runs right after it (never two at once, never during a write).
        ``run=False`` only selects it. ``path`` is always a folder: a ZIP or a
        Git revision is unpacked first (``sources.resolve``) and ``display``
        names it for the reader."""
        path = str(path or '')
        changed = path != self._source
        self._source = path
        self._display = display or ''
        if changed and self.check is not None:
            self.invalidate_check()
        if not run:
            return
        if self.is_running() or self.writing:
            self._queued = True
            return
        self.start_check()

    def can_run(self):
        return bool(self._source) and not self.is_running() and not self.writing and self.may_check()

    def run(self):
        """Run Code Check again on the current source (the toolbar Run)."""
        if self.can_run():
            self.start_check()

    def invalidate_check(self):
        self._set_status('STALE — run again', 'state-busy')
        self._drop_fix()
        self._clear_source('Run Code Check again before inspecting source.')
        self._refresh_fix()

    def is_running(self):
        return bool(self.worker and self.worker.isRunning())

    def input_context(self):
        """Source plus the scope saved in Settings > Code Check."""
        source = self._source.strip()
        scope = self.check_settings()
        return CheckContext(str(Path(source).resolve()) if source else '',
                            tuple(scope['exclude']), scope['ignore_regex'].strip())

    def start_check(self, context=None, *, baseline=None, config=None):
        context = context if isinstance(context, CheckContext) else self.input_context()
        if self.is_running() or not self.may_check() or not context.source:
            return
        if config is None:
            config = deepcopy(self.check_settings()['policy'])
        self.cleanup()
        self.landing.hide()
        self.problem.hide()
        self.results_panel.show()
        self.show_ignored.setEnabled(False)
        if baseline is None:
            self._fix_message = ''   # a new check, not the recheck after a write
        self.context = context
        self._recheck_baseline = baseline
        source, exclude = context.source, context.exclude
        self._result_path = self._display or source
        self.result_source.setText(self._text('Results for: {}', self._result_path))
        self.result_source.show()
        # A tree reset can emit selection changes before Qt clears the current
        # item. Detach the old rows before replacing their backing results.
        with QSignalBlocker(self.findings), QSignalBlocker(self.severity), QSignalBlocker(self.search):
            self.findings.clear()
            self.severity.setCurrentIndex(0)
            self.search.clear()
        self.check = None
        self.root = None
        self._rows = []
        self._refresh_fix()
        self._clear_source()
        self.severity.setEnabled(False)
        self.search.setEnabled(False)
        self._set_count('Checking…')
        self._set_summary('Checking CURRENT C and ARXML…')
        self._set_coverage_tooltip(None)
        self._set_status('RUNNING', 'state-busy')
        self._queued = False
        self.progress.show()
        self.worker = CodeCheckWorker(source, config, exclude, context.ignore, self)
        self.worker.done.connect(self._done)
        self.worker.failed.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self.worker.start()
        self.activity_changed.emit()

    def _finished(self):
        self.progress.hide()
        if self._queued:
            # the source (or scope) changed while this ran: check that now
            self._queued = False
            self.start_check()
            if self.is_running():
                self.activity_changed.emit()
                return
            # it could not start (closing): keep it for resume_recheck, and
            # mark what is shown as stale below
            self._queued = True
        if self.check is not None and self.context != self.input_context():
            self.invalidate_check()
        self.activity_changed.emit()
        self._plan_fix()

    def _done(self, check, root):
        self.check, self.root = check, Path(root)
        self.show_ignored.setEnabled(True)
        status = check.status
        role = {'FAIL': 'state-error', 'INCOMPLETE': 'state-error', 'NOT CHECKED': 'fg-dim'}
        self._set_status(status, role.get(status, 'state-ready'))
        ignored_items = check.ignored_items
        self._rows = [(f['severity'].upper(), f) for f in check.findings]
        self._rows += [('UNCHECKED', f) for f in check.skipped_accesses]
        self._rows += [('EXCEPTION', f) for f in check.exemptions]
        self._rows += [('IGNORED', f) for f in ignored_items]
        self._rows += [('SKIPPED', f) for f in check.skipped_findings]
        quiet = sum(severity in _QUIET for severity, _finding in self._rows)
        counts = Message('{} FAIL  ·  {} WARN  ·  {} UNCHECKED',
                         sum(f['severity'] == 'fail' for f in check.findings),
                         sum(f['severity'] == 'warn' for f in check.findings),
                         len(check.skipped_accesses))
        # what "Show ignored" would add, and whether a policy shaped the
        # result, so a quiet or policy-only PASS never looks fully checked
        if quiet:
            counts = Message('{}  ·  {} ignored', counts, quiet)
        if check.notes:
            counts = Message('{}  ·  policy applied', counts)
        self._set_summary(counts)
        self._set_coverage_tooltip(check)
        if (self._recheck_baseline is not None and self._recheck_baseline.exit_code != 2
                and check.exit_code != 2):
            previous, actual = fail_counts(self._recheck_baseline), fail_counts(check)
            self._set_summary(Message('{}\nRecheck: {} resolved · {} remaining · {} new FAIL',
                                      self._summary_text, sum((previous - actual).values()),
                                      sum((actual & previous).values()), sum((actual - previous).values())))
        self.severity.setEnabled(True)
        self.search.setEnabled(True)
        self._filter_rows()

    def _set_summary(self, message):
        self._summary_text = message
        self.summary.setText(self._text(message))

    def _set_coverage_tooltip(self, check):
        """Coverage and the applied policy, on the summary's tooltip: the
        Coverage & policy tab is gone, its facts are not."""
        tr = self._text
        if check is None:
            self.summary.setToolTip('')
            return
        lines = [tr('{} / {} RTE call(s) checked', check.checked_calls, check.rte_calls_detected)]
        if check.ignored_coverage_summary:
            lines.append(tr(check.ignored_coverage_summary))
        if check.skipped_rules:
            lines.append(tr('{} finding(s) skipped by rule configuration.', check.skipped_rules))
        if check.ignored_accesses:
            lines.append(tr('{} RTE access(es) ignored by the configured port regex.',
                            check.ignored_accesses))
        if check.notes:
            lines += [''] + [tr(note) for note in check.notes]
        lines += ['', tr(CHECKER_SCOPE)]
        self.summary.setToolTip('\n'.join(lines))

    def _set_count(self, message):
        self._count_text = message
        self.visible_count.setText(self._text(message))
        has_rows = bool(self.findings.topLevelItemCount())
        self.result_stack.setCurrentWidget(self.findings if has_rows else self.notice)
        self.visible_count.setVisible(bool(self._rows))
        if not has_rows:
            self.notice.setText(self._text('No matching results. Check the filters or Show ignored.')
                                if self._rows else self._text(message))

    @staticmethod
    def _set_text_preserve_scroll(widget, text):
        scroll = widget.verticalScrollBar().value()
        widget.setPlainText(text)
        widget.verticalScrollBar().setValue(scroll)

    def _failed(self, message):
        self._set_status('INCOMPLETE', 'state-error')
        self._set_summary(Message('Code Check could not complete: {}', message))
        self._set_count('No results — check did not complete')

    def retranslate(self):
        tr = self._text
        self.status.setText(tr(self._status_text))
        self._set_summary(self._summary_text)
        self._set_count(self._count_text)
        if self._result_path:
            self.result_source.setText(tr('Results for: {}', self._result_path))
        self._refresh_fix()
        self._set_coverage_tooltip(self.check)
        if self.check is not None:
            self._filter_rows()   # columns and tooltips carry translated text
        if not self.source_location.toolTip() and self._source_message:
            self._set_text_preserve_scroll(self.source_preview, tr(self._source_message))

    def _columns(self, severity, finding):
        tr = self._text
        file, line = finding_location(finding)
        category = finding.get('category')
        detail = finding_detail(finding) or ' / '.join(
            str(finding[key]) for key in ('runnable', 'port', 'data_element') if finding.get(key))
        return [severity, tr(CATEGORY_LABEL[category]) if category else '',
                '{}  —  {}'.format(finding['reason'], detail) if detail else finding['reason'],
                '{}:{}'.format(file, line) if line is not None else (file or '')]

    def _filter_rows(self):
        current = self.findings.currentItem()
        keep = current.data(0, Qt.UserRole) if current is not None else None
        self._clear_source()
        wanted = self.severity.currentData()
        show_quiet = self.show_ignored.isChecked()
        query = parse_query(self.search.text(), allowed_keys=CHECK_KEYS)
        show_problems(self.filter_problems, self._text, query.problems)
        # an explicit IGNORED/EXCEPTION/SKIPPED, in the combo or as result:,
        # shows those rows too
        asked = query.wanted('result') | {wanted}
        fixes = self.auto_fix.fixes if self.auto_fix is not None else frozenset()
        items, selected = [], None
        for index, (severity, finding) in enumerate(self._rows):
            if wanted and severity != wanted:
                continue
            if severity in _QUIET and not (show_quiet or severity in asked):
                continue
            columns = self._columns(severity, finding)
            if not query.empty and not query.matches(
                    self._search_fields(severity, finding, columns)):
                continue
            item = QTreeWidgetItem(columns)
            item.setData(0, Qt.UserRole, index)
            reason = '\n'.join(self._detail_lines(severity, finding))
            for col in range(len(columns)):
                item.setToolTip(col, reason)
            item.setForeground(0, QBrush(QColor(theme.c(_RESULT_ROLES[severity]))))
            self._mark(item, severity == 'FAIL' and finding_key(finding) in fixes)
            items.append(item)
            if index == keep:
                selected = item
        with QSignalBlocker(self.findings):
            self.findings.clear()
            self.findings.addTopLevelItems(items)
            if items:
                self.findings.setCurrentItem(selected or items[0])
        count = len(items)
        self._set_count(Message('{} of {} results shown', count, len(self._rows))
                        if self._rows else ('No findings or coverage items.' if self.check else 'No results yet'))
        self._select_finding()

    @staticmethod
    def _search_fields(severity, finding, columns):
        """What the filter matches a row against: a bare word the columns and
        the whole finding (as before), `type:` the category key and its label
        (English and shown), `file:`/`path:`/`ext:` the location."""
        file = finding_location(finding)[0] or ''
        category = finding.get('category')
        types = frozenset((category, CATEGORY_LABEL[category], columns[1])) if category else ''
        return {'text': ' '.join(columns) + ' ' + pformat(finding), 'result': severity,
                'type': types, 'file': file, 'path': file}

    _FIXABLE = Qt.UserRole + 1

    def _mark(self, item, fixable):
        item.setIcon(0, icon('review-accept', 'state-ready') if fixable else QIcon())
        item.setData(0, self._FIXABLE, fixable)

    def _mark_fixable(self):
        """Follow the Auto Fix decision on the shown rows: a mark only while
        the whole fix is available, on the rows it fixes."""
        fixes = self.auto_fix.fixes if self.auto_fix is not None else frozenset()
        for i in range(self.findings.topLevelItemCount()):
            item = self.findings.topLevelItem(i)
            severity, finding = self._rows[item.data(0, Qt.UserRole)]
            self._mark(item, severity == 'FAIL' and finding_key(finding) in fixes)
            # the reason names what Auto Fix will do: it follows the decision too
            reason = '\n'.join(self._detail_lines(severity, finding))
            for col in range(item.columnCount()):
                item.setToolTip(col, reason)

    def selected_reason(self):
        """The reason of the selected row: its tooltip."""
        item = self.findings.currentItem()
        return item.toolTip(0) if item is not None else ''

    def _detail_lines(self, severity, finding):
        tr = self._text
        lines = [severity + ' — ' + finding['reason']]
        if 'category' in finding:
            # the same type words the terminal prints after the location
            lines.append(tr('Type') + ': ' + tr(CATEGORY_LABEL[finding['category']]))
        if severity in ('FAIL', 'WARN', 'IGNORED', 'UNCHECKED'):
            fix = auto_fix_suggestion(finding, self.auto_fix)
            if fix:
                lines.append(tr('Suggested fix') + ': ' + tr(fix))
        if severity == 'IGNORED':
            lines.append(tr(ignored_explanation(finding)))
        elif severity == 'SKIPPED':
            lines.append(tr('Rule configured as skip.'))
        for key, value in finding.items():
            if key not in ('call', 'reason', 'severity', 'pattern', 'category'):
                lines.append('{}: {}'.format(tr(key.replace('_', ' ').capitalize()),
                                             tr(value) if isinstance(value, Message)
                                             else value if isinstance(value, str) else pformat(value)))
        call = finding.get('call')
        if call:
            lines.extend([tr('File: {}:{}', call.file, call.line),
                          tr('Function: {}', call.function or tr('(unresolved)')), 'API: ' + call.api])
        return lines

    def _select_finding(self):
        item = self.findings.currentItem()
        self.problem.setVisible(item is not None)
        self.problem.setText(item.text(2) if item else '')
        if item is None:
            return
        severity, finding = self._rows[item.data(0, Qt.UserRole)]
        call = finding.get('call')
        rel = finding_location(finding)[0]
        if self._status_text == 'STALE — run again':
            self._clear_source('Run Code Check again before inspecting source.')
            return
        if not self.root or not rel or rel == '.':
            self._clear_source('No source location for this result.')
            return
        try:
            path = (self.root / rel).resolve()
            if self.root.resolve() not in path.parents:
                raise ValueError('source location is outside CURRENT')
            source = read_text(path)
            line = call.line if call else 1
            self.source_location.setText('{}:{}'.format(rel, line) if call else rel)
            self.source_location.show()
            self.source_location.setToolTip(str(path))
            self.source_highlighter.configure(language_for(rel), repaint=False)
            self.source_preview.setPlainText(source)
            self.source_preview.set_numbers([str(i + 1) for i in range(len(source.splitlines()))])
            self.source_preview.set_current_rows([line - 1] if call else [])
            block = self.source_preview.document().findBlockByNumber(line - 1)
            if block.isValid():
                self.source_preview.setTextCursor(QTextCursor(block))
                self.source_preview.centerCursor()
        except Exception as e:
            self._clear_source(Message('Source could not be read: {}', e))

    # --- Auto Fix -------------------------------------------------------------

    @property
    def writing(self):
        """An Auto Fix or Undo is writing ARXML into CURRENT right now."""
        return self.write_worker is not None

    def _writable(self):
        """Auto Fix writes only into a real folder the reviewer opened, never
        into a ZIP extraction or a Git revision checkout."""
        return (self.context is not None and self.root is not None
                and not self.temporary_source(self.root))

    def _drop_fix(self):
        """The decision belongs to the check it was made for. While a write
        runs, the writer owns it (its staged Source is still being read) and
        ``apply_auto_fix`` closes it when it is done."""
        if self.auto_fix is not None:
            if not self.writing:
                self.auto_fix.close()
            self.auto_fix = None
        self._fix_ticket = None
        self._mark_fixable()

    def repair_settings_changed(self):
        """Codegen folder or XSD changed in Settings: decide again, without
        calling the check itself stale."""
        self._drop_fix()
        self._plan_fix()

    def _plan_fix(self):
        self._refresh_fix()
        if (self.fix_worker is not None or self.writing or self.check is None
                or self.worker is None or self.is_running() or not self.may_check()
                or self._status_text == 'STALE — run again'):
            return
        context, check, root, config = self.context, self.check, self.root, self.worker.config
        settings = dict(self.repair_settings())
        writable = self._writable()
        self._fix_ticket = (check, settings)
        self.fix_worker = TaskWorker(
            lambda: plan_auto_fix(root, check, config, context.exclude, context.ignore,
                                  codegen_root=settings.get('codegen_root', ''),
                                  xsd=settings.get('xsd') or None, writable=writable),
            self)
        self.fix_worker.finished.connect(self._fix_planned)
        self.fix_worker.start()
        self.activity_changed.emit()
        self._refresh_fix()

    def _fix_planned(self):
        worker, self.fix_worker = self.fix_worker, None
        result = worker.result if worker.error is None else None
        ticket = getattr(self, '_fix_ticket', None)
        current = (ticket is not None and ticket[0] is self.check
                   and ticket[1] == dict(self.repair_settings())
                   and self._status_text != 'STALE — run again')
        if current:
            if self.auto_fix is not None:
                self.auto_fix.close()
            self.auto_fix = result
            self._mark_fixable()
            if worker.error is not None:
                self._fix_message = Message('Auto Fix could not be decided: {}', worker.error)
        elif result is not None:
            result.close()   # made for a result that is gone
        worker.deleteLater()
        self.activity_changed.emit()
        self._refresh_fix()
        if not current and self.check is not None and self.auto_fix is None:
            self._plan_fix()   # the settings changed while it ran: decide again

    def _apply_fix(self):
        fix = self.auto_fix
        if not self.auto_fix_button.isEnabled() or fix is None or not fix.available:
            return
        self._start_write(lambda: apply_auto_fix(fix), 'apply')

    def _undo_fix(self):
        record = self.undo_record
        if not self.undo_button.isEnabled() or record is None:
            return
        self._start_write(lambda: undo_auto_fix(record), 'undo')

    def _start_write(self, task, action):
        self._write_action = action
        if action == 'undo' and self._undo_context is not None:
            # the folder the Auto Fix wrote, even if another one is shown now
            context, config = self._undo_context
            check = self.check if self.context == context else None
            self._write_context = (context, config, check)
        else:
            self._write_context = (self.context, self.worker.config if self.worker else None,
                                   self.check)
        self.write_worker = TaskWorker(task, self)
        self.write_worker.finished.connect(self._write_finished)
        self.write_worker.start()
        self._fix_message = 'Auto Fix is writing ARXML…' if action == 'apply' else 'Undoing Auto Fix…'
        self.activity_changed.emit()
        self._refresh_fix()

    def _write_finished(self):
        worker, self.write_worker = self.write_worker, None
        action, (context, config, check) = self._write_action, self._write_context
        error = worker.error
        worker.deleteLater()
        # the plan is spent either way: the next decision comes from the recheck
        self._drop_fix()
        touched = None   # the folder whose files changed, if any did
        if error is None:
            touched = worker.result.master_folder
            if action == 'apply':
                self.undo_record = worker.result
                self._undo_context = (context, config)
                self._fix_message = Message('Auto Fix changed {} ARXML file(s).',
                                            len(worker.result.changed_files))
            else:
                self.undo_record = None
                self._undo_context = None
                self._fix_message = 'Auto Fix undone.'
        else:
            message = error.message if isinstance(error, AutoFixError) else Message(
                'Auto Fix could not write: {}', error)
            result = getattr(error, 'result', None)
            if result is not None and result.can_revert:
                # a half-written CURRENT: Undo is the way back, keep it
                touched = result.master_folder
                self.undo_record = result
                if action == 'apply':
                    self._undo_context = (context, config)
                message = Message('{} Use Undo to restore the files.', message)
            self._fix_message = message
        self.activity_changed.emit()
        self._refresh_fix()
        self._pending_recheck = None
        if context is not None and not self.may_check():
            # closing: the recheck waits, and runs if the close is refused
            self._pending_recheck = (context, config, check)
        elif self._queued:
            # another source was opened during the write: check that one
            self._queued = False
            self.start_check()
        elif context is not None:
            if context.source != self.input_context().source:
                # an Undo of a folder no longer shown: show that folder again,
                # so its recheck is the current result, not a stale one
                self._source = context.source
                self._display = ''   # Undo only reaches plain folders, never a ZIP or a revision
            # always check again: what the write changed is what counts
            self.start_check(context, baseline=check, config=config)
        if touched is not None:
            self.written.emit(str(touched))

    def resume_recheck(self):
        """The window stayed open after all: run the recheck a write skipped."""
        pending, self._pending_recheck = self._pending_recheck, None
        if self.is_running():
            return
        if self._queued:
            self._queued = False
            self.start_check()
        elif pending is not None:
            context, config, check = pending
            self.start_check(context, baseline=check, config=config)

    def _refresh_fix(self):
        tr = self._text
        fix = self.auto_fix
        busy = self.writing or self.fix_worker is not None or self.is_running()
        count = fix.count if fix is not None and fix.available else 0
        self.auto_fix_button.setText(tr('Auto Fix ({})', count) if count else tr('Auto Fix'))
        self.auto_fix_button.setEnabled(bool(count) and not busy and self.may_write())
        self.undo_button.setEnabled(self.undo_record is not None and self.undo_record.can_revert
                                    and not busy and self.may_write())
        if self.writing:
            status = self._fix_message
        elif self.fix_worker is not None:
            status = 'Checking whether Auto Fix can repair the codegen errors…'
        elif fix is not None and fix.blockers:
            status = Message('{}: {}', fix.summary(), fix.blockers[0])
        else:
            status = self._fix_message
        tooltip = (tr(fix.blockers[0]) if fix is not None and fix.blockers and not count
                   else tr('Fix every codegen error at once, then check again.'))
        self.auto_fix_button.setToolTip(tooltip)
        self.undo_button.setToolTip(tr('Revert the last Auto Fix of this session.'))
        self.fix_status.setText(tr(status) if status else '')
        self.fix_status.setVisible(bool(status))

    def _clear_source(self, message=''):
        self.source_highlighter.configure(None, repaint=False)
        self._source_message = message
        self.source_location.clear()
        self.source_location.hide()
        self.source_location.setToolTip('')
        self.source_preview.setPlainText(self._text(message))
        self.source_preview.set_numbers([])
        self.source_preview.set_current_rows([])

    def _set_status(self, text, role):
        self._status_text = text
        self.status.setText(self._text(text))
        self._status_role = role
        self.apply_theme()

    def apply_theme(self):
        self.source_preview.apply_theme()
        self.source_highlighter.apply_theme()
        self.status.setStyleSheet(self._status_qss())
        self._paint_findings()

    def _status_qss(self):
        dark = theme.current() == 'dark'
        colors = {
            'FAIL': ('#ffaaa7', '#52292f') if dark else ('#ac202c', '#ffe4e7'),
            'INCOMPLETE': ('#ffd380', '#493619') if dark else ('#854308', '#ffefca'),
            'PASS': ('#88e2ba', '#163f35') if dark else ('#116345', '#d9f5e9'),
            'RUNNING': ('#c0cbff', '#31385e') if dark else ('#3849aa', '#e3e8ff'),
        }
        fg, bg = colors.get(self._status_text, (theme.c(self._status_role), theme.c('panel-3')))
        return ('color:%s; background:%s; padding:5px 12px; '
                'border-radius:5px; font-weight:bold;' % (fg, bg))

    def _paint_findings(self):
        for i in range(self.findings.topLevelItemCount()):
            item = self.findings.topLevelItem(i)
            role = _RESULT_ROLES[self._rows[item.data(0, Qt.UserRole)][0]]
            item.setForeground(0, QBrush(QColor(theme.c(role))))

    def cleanup(self):
        self._drop_fix()
        if self.worker and not self.worker.isRunning():
            self.worker.deleteLater()
            self.worker = None
