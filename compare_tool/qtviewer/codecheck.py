"""Independent CURRENT-source check workspace; checker policy stays in consistency.py."""

from dataclasses import dataclass
from copy import deepcopy
from pathlib import Path
from pprint import pformat

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFontDatabase, QTextCursor
from PySide6.QtWidgets import (QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QPlainTextEdit, QProgressBar,
                               QPushButton, QSplitter, QTabWidget, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import theme
from ..messages import Message
from ..fix_suggestions import (AutoFixError, apply_auto_fix, auto_fix_suggestion, fail_counts,
                               plan_auto_fix, undo_auto_fix)
from ..zipsource import is_zip
from ..consistency import CATEGORY_LABEL, CHECKER_SCOPE, ignored_explanation
from ..scanner import read_text
from ..syntax import language_for
from .diffpane import DiffEditor
from .i18n import Texts
from .highlight import CodeHighlighter
from .settings import (YamlSettings, load_code_check_defaults, preference_store,
                       save_code_check_defaults)
from .worker import CodeCheckWorker, TaskWorker


_RESULT_ROLES = {
    'FAIL': 'state-error', 'WARN': 'accent', 'UNCHECKED': 'state-busy',
    'EXCEPTION': 'fg-dim', 'IGNORED': 'fg-dim', 'SKIPPED': 'fg-dim',
}


@dataclass(frozen=True)
class CheckContext:
    source: str
    policy: str
    exclude: tuple
    ignore: str


class CodeCheckPage(QWidget):
    """Own inputs/results independently of Compare, including incomplete coverage."""

    activity_changed = Signal()
    # an Auto Fix or Undo wrote into this folder (Compare results there are stale)
    written = Signal(str)

    def __init__(self, current_source, parent=None, texts=None, *, settings=None,
                 may_check=lambda: True, temporary_source=lambda _path: False,
                 may_write=lambda: False, repair_settings=lambda: {'codegen_root': '', 'xsd': ''}):
        super().__init__(parent)
        self._text = Texts() if texts is None else texts
        self._settings = preference_store() if settings is None else settings
        defaults = load_code_check_defaults(self._settings)
        self.policy_path = defaults.config_path
        self._follows_compare = True
        self._run_policy_path = ''
        self._defaults_status = ''
        self._status_text = 'NOT RUN'
        self._summary_text = 'Choose a source and run Code Check to see findings and coverage.'
        self._count_text = 'No results yet'
        self._source_message = ''
        self._result_path = ''
        self._current_source = current_source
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
        self._run_config = ''

        # The page itself is the Code Check view's centre: verdict, findings and
        # coverage. Its other parts -- setup, evidence and the suggested fix --
        # are separate panels the main window docks around it.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(8)
        self.status = QLabel(self._text(self._status_text))
        self.status.setObjectName('checkStatus')

        self.setup_panel = QWidget()
        self.setup_panel.setObjectName('checkSetup')
        self.setup_panel.setMinimumWidth(260)
        form = QVBoxLayout(self.setup_panel)
        form.setContentsMargins(8, 8, 8, 8)
        form.setSpacing(12)
        self.inputs = QGroupBox()   # the dock is titled 'Check setup'
        fields = QVBoxLayout(self.inputs)
        fields.addWidget(self._text.widget(QLabel, 'CURRENT folder or ZIP'))
        self.source = QLineEdit()
        self._text.bind(self.source.setPlaceholderText, 'Select or drop a folder / ZIP')
        self.source.setClearButtonEnabled(True)
        fields.addWidget(self.source)
        browse = QHBoxLayout()
        folder = self._text.widget(QPushButton, 'Folder…')
        folder.clicked.connect(self._pick_folder)
        archive = self._text.widget(QPushButton, 'ZIP…')
        archive.clicked.connect(self._pick_zip)
        browse.addWidget(folder)
        browse.addWidget(archive)
        fields.addLayout(browse)
        form.addWidget(self.inputs)

        self.scope = self._text.widget(QGroupBox, 'Scope overrides (optional)')
        scope_form = QFormLayout(self.scope)
        self.excludes = QPlainTextEdit()
        self._text.bind(self.excludes.setPlaceholderText, 'Excluded globs, one per line')
        self.excludes.setMaximumHeight(72)
        self.excludes.setPlainText(defaults.excludes)
        self.ignore = QLineEdit()
        self._text.bind(self.ignore.setPlaceholderText, 'Additional ignored-port regex')
        self.ignore.setText(defaults.ignore_regex)
        scope_form.addRow(self._text.widget(QLabel, 'Exclude'), self.excludes)
        scope_form.addRow(self._text.widget(QLabel, 'Ignore ports'), self.ignore)
        form.addWidget(self.scope)
        self.save_defaults = self._text.widget(QPushButton, 'Save scope as default')
        self._text.bind(self.save_defaults.setToolTip,
                        'Remember these scope overrides for the next launch.')
        self.save_defaults.clicked.connect(self._save_defaults)
        form.addWidget(self.save_defaults)
        self.defaults_status = QLabel()
        self.defaults_status.setWordWrap(True)
        self.defaults_status.hide()
        form.addWidget(self.defaults_status)
        self.run_button = self._text.widget(QPushButton, 'Run Code Check')
        self.run_button.setObjectName('runCodeCheck')
        self.run_button.clicked.connect(self.start_check)
        form.addWidget(self.run_button)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        form.addWidget(self.progress)
        form.addStretch()

        self.summary = QLabel(self._text(self._summary_text))
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.PlainText)
        summary_row = QHBoxLayout()
        summary_row.addWidget(self.summary, 1)
        summary_row.addWidget(self.status, 0, Qt.AlignTop)
        layout.addLayout(summary_row)
        self.result_source = QLabel()
        self.result_source.setTextFormat(Qt.PlainText)
        self.result_source.setWordWrap(True)
        self.result_source.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result_source.hide()
        layout.addWidget(self.result_source)
        self.tabs = QTabWidget()
        findings = QWidget()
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
        self._text.bind(self.search.setPlaceholderText, 'Filter by rule, file, runnable or API…')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter_rows)
        self.search.setEnabled(False)
        filters.addWidget(self.severity)
        filters.addWidget(self.search, 1)
        self.visible_count = QLabel(self._text(self._count_text))
        filters.addWidget(self.visible_count)
        # the whole repair: one button that fixes every codegen error at once,
        # and one that reverts the last such write of this session
        self.auto_fix_button = QPushButton()
        self.auto_fix_button.setObjectName('autoFix')
        self.auto_fix_button.clicked.connect(self._apply_fix)
        self.undo_button = self._text.widget(QPushButton, 'Undo')
        self.undo_button.setObjectName('undoFix')
        self.undo_button.clicked.connect(self._undo_fix)
        finding_layout.addLayout(filters)
        # why Auto Fix is off, or what the last write did -- never a path
        self.fix_status = QLabel()
        self.fix_status.setObjectName('fixStatus')
        self.fix_status.setWordWrap(True)
        self.fix_status.setTextFormat(Qt.PlainText)
        self.fix_status.hide()
        fix_row = QHBoxLayout()
        fix_row.addWidget(self.auto_fix_button)
        fix_row.addWidget(self.undo_button)
        fix_row.addWidget(self.fix_status, 1)
        fix_row.addStretch()   # buttons keep their size while the status is hidden
        finding_layout.addLayout(fix_row)
        self.findings = QTreeWidget()
        self._text.bind_labels(self.findings.setHeaderLabels, ['Result', 'Rule / Reason', 'File', 'Line', 'Function / Runnable', 'API / Access'])
        self.findings.setRootIsDecorated(False)
        self.findings.setAlternatingRowColors(True)
        self.findings.setUniformRowHeights(True)
        self.findings.header().setSectionResizeMode(QHeaderView.Interactive)
        for col, width in enumerate((90, 235, 160, 55, 150, 200)):
            self.findings.setColumnWidth(col, width)
        self.findings.itemSelectionChanged.connect(self._select_finding)
        finding_layout.addWidget(self.findings, 1)
        self.tabs.addTab(findings, '')
        self._text.bind(self.tabs.setTabText, 'Findings', 0)
        self.coverage = self._text_box('Coverage and effective policy appear after a check.')
        self.tabs.addTab(self.coverage, '')
        self._text.bind(self.tabs.setTabText, 'Coverage && policy', 1)
        layout.addWidget(self.tabs, 1)

        # evidence: the selected result's reason above its source
        self.evidence_panel = QSplitter(Qt.Vertical)
        self.evidence_panel.setObjectName('checkEvidence')
        self.details = self._text_box('Select a result to inspect its reason and source.')
        source_box = QWidget()
        source_layout = QVBoxLayout(source_box)
        source_layout.setContentsMargins(0, 0, 0, 0)
        self.source_location = QLabel(self._text('Source'))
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
        self.evidence_panel.addWidget(self.details)
        self.evidence_panel.addWidget(source_box)
        self.evidence_panel.setSizes([220, 380])

        self.source.textChanged.connect(self._source_changed)
        for edit in (self.ignore, self.excludes):
            edit.textChanged.connect(self._scope_changed)
        self.refresh_current()
        self._inputs_changed()
        self._refresh_fix()
        self.apply_theme()

    def panels(self):
        """The parts the main window docks around this page."""
        return self.setup_panel, self.evidence_panel

    def _text_box(self, placeholder):
        box = QPlainTextEdit()
        box.setReadOnly(True)
        box.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        box.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self._text.bind(box.setPlaceholderText, placeholder)
        return box

    def refresh_current(self):
        if not self._follows_compare or self.is_running():
            return
        source = str(self._current_source() or '')
        if source != self.source.text():
            with QSignalBlocker(self.source):
                self.source.setText(source)
            self._inputs_changed()

    def _source_changed(self, text):
        # An explicit source wins for the session. Clearing it restores the
        # Compare default the next time the workspace is shown.
        self._follows_compare = not text.strip()
        self._inputs_changed()

    def _pick_folder(self):
        path = QFileDialog.getExistingDirectory(self, self._text('CURRENT folder'), self.source.text())
        if path:
            self.source.setText(path)

    def _pick_zip(self):
        path, _ = QFileDialog.getOpenFileName(self, self._text('CURRENT ZIP'), '', self._text('ZIP archives (*.zip);;All files (*)'))
        if path:
            self.source.setText(path)

    def set_policy_path(self, path):
        if path != self.policy_path:
            self.policy_path = path
            self._inputs_changed()

    def _inputs_changed(self):
        if self.check is not None:
            self.invalidate_check()
        self.refresh_run_button()

    def invalidate_check(self):
        self._set_status('STALE — run again', 'state-busy')
        self._drop_fix()
        self._clear_source('Run Code Check again before inspecting source.')
        self._refresh_fix()

    def refresh_run_button(self):
        self.run_button.setEnabled(bool(self.source.text().strip()) and not self.is_running()
                                   and self.may_check())

    def _scope_changed(self):
        self._set_defaults_status('')
        self._inputs_changed()

    def _set_defaults_status(self, text):
        self._defaults_status = text
        self.defaults_status.setText(self._text(text))
        self.defaults_status.setVisible(bool(text))

    def _save_defaults(self):
        defaults = load_code_check_defaults(self._settings)._replace(
            excludes=self.excludes.toPlainText().strip(),
            ignore_regex=self.ignore.text().strip(),
        )
        saved = save_code_check_defaults(self._settings, defaults)
        self._set_defaults_status('Code Check scope saved.' if saved
                                  else 'Code Check scope could not be saved.')

    def is_running(self):
        return bool(self.worker and self.worker.isRunning())

    def input_context(self):
        source = self.source.text().strip()
        return CheckContext(str(Path(source).resolve()) if source else '', self.policy_path,
                            tuple(line.strip() for line in self.excludes.toPlainText().splitlines()
                                  if line.strip()), self.ignore.text().strip())

    def start_check(self, context=None, *, baseline=None, config=None):
        context = context if isinstance(context, CheckContext) else self.input_context()
        if self.is_running() or not self.may_check() or not context.source:
            return
        if config is None and isinstance(self._settings, YamlSettings) and not context.policy:
            config = deepcopy(self._settings.config['code_check']['policy'])
        self.cleanup()
        if baseline is None:
            self._fix_message = ''   # a new check, not the recheck after a write
        self.context = context
        self._recheck_baseline = baseline
        source, config_path, exclude = context.source, context.policy, context.exclude
        self._run_policy_path = config_path
        self._run_config = str(Path(config_path).resolve()) if config_path else (
            'Embedded settings' if config is not None else '')
        self._result_path = source
        self.result_source.setText(self._text('Results for: {}', source))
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
        self.details.clear()
        self._clear_source()
        self.coverage.clear()
        self.severity.setEnabled(False)
        self.search.setEnabled(False)
        self._set_count('Checking…')
        self._set_summary('Checking CURRENT C and ARXML…')
        self._set_status('RUNNING', 'state-busy')
        self.inputs.setEnabled(False)
        self.scope.setEnabled(False)
        self.save_defaults.setEnabled(False)
        self.run_button.setEnabled(False)
        self.progress.show()
        self.worker = CodeCheckWorker(source, config_path, exclude, context.ignore, self, config=config)
        self.worker.done.connect(self._done)
        self.worker.failed.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self.worker.start()
        self.activity_changed.emit()

    def _finished(self):
        self.inputs.setEnabled(True)
        self.scope.setEnabled(True)
        self.save_defaults.setEnabled(True)
        self.refresh_run_button()
        self.progress.hide()
        self.refresh_current()
        if self.check is not None and self.context != self.input_context():
            self.invalidate_check()
        self.activity_changed.emit()
        self._plan_fix()

    def _done(self, check, root):
        self.check, self.root = check, Path(root)
        status = check.status
        role = {'FAIL': 'state-error', 'INCOMPLETE': 'state-error', 'NOT CHECKED': 'fg-dim'}
        self._set_status(status, role.get(status, 'state-ready'))
        ignored_items = check.ignored_items
        self._rows = [(f['severity'].upper(), f) for f in check.findings]
        self._rows += [('UNCHECKED', f) for f in check.skipped_accesses]
        self._rows += [('EXCEPTION', f) for f in check.exemptions]
        self._rows += [('IGNORED', f) for f in ignored_items]
        self._rows += [('SKIPPED', f) for f in check.skipped_findings]
        self._set_summary(Message(
            '{} FAIL  ·  {} WARN  ·  {} UNCHECKED\n'
            '{} scoped exceptions  ·  {} IGNORED  ·  {} SKIPPED',
            sum(f['severity'] == 'fail' for f in check.findings),
            sum(f['severity'] == 'warn' for f in check.findings),
            len(check.skipped_accesses), len(check.exemptions),
            len(ignored_items), check.skipped_rules))
        if (self._recheck_baseline is not None and self._recheck_baseline.exit_code != 2
                and check.exit_code != 2):
            previous, actual = fail_counts(self._recheck_baseline), fail_counts(check)
            self._set_summary(Message('{}\nRecheck: {} resolved · {} remaining · {} new FAIL',
                                      self._summary_text, sum((previous - actual).values()),
                                      sum((actual & previous).values()), sum((actual - previous).values())))
        self._show_coverage(check)
        self.tabs.setCurrentIndex(1 if check.notes and not self._rows else 0)
        self.severity.setEnabled(True)
        self.search.setEnabled(True)
        self._filter_rows()

    def _set_summary(self, message):
        self._summary_text = message
        summary = self._text(message)
        if self.check and self.check.notes:
            summary += '\n' + self._text('Applied settings in Coverage & policy.')
        self.summary.setText(summary)

    def _set_count(self, message):
        self._count_text = message
        self.visible_count.setText(self._text(message))

    def _config_text(self):
        return self._text('Config: {}', self._run_config or self._text('Built-in defaults'))

    def _show_coverage(self, check):
        """Show coverage totals and effective settings alongside the result rows."""
        tr = self._text
        lines = [
            tr('{} C file(s), {} ARXML file(s), {} access point(s)',
               check.c_files_scanned, check.arxml_files_scanned, check.access_points_detected),
            tr('{} / {} RTE call(s) checked', check.checked_calls, check.rte_calls_detected),
            '', self._config_text(),
        ]
        if check.ignored_coverage_summary:
            lines.append(tr(check.ignored_coverage_summary))
        if check.notes:
            lines.extend(['', tr('Applied settings:')] + [tr(note) for note in check.notes])
        if check.skipped_rules:
            lines.append(tr('{} finding(s) skipped by rule configuration.', check.skipped_rules))
        if check.ignored_accesses:
            lines.append(tr('{} RTE access(es) ignored by the configured port regex.', check.ignored_accesses))
        lines.extend(['', tr(CHECKER_SCOPE)])
        self._set_text_preserve_scroll(self.coverage, '\n'.join(lines))

    @staticmethod
    def _set_text_preserve_scroll(widget, text):
        scroll = widget.verticalScrollBar().value()
        widget.setPlainText(text)
        widget.verticalScrollBar().setValue(scroll)

    def _failed(self, message):
        self._set_status('INCOMPLETE', 'state-error')
        self._set_summary(Message('Code Check could not complete: {}', message))
        self.coverage.setPlainText(self._config_text())
        self._set_count('No results — check did not complete')

    def retranslate(self):
        tr = self._text
        self.status.setText(tr(self._status_text))
        self._set_defaults_status(self._defaults_status)
        self._set_summary(self._summary_text)
        self._set_count(self._count_text)
        if self._result_path:
            self.result_source.setText(tr('Results for: {}', self._result_path))
        if self.check:
            self._show_coverage(self.check)
        elif self.coverage.toPlainText():
            self.coverage.setPlainText(self._config_text())
        item = self.findings.currentItem()
        self._refresh_fix()
        if item is not None:
            self._show_details(*self._rows[item.data(0, Qt.UserRole)])
        if not self.source_location.toolTip():
            self.source_location.setText(tr('Source'))
            if self._source_message:
                self._set_text_preserve_scroll(self.source_preview, tr(self._source_message))

    @staticmethod
    def _columns(severity, finding):
        call = finding.get('call')
        return [severity, finding['reason'],
                call.file if call else finding.get('file') or finding.get('arxml_file', ''),
                str(call.line) if call else '',
                (call.function or '') if call else finding.get('runnable', ''),
                call.api if call else ' / '.join(str(finding[k]) for k in ('port', 'data_element') if k in finding)]

    def _filter_rows(self):
        self.details.clear()
        self._clear_source()
        wanted = self.severity.currentData()
        query = self.search.text().casefold().strip()
        items = []
        for index, (severity, finding) in enumerate(self._rows):
            columns = self._columns(severity, finding)
            if wanted and severity != wanted:
                continue
            if query and query not in (' '.join(columns) + ' ' + pformat(finding)).casefold():
                continue
            item = QTreeWidgetItem(columns)
            item.setData(0, Qt.UserRole, index)
            for col, value in enumerate(columns):
                item.setToolTip(col, value)
            item.setForeground(0, QBrush(QColor(theme.c(_RESULT_ROLES[severity]))))
            items.append(item)
        with QSignalBlocker(self.findings):
            self.findings.clear()
            self.findings.addTopLevelItems(items)
            if items:
                self.findings.setCurrentItem(items[0])
        count = len(items)
        self._set_count(Message('{} of {} results shown', count, len(self._rows))
                        if self._rows else ('No findings or coverage items.' if self.check else 'No results yet'))
        self._select_finding()

    def _show_details(self, severity, finding):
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
        self._set_text_preserve_scroll(self.details, '\n\n'.join(lines))

    def _select_finding(self):
        item = self.findings.currentItem()
        if item is None:
            return
        severity, finding = self._rows[item.data(0, Qt.UserRole)]
        self._show_details(severity, finding)
        call = finding.get('call')
        rel = item.text(2)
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
                and not is_zip(Path(self.context.source))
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
        elif context is not None:
            if context.source != self.input_context().source:
                # an Undo of a folder no longer shown: show that folder again,
                # so its recheck is the current result, not a stale one
                with QSignalBlocker(self.source):
                    self.source.setText(context.source)
                self._follows_compare = False
            # always check again: what the write changed is what counts
            self.start_check(context, baseline=check, config=config)
        if touched is not None:
            self.written.emit(str(touched))

    def resume_recheck(self):
        """The window stayed open after all: run the recheck a write skipped."""
        pending, self._pending_recheck = self._pending_recheck, None
        if pending is not None and not self.is_running():
            context, config, check = pending
            self.start_check(context, baseline=check, config=config)

    def _refresh_fix(self):
        tr = self._text
        if not self.is_running():
            for widget in (self.inputs, self.scope, self.save_defaults):
                widget.setEnabled(not self.writing)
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
        self.source_location.setText(self._text('Source'))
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
        # the run button lives in the docked setup panel, outside this page
        for widget in (self, self.setup_panel):
            widget.setStyleSheet(self._status_qss())
        self._paint_findings()

    def _status_qss(self):
        return ('QLabel#checkStatus {color:%s; background:%s; padding:7px 14px; '
                          'border-radius:4px; font-weight:bold;} '
                          'QPushButton#runCodeCheck {background:%s; color:%s; border:1px solid %s; '
                          'border-radius:4px; padding:10px; font-weight:bold;} '
                          'QPushButton#runCodeCheck:disabled {background:%s; color:%s;}' % (
                              theme.c(self._status_role), theme.c('panel-3'),
                              theme.c('chrome-checked-bg'), theme.c('chrome-checked-fg'),
                              theme.c('chrome-checked-bg'),
                              theme.c('panel-3'), theme.c('fg-muted')))

    def _paint_findings(self):
        for i in range(self.findings.topLevelItemCount()):
            item = self.findings.topLevelItem(i)
            role = _RESULT_ROLES[self._rows[item.data(0, Qt.UserRole)][0]]
            item.setForeground(0, QBrush(QColor(theme.c(role))))

    def cleanup(self):
        self._drop_fix()
        if self.worker and not self.worker.isRunning():
            self.worker.cleanup()
            self.worker.deleteLater()
            self.worker = None
