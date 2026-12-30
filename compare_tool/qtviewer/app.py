"""Viewer main window: folder tree on the left, diff pane on the right.

The scan runs on a :class:`ScanWorker` thread; the window only reacts to its
signals. Fail-safe stays first-class: a worker crash or any uncompared path
raises a loud red banner -- an incomplete compare must never look clean.
"""

import shutil
import subprocess
import sys
import tempfile
import webbrowser
from copy import deepcopy
from dataclasses import replace
from functools import partial
from html import escape
from pathlib import Path

from PySide6.QtCore import QByteArray, QSignalBlocker, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QActionGroup, QBrush, QColor, QDesktopServices, QPalette
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog,
                               QHeaderView, QLabel, QLineEdit,
                               QMenu, QMessageBox,
                               QDockWidget, QProgressBar, QSizePolicy, QStackedWidget, QStyle,
                               QTabBar, QToolBar, QToolButton, QTreeWidget, QTreeWidgetItem,
                               QTreeWidgetItemIterator,
                               QVBoxLayout, QWidget)

from .. import APP_NAME, filepair, sources, theme, userrules, zipsource
from .. import config as app_config_module
from ..diff_engine import RULES
from ..messages import Message
from ..main import default_report_name
from ..report import file_models, write_report
from ..scanner import summarize
from ..search_query import parse as parse_query
from ..view_model import VERDICT_TEXT, has_visible_change, rule_tally
from .codecheck import CodeCheckPage
from .dialogs import show_about, show_release_notes, show_user_guide
from .diffpane import DiffPane
from .i18n import Texts
from .settings import Preferences, SettingsDialog
from .icons import TINT, app_icon, icon, std_icon
from .gitpicker import pick_commit, ref_label
from .pickers import pick_open
from .shell import AppShell, entry_to_request, request_to_entry
from .summary import SummaryPanel
from .searchbox import TREE_KEYS_LINE, problem_label, show_problems, syntax_tooltip
from .tree import (STATUS, TREE_KEYS, build_nodes, filter_nodes, move_tooltip,
                   status_color)
from .worker import ScanWorker, TaskWorker

REL_ROLE = Qt.UserRole      # a FILE row's relative path (folders: None)
LAYOUT_VERSION = 4          # QMainWindow.saveState version of a view's docks
# Code Check first: it is the default view; Compare is the second
CHECK_VIEW, COMPARE_VIEW = 0, 1
VIEW_KEYS = ('check', 'compare')
STATUS_ROLE = Qt.UserRole + 2
PATH_ROLE = Qt.UserRole + 1  # relative path of any row, file or folder

# Windows can select the file itself inside its folder; anywhere else the most
# a desktop can be asked for is the folder, and the label must not over-claim
_SHOW_FILE = 'Show in Explorer' if sys.platform == 'win32' \
    else 'Open containing folder'


def _open_in_file_manager(path, select=False):
    """Show `path` in the desktop's file manager.

    Explorer takes ``/select,`` to open the containing folder with the file
    highlighted, which is the whole point of asking from a file row -- a
    codegen folder holds hundreds of files. It also exits non-zero on success,
    so its exit code is deliberately not checked. Everywhere else (and for a
    folder row) the containing folder is handed to the desktop.

    Cosmetic by nature: a failure to open a window must not take the compare
    down, so this reports False instead of raising.
    """
    p = Path(path)
    if select and sys.platform == 'win32':
        # one command string, not an argv list: Explorer parses "/select,<path>"
        # itself and list2cmdline's quoting of that single argument breaks it
        try:
            subprocess.Popen('explorer /select,"{}"'.format(p))
            return True
        except OSError:
            pass  # fall through to the plain folder below
    folder = p.parent if (select or p.is_file()) else p
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def _arxml_include():
    """Same include globs run_compare uses for --arxml-only."""
    return tuple('*' + ext for ext, rs in RULES.items() if rs in ('arxml', 'a2l'))


class MainWindow(AppShell):
    def __init__(self, old=None, new=None, exclude=None, arxml_only=None,
                 theme_name=None, project_rules=None, *, rules_warnings=(),
                 settings=None, app_config=None):
        super().__init__()
        self._settings_error = ''
        try:
            self._settings = app_config_module.SettingsStore() if settings is None else settings
        except (OSError, UnicodeError, ValueError) as exc:
            self._settings_error = str(exc)
            self._settings = app_config_module.SettingsStore(recovering=True)
        if app_config is not None:
            self._settings.config = deepcopy(app_config)
        self._prefs = Preferences.from_config(self._config)
        self._text = Texts(self._prefs.language)
        self._init_shell(self._text, self._settings)
        self._theme = theme.set_current(theme_name or self._prefs.theme)
        apply_theme(QApplication.instance())
        self._compare_name = None
        self._banner_message = ''
        self._pool_message = None   # worker processes failed during the last scan
        self._state = ('idle', 'Ready')
        # the folders on disk (a ZIP's or a revision's unpacked copy under
        # _src_temp); what the reviewer named is self._request
        self.old = None
        self.new = None
        self._request = None
        self._current_display = None   # CURRENT's name for Code Check when it is no plain folder
        compare = self._config['compare']
        if exclude is not None:
            compare['exclude'] = list(exclude)
        if arxml_only is not None:
            compare['arxml_only'] = arxml_only
        # the --rules layer of this launch; never written into self._config,
        # so a Settings Save cannot copy a project's rules into settings.yaml
        self._project_rules = project_rules
        self._project_warnings = tuple(rules_warnings)
        self._rules_notice = ''
        self._notice_message = None   # the banner message that is the rules notice
        self._apply_compare_config()
        self._raw_results = {}  # verdicts straight from the scan
        self.results = {}       # ... after the current compare rules
        self.worker = None
        # scratch for materialised sources this session: git checkouts and
        # unpacked zips both land here, and go together on close
        self._src_temp = None
        self._open_worker = None
        self._open_previous_state = ('idle', 'Ready')
        self._old_label = None    # what OLD is, when its folder does not say
        self._new_label = None    # ... and CURRENT, when a zip stands in for it
        # one scan, one automatic jump to the first change. Flipping a compare
        # rule re-judges the same scan and must NOT drag the reviewer off the
        # file they are reading.
        self._autoselect = False

        self.setWindowIcon(app_icon())
        self.resize(1200, 800)
        self.setAcceptDrops(True)  # drop the two folders straight onto the window

        self.banner = QLabel()
        self.banner.setTextFormat(Qt.PlainText)
        self.banner.setVisible(False)
        self.banner.setWordWrap(True)

        self.tree = QTreeWidget()
        self._text.bind_labels(self.tree.setHeaderLabels, ['File', 'Status'])
        self.tree.setUniformRowHeights(True)
        # the name column hugs its content instead of taking a fixed 380 px,
        # so Status sits right next to the file name and never gets pushed out
        # of the panel
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        self.tree.itemSelectionChanged.connect(self._on_select)
        # right-click a row to open that file where it actually lives -- the
        # reviewer's next step after seeing a diff is often the file itself
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)

        # the shared filter language (search_query). A verdict never removes
        # a row on its own: the folder structure must stay stable so the
        # reviewer's bearings do not shift when change categories are folded
        # away. A `status:` key is typed by the reviewer, shown in the box and
        # gone when it is cleared -- the same reasoning as "Hide identical".
        self.filter_edit = QLineEdit()
        self._text.bind(self.filter_edit.setPlaceholderText, 'Filter: path, *.c, status:modified…')
        self._text.bind_rendered(self.filter_edit.setToolTip,
                                 lambda tr: syntax_tooltip(tr, TREE_KEYS_LINE))
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._refresh_tree)
        self.filter_problems = problem_label()
        self.filter_count = QLabel()
        self.filter_count.setObjectName('filterCount')
        self.filter_count.hide()
        self._filter_state = ((), None)   # (problems, (shown, total) or None)

        tree_box = QWidget()
        lv = QVBoxLayout(tree_box)
        lv.setContentsMargins(6, 4, 6, 0)
        lv.setSpacing(4)
        lv.addWidget(self.filter_edit)
        lv.addWidget(self.filter_problems)
        lv.addWidget(self.filter_count)
        lv.addWidget(self.tree, 1)

        # quick-changes rollup under the tree: the same "what changed in the
        # model / calibration" view --arxml-only gives, without leaving the app
        self.summary = SummaryPanel(self._text)
        self.summary.fileActivated.connect(self._jump_to_name)

        self.diff = DiffPane(self._text)

        self._make_actions()

        # Compare view centre: the loud banner over the diff. Its side panels
        # (Files, Quick changes) are docks.
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(self.banner)
        v.addWidget(self.diff, 1)
        self.compare_page = central
        # Code Check is the one ARXML writer: its Auto Fix and Undo buttons
        self.code_check = CodeCheckPage(self, self._text,
                                        check_settings=lambda: self._config['code_check'],
                                        may_check=lambda: not (self._arxml_writing() or
                                                               getattr(self, '_close_pending', False)),
                                        temporary_source=self._temporary_source,
                                        may_write=self._may_write_arxml,
                                        repair_settings=self._repair_settings)
        self.code_check.activity_changed.connect(self._arxml_activity_changed)
        self.code_check.written.connect(self._master_written)

        # One workspace: Compare and Code Check share the window, the sources
        # and the docks. The switch only changes which centre and which panels
        # are in front; each view keeps its own dock layout.
        self.views = QStackedWidget()
        self.views.setObjectName('workspaces')
        self.views.addWidget(self.code_check)
        self.views.addWidget(central)
        self.setCentralWidget(self.views)
        self.view_tabs = QTabBar()
        self.view_tabs.setObjectName('workspaceModes')
        self.view_tabs.setExpanding(False)
        self.view_tabs.setDrawBase(False)
        for i, name in enumerate(('Code Check', 'Compare')):
            self.view_tabs.addTab('')
            self._text.bind(self.view_tabs.setTabText, name, i)
        self.view_tabs.currentChanged.connect(self._show_workspace)
        self.view_bar = QToolBar('Workspace', self)
        self.view_bar.setObjectName('viewBar')
        self.view_bar.setMovable(False)
        self.view_bar.setFloatable(False)
        self.view_bar.toggleViewAction().setVisible(False)
        self.view_bar.addWidget(self.view_tabs)
        self.view_bar.setIconSize(QSize(16, 16))
        self.view_bar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.view_bar.addSeparator()
        self.view_bar.addAction(self.act_open)
        self.code_check.open_button.setDefaultAction(self.act_open)
        # Run: check the current source again, and compare when two are open
        self.act_run = QAction(self)
        self._text.bind(self.act_run.setText, 'Run')
        self._text.bind(self.act_run.setToolTip,
                        'Run Code Check again, and Compare when two sources are open.')
        self.act_run.setShortcut('F5')
        self.act_run.triggered.connect(self._run_all)
        self.view_bar.addAction(self.act_run)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.view_bar.addWidget(spacer)
        self.view_bar.addAction(self.act_export)
        self.view_bar.addSeparator()
        self.view_bar.addAction(self.act_settings)
        focus_filter = QAction(self)
        focus_filter.setShortcut('Ctrl+L')
        focus_filter.triggered.connect(self._focus_filter)
        self.addAction(focus_filter)
        self.addToolBar(Qt.TopToolBarArea, self.view_bar)
        self._view_index = None
        self._layouts = {i: self.window_state.layouts.get(key)
                         for i, key in enumerate(VIEW_KEYS) if self.window_state.layouts.get(key)}
        self._build_docks(tree_box)

        # status bar: a state chip on the LEFT (Ready / Scanning… / Compare
        # incomplete), the verdict counts as a permanent widget on the right so
        # a transient message can never wipe them, and the progress bar.
        self.state_label = QLabel()
        self.state_label.setTextFormat(Qt.RichText)
        self.state_label.setStyleSheet('padding:0 8px;')
        self.statusBar().addWidget(self.state_label)
        # a scan whose worker processes failed is still complete (the pairs were
        # compared in this process), so this is a note, not the red banner
        self.pool_label = QLabel()
        self.pool_label.setTextFormat(Qt.PlainText)
        self.pool_label.setVisible(False)
        self.statusBar().addWidget(self.pool_label)
        self.counts_label = QLabel('')
        self.statusBar().addPermanentWidget(self.counts_label)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(240)
        self.progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.progress)
        self._set_state('idle', 'Ready')
        if self._settings_error:
            self._banner_message = 'Settings could not be loaded: ' + self._settings_error
            self.banner.setText(self._banner_message)
            self.banner.show()
        self._show_rules_notice()

        self._build_toolbar(tree_box)
        self._build_menus()
        self._restore_geometry()
        self.views.currentChanged.connect(self._switch_workspace)
        self._switch_workspace(CHECK_VIEW)
        self._style_widgets()
        self.diff.set_muted_categories(self._muted_categories())
        self._rebuild_rules_menu()

        if old and new:
            self.open_sources(sources.OpenRequest(self._launch_spec(new), self._launch_spec(old)))
        elif old:
            # one folder on the command line: check it, nothing to compare yet
            self.open_sources(sources.OpenRequest(self._launch_spec(old)))
        else:
            # no source yet: invite a drag & drop instead of forcing a modal
            # file dialog on the reviewer the moment the app opens. The chip
            # says the tool's state, nothing else: what to do next is on the
            # landing screen in the middle, in bigger type
            self.diff.show_drop_hint()
            self._set_state('idle', 'Ready')

    @staticmethod
    def _launch_spec(path):
        return sources.path_spec(str(path)) or sources.SourceSpec(sources.FOLDER, str(path))

    def _focus_filter(self):
        if self.views.currentIndex() == COMPARE_VIEW:
            self.files_dock.show()
            self.files_dock.raise_()
            field = self.filter_edit
        else:
            field = self.code_check.search
        if field.isEnabled():
            field.setFocus(Qt.ShortcutFocusReason)
            field.selectAll()

    def _switch_workspace(self, index):
        """Bring a view to the front with its own dock layout: the one the
        reviewer left it in this session or last session, else the default."""
        previous = self._view_index
        if previous is not None and previous != index:
            self._layouts[previous] = bytes(self.saveState(LAYOUT_VERSION))
        self._view_index = index
        saved = self._layouts.get(index)
        if not (saved and self.restoreState(QByteArray(saved), LAYOUT_VERSION)):
            self._apply_default_layout(index)
        with QSignalBlocker(self.view_tabs):
            self.view_tabs.setCurrentIndex(index)
        comparing = index == COMPARE_VIEW
        self.counts_label.setVisible(comparing)
        self._set_state(*self._state)
        writing = self._arxml_writing()
        for action in self._source_actions:
            action.setEnabled(not writing)
        for action in (self.act_first, self.act_prev, self.act_next, self.act_last):
            action.setEnabled(comparing and not writing)
        self.act_export.setEnabled(not writing and bool(self._raw_results))
        self._sync_view_actions()
        self._refresh_run_action()
        self._update_title()

    def _build_docks(self, tree_box):
        """Six panels, three per view. Every one can be closed, moved, floated
        or tabbed, and View lists them all, so a Code Check panel can sit beside
        the diff (or the file tree beside the findings) when that helps."""
        def dock(key, widget, area):
            panel = QDockWidget(self)
            panel.setObjectName(key)
            panel.setWidget(widget)
            panel.setFeatures(QDockWidget.DockWidgetClosable | QDockWidget.DockWidgetMovable
                              | QDockWidget.DockWidgetFloatable)
            self.addDockWidget(area, panel)
            return panel

        left, right = Qt.LeftDockWidgetArea, Qt.RightDockWidgetArea
        self.files_dock = dock('filesDock', tree_box, left)
        self.changes_dock = dock('changesDock', self.summary, left)
        self.evidence_dock = dock('evidenceDock', self.code_check.evidence_panel, right)
        for panel, title in ((self.files_dock, 'Files'), (self.changes_dock, 'Quick changes'),
                             (self.evidence_dock, 'Source')):
            self._text.bind(panel.setWindowTitle, title)
        self.splitDockWidget(self.files_dock, self.changes_dock, Qt.Vertical)
        self.compare_docks = (self.files_dock, self.changes_dock)
        self.check_docks = (self.evidence_dock,)
        self.docks = self.compare_docks + self.check_docks
        # the arrangement as built -- areas, splits, nothing tabbed or floating.
        # A default layout starts from it, so a reset also undoes moves and tabs.
        self._pristine_layout = bytes(self.saveState(LAYOUT_VERSION))

    def _apply_default_layout(self, index):
        self.restoreState(QByteArray(self._pristine_layout), LAYOUT_VERSION)
        for view, docks in ((COMPARE_VIEW, self.compare_docks), (CHECK_VIEW, self.check_docks)):
            for panel in docks:
                panel.setFloating(False)
                panel.setVisible(view == index)
        if index == COMPARE_VIEW:
            self.resizeDocks([self.files_dock], [380], Qt.Horizontal)
            self.resizeDocks([self.files_dock, self.changes_dock],
                             [560, 300], Qt.Vertical)
        else:
            self.resizeDocks([self.evidence_dock], [440], Qt.Horizontal)

    def _reset_layout(self):
        self._layouts.clear()
        self._apply_default_layout(self.views.currentIndex())

    def _remember_layouts(self):
        if self._view_index is not None:
            self._layouts[self._view_index] = bytes(self.saveState(LAYOUT_VERSION))
        self.window_state.layouts = {VIEW_KEYS[i]: state for i, state in self._layouts.items()}

    def _update_title(self):
        title = APP_NAME + ' — ' + self._text(('Code Check', 'Compare')[self.views.currentIndex()])
        if self.views.currentIndex() == COMPARE_VIEW and self._compare_name is not None:
            title += ' — ' + self._compare_name
        self.setWindowTitle(title)

    # tool-state chip on the status bar: a coloured dot plus a word, so the
    # reviewer can tell at a glance whether a result is final or still coming
    _STATE_DOT = {'idle': 'state-idle', 'busy': 'state-busy',
                  'ready': 'state-ready', 'error': 'state-error'}

    def _set_state(self, kind, text):
        dot = theme.c(self._STATE_DOT.get(kind, 'state-idle'))
        self._state = (kind, text)
        self.state_label.setVisible(self.views.currentIndex() == COMPARE_VIEW
                                    or kind in ('busy', 'error'))
        self.state_label.setText(
            '<span style="color:{}; font-size:15px;">●</span>&nbsp; {}'
            .format(dot, escape(self._text(text))))

    # --- theme ---

    def _style_widgets(self):
        """The stylesheets this window sets by hand (the rest is the app-wide
        QSS). One place, so a theme switch is one call."""
        self.banner.setStyleSheet(
            'background:{}; color:{}; padding:6px 10px; font-weight:bold; '
            'border-bottom:1px solid {};'.format(
                theme.c('err-bg'), theme.c('err-fg'), theme.c('err-border')))
        self.counts_label.setStyleSheet('color:{}; padding:0 8px;'
                                        .format(theme.c('st-ign')))
        self.pool_label.setStyleSheet('color:{}; padding:0 8px;'
                                      .format(theme.c('state-busy')))

    @property
    def _config(self):
        """The settings in use (the store's, including launch overrides)."""
        return self._settings.config

    def _apply_compare_config(self):
        compare = self._config['compare']
        self.exclude = tuple(compare['exclude'])
        self.arxml_only = compare['arxml_only']
        self.include = _arxml_include() if self.arxml_only else ()
        # personal settings first, then the project file of this launch
        layers = [app_config_module.settings_layer(self._config)]
        if self._project_rules is not None:
            layers.append(self._project_rules)
        self.user_rules, conflicts = userrules.compile_layers(layers)
        self._rules_notice = '\n'.join(self._project_warnings + tuple(conflicts))

    def _show_rules_notice(self):
        """Show the custom-rule warnings in the banner unless something louder
        (a failed scan, an unreadable settings file) holds it; hide the notice
        again once it no longer applies."""
        holds = self._notice_message is not None and self._banner_message is self._notice_message
        if self._banner_message and not holds:
            return
        if self._rules_notice:
            self._notice_message = Message('Custom rules: {}', self._rules_notice)
            self._banner_message = self._notice_message
            self.banner.setText(self._text(self._banner_message))
            self.banner.setVisible(True)
        elif holds:
            self._clear_banner()

    def _clear_banner(self):
        """Drop the message of the comparison that is gone; the rules notice
        belongs to the launch and the settings, so it comes back."""
        self.banner.setVisible(False)
        self._banner_message = ''
        self._show_rules_notice()

    def _show_settings(self, page=None, *_checked):
        # the dialog edits a draft that holds what the window shows right now
        # (display toggles, the effective theme), so Save keeps them as they are
        draft = deepcopy(self._config)
        shown = self._prefs._replace(theme=self._theme)
        draft['appearance'].update(language=shown.language, theme=shown.theme)
        draft['display'].update(comment=shown.comment, unimportant=shown.unimportant,
                                hide_identical=shown.hide_identical,
                                muted_rules=list(shown.muted_rules))
        # options the dialog has no field for come from the file, not from the
        # settings in use: a launch override (--arxml-only, --max-diff-lines...)
        # must not be written back by an unrelated Save
        try:
            stored = self._settings.stored()
        except (OSError, UnicodeError, ValueError):
            stored = draft
        draft['report'] = deepcopy(stored['report'])
        draft['compare'].update(arxml_only=stored['compare']['arxml_only'],
                                check_consistency=stored['compare']['check_consistency'])
        dialog = SettingsDialog(self, draft, self._text, project_layer=self._project_rules)
        if page:
            dialog.show_page(page)
        try:
            if dialog.exec() == QDialog.Accepted:
                if self._settings_error and not dialog._replaced_config:
                    QMessageBox.warning(self, self._text('Settings'),
                                        self._text('Import a valid config or restore defaults before saving.'))
                    return
                if (self.worker and self.worker.isRunning()) or self.code_check.is_running() or self._arxml_writing():
                    QMessageBox.warning(self, self._text('Settings'), self._text('Wait for the current task to finish.'))
                    return
                previous = self._config
                try:
                    self._settings.save(dialog.config(), recover=dialog._replaced_config)
                except (OSError, UnicodeError, ValueError) as exc:
                    QMessageBox.warning(self, self._text('Settings'), str(exc))
                    return
                if not dialog._replaced_config:
                    # the launch overrides stay in effect for this session
                    self._settings.config['report'] = deepcopy(previous['report'])
                    self._settings.config['compare'].update(
                        arxml_only=previous['compare']['arxml_only'],
                        check_consistency=previous['compare']['check_consistency'])
                updated = self._config
                if self._settings_error:
                    self._clear_banner()
                self._settings_error = ''
                self._apply_preferences(dialog.preferences())
                if previous['code_check'] != updated['code_check']:
                    # policy or scope changed: check again with them
                    self.code_check.invalidate_check()
                    self.code_check.run()
                elif previous['repair'] != updated['repair']:
                    # where the generated ARXML is, or the XSD: the check
                    # itself still stands, only its repair is found again
                    self.code_check.repair_settings_changed()
                if previous['compare'] != updated['compare'] and self._raw_results:
                    self._raw_results = {}
                    self.results = {}
                    self.act_export.setEnabled(False)
                    self._set_state('error', 'STALE — run again')
                self._apply_compare_config()
                self._show_rules_notice()
                self._rebuild_rules_menu()
        finally:
            dialog.deleteLater()

    def _apply_preferences(self, prefs):
        before = self._prefs
        self._prefs = prefs
        if self._text.language != prefs.language:
            self._text.retranslate(prefs.language)
            self._update_title()
            self._set_state(*self._state)
            self._set_pool_message(self._pool_message)
            self.banner.setText(self._text(self._banner_message))
            self._update_counts()
            self.summary.retranslate()
            self.code_check.retranslate()
            self.diff.retranslate()
            self._update_tree_labels()
            self._update_filter_labels()
        self._set_theme(prefs.theme)
        if (before.comment != prefs.comment or before.unimportant != prefs.unimportant
                or before.muted_rules != prefs.muted_rules):
            self._update_compare_visibility()
        if before.hide_identical != prefs.hide_identical:
            self._refresh_tree_keep_selection()
        self._sync_menu_checks()

    # quick switches from the menu bar. Each one saves only its own key, so a
    # launch override (--theme, --exclude, ...) is never written back.

    def _toggle_hide_identical(self, checked):
        self._apply_preferences(self._prefs._replace(theme=self._theme, hide_identical=checked))
        self._save_settings('display', {'hide_identical': checked})

    def _choose_language(self, code, *_checked):
        self._apply_preferences(self._prefs._replace(theme=self._theme, language=code))
        self._save_settings('appearance', {'language': code})

    def _choose_theme(self, name, *_checked):
        # an explicit choice is saved even when it matches a --theme launch
        # override: picking it from the menu is the reviewer asking to keep it
        self._apply_preferences(self._prefs._replace(theme=name))
        self._save_settings('appearance', {'theme': name})

    def _save_settings(self, section, values):
        if not self._settings.save_section(section, values):
            self.statusBar().showMessage(
                self._text('Settings could not be saved for the next launch.'), 5000)

    def _sync_menu_checks(self):
        self.act_hide_identical.setChecked(self._prefs.hide_identical)
        for act in self.language_group.actions():
            act.setChecked(act.data() == self._text.language)
        for act in self.theme_group.actions():
            act.setChecked(act.data() == self._theme)

    def _set_theme(self, name):
        if theme.set_current(name) == self._theme:
            return
        self._theme = theme.current()
        apply_theme(QApplication.instance())
        self._style_widgets()
        self._set_state(*self._state)
        self._apply_icons()
        self.summary.apply_theme()
        self.code_check.apply_theme()
        self.diff.apply_theme()
        it = QTreeWidgetItemIterator(self.tree)
        while it.value():
            item = it.value()
            brush = QBrush(QColor(status_color(item.data(0, STATUS_ROLE))))
            item.setForeground(0, brush)
            item.setForeground(1, brush)
            it += 1

    def _update_tree_labels(self):
        it = QTreeWidgetItemIterator(self.tree)
        while it.value():
            item = it.value()
            rel = item.data(0, REL_ROLE)
            tip = filepair.describe(self.results.get(rel, {})) if rel else ''
            if tip:
                item.setText(1, self._text('{} (moved)', STATUS[item.data(0, STATUS_ROLE)][1]))
                for col in (0, 1):
                    item.setToolTip(col, self._text(tip))
            it += 1

    def _apply_icons(self):
        """Re-tint every shipped glyph for the current chrome."""
        self.act_open.setIcon(std_icon(self, QStyle.SP_DirOpenIcon))
        for act, glyph, role in self._icon_actions:
            checked_role = 'chrome-checked-fg' if act.isCheckable() else None
            act.setIcon(icon(glyph, role or TINT, checked_role=checked_role))

    # --- actions, toolbar, bottom action bar ---

    def _make_actions(self):
        """Every command the window offers, in one place. The bottom bar and
        the toolbar are just two views of these actions, so a button and its
        shortcut can never drift apart."""
        # (action, glyph, role): what _apply_icons re-tints after a theme
        # switch. A QIcon carries baked pixels, so it cannot follow a palette
        # by itself.
        self._icon_actions = []
        # one dialog for every way in: CURRENT, and optionally what to compare it with
        self.act_open = QAction(std_icon(self, QStyle.SP_DirOpenIcon), '', self)
        self._text.bind(self.act_open.setText, 'Open…')
        self.act_open.setShortcut('Ctrl+O')
        self._text.bind(self.act_open.setToolTip,
                        'Check a folder or ZIP — add Compare with to compare it with another '
                        'folder, ZIP or Git revision. Dropping them onto the window works too.')
        self.act_open.triggered.connect(self._pick_sources)

        # a way in of its own, not a follow-up to Open…: this one asks
        # for ONE folder -- the one being reviewed -- and takes the other side
        # from the repository that folder already sits in
        self.act_git = QAction(icon('git-commit'), '', self)
        self._text.bind(self.act_git.setText, 'Git compare…')
        self.act_git.setShortcut('Ctrl+G')
        self._text.bind(self.act_git.setToolTip,
                        'Compare Git commits or compare a commit with the working tree')
        self.act_git.triggered.connect(self._pick_commit)
        self._icon_actions.append((self.act_git, 'git-commit', None))

        self.show_comment = self._compare_toggle(
            'Comment', 'review-comment', self._prefs.comment,
            'Mute Comment differences and skip them in F7/F8 when unchecked.')
        self.show_unimportant = self._compare_toggle(
            'Unimportant', 'circle-minus', self._prefs.unimportant,
            'Mute Unimportant differences and skip them in F7/F8 when unchecked.')

        # First/Last stay inside the open file -- they mean "this file's ends".
        # Previous/Next run off them into the next file with something to
        # review, so a whole compare can be walked on F7/F8 alone.
        nav = (('act_first', 'nav-first-change', 'First change', 'Ctrl+Home',
                self.diff.first_change, 'in this file'),
               ('act_prev', 'nav-prev-change', 'Previous change', 'F7',
                self._prev_change, 'crosses into the previous changed file'),
               ('act_next', 'nav-next-change', 'Next change', 'F8',
                self._next_change, 'crosses into the next changed file'),
               ('act_last', 'nav-last-change', 'Last change', 'Ctrl+End',
                self.diff.last_change, 'in this file'))
        for attr, glyph, text, key, slot, scope in nav:
            act = QAction(icon(glyph), '', self)
            self._text.bind(act.setText, text)
            act.setShortcut(key)
            self._text.bind_rendered(
                act.setToolTip, lambda tr, text=text, key=key, scope=scope:
                tr('{} ({}) — noise is skipped, {}', tr(text), key, tr(scope)))
            act.triggered.connect(slot)
            setattr(self, attr, act)
            self._icon_actions.append((act, glyph, None))
        # these four live in the diff pane's own header, beside the file name
        # they step through -- a bar of their own at the bottom repeated the
        # same "change k of N" the header already shows
        for act in (self.act_first, self.act_prev, self.act_next, self.act_last):
            self.diff.nav_actions.addWidget(self._nav_button(act))

        self.act_export = QAction(icon('export', TINT), '', self)
        self._text.bind(self.act_export.setText, 'Export report…')
        self.act_export.setShortcut('Ctrl+E')
        self.act_export.setEnabled(False)
        self._text.bind(self.act_export.setToolTip,
                        'Write the full HTML report (Ctrl+E) — always the complete scan, never the folded view')
        self.act_export.triggered.connect(self._export_report)
        self._icon_actions.append((self.act_export, 'export', TINT))

        self.act_settings = QAction(self)
        self.act_settings.setObjectName('openSettings')
        self._text.bind(self.act_settings.setText, 'Settings…')
        self.act_settings.setShortcut('Ctrl+,')
        self.act_settings.triggered.connect(partial(self._show_settings, None))
        # the dialog's pages, each one menu click away
        self.act_settings_check = self._settings_page_action('Code Check policy…', 'code_check')
        self.act_settings_compare = self._settings_page_action('Compare rules…', 'compare')

        self.language_group = QActionGroup(self)
        for code, label in (('en', 'English'), ('vi', 'Tiếng Việt')):
            act = QAction(label, self)   # a language is named in itself
            act.setCheckable(True)
            act.setData(code)
            act.triggered.connect(partial(self._choose_language, code))
            self.language_group.addAction(act)
        self.theme_group = QActionGroup(self)
        for name, label in ((theme.LIGHT, 'Light'), (theme.DARK, 'Dark')):
            act = QAction(self)
            self._text.bind(act.setText, label)
            act.setCheckable(True)
            act.setData(name)
            act.triggered.connect(partial(self._choose_theme, name))
            self.theme_group.addAction(act)

        self.act_quit = QAction(self)
        self._text.bind(self.act_quit.setText, 'Quit')
        self.act_quit.setShortcut('Ctrl+Q')
        self.act_quit.triggered.connect(self.close)

        # View: the workspace in front.
        self.view_group = QActionGroup(self)
        self.view_group.setExclusionPolicy(QActionGroup.ExclusionPolicy.ExclusiveOptional)
        self.act_view_check = self._view_action('Code Check', 'Ctrl+1', CHECK_VIEW)
        self.act_view_compare = self._view_action('Compare', 'Ctrl+2', COMPARE_VIEW)
        # a display filter, so it sits in View; Comment and Unimportant are
        # compare rules and stay on the toolbar under the Files tree
        self.act_hide_identical = QAction(self)
        self.act_hide_identical.setCheckable(True)
        self.act_hide_identical.setChecked(self._prefs.hide_identical)
        self._text.bind(self.act_hide_identical.setText, 'Hide identical')
        self._text.bind(self.act_hide_identical.setToolTip, 'Hide only Identical files in the tree.')
        self.act_hide_identical.triggered.connect(self._toggle_hide_identical)

        self.act_reset_layout = QAction(self)
        self._text.bind(self.act_reset_layout.setText, 'Reset layout')
        self._text.bind(self.act_reset_layout.setToolTip,
                        "Put this view's panels back where they start.")
        self.act_reset_layout.triggered.connect(self._reset_layout)

        self.act_guide = QAction(icon('report'), '', self)
        self._text.bind(self.act_guide.setText, 'User guide')
        self.act_guide.setShortcut('F1')
        self._text.bind(self.act_guide.setToolTip, 'How to use the viewer (F1)')
        self.act_guide.triggered.connect(lambda: show_user_guide(self))
        self._icon_actions.append((self.act_guide, 'report', None))

        self.act_notes = QAction(icon('review-resolved'), '', self)
        self._text.bind(self.act_notes.setText, 'Release notes')
        self._text.bind(self.act_notes.setToolTip, 'What changed in this and earlier versions')
        self.act_notes.triggered.connect(lambda: show_release_notes(self))
        self._icon_actions.append((self.act_notes, 'review-resolved', None))

        self.act_about = QAction(app_icon(), '', self)
        self._text.bind(self.act_about.setText, 'About')
        self._text.bind(self.act_about.setToolTip, 'Version, author and license')
        self.act_about.triggered.connect(lambda: show_about(self))

        # the bottom-bar buttons do not register shortcuts themselves, so the
        # window must hold these actions for F7/F8/Ctrl+E to fire wherever the
        # focus happens to be
        for act in (self.act_first, self.act_prev, self.act_next,
                    self.act_last, self.act_export):
            self.addAction(act)

    def _settings_page_action(self, text, page):
        act = QAction(self)
        self._text.bind(act.setText, text)
        act.triggered.connect(partial(self._show_settings, page))
        return act

    def _view_action(self, text, shortcut, index):
        act = QAction(self)
        self._text.bind(act.setText, text)
        act.setCheckable(True)
        act.setShortcut(shortcut)
        act.triggered.connect(partial(self._show_workspace, index))
        self.view_group.addAction(act)
        return act

    def _show_workspace(self, index, *_checked):
        self.views.setCurrentIndex(index)
        self._sync_view_actions()

    def _repair_settings(self):
        """Settings > Code Check > ARXML repair: codegen output folder and XSD."""
        return self._config['repair']

    def _sync_view_actions(self):
        index = self.views.currentIndex()
        self.act_view_check.setChecked(index == CHECK_VIEW)
        self.act_view_compare.setChecked(index == COMPARE_VIEW)

    def _build_menus(self):
        """File, View, Settings and Help: every command and setting has
        one home in the menu bar. The toolbars keep only what a compare needs
        under the reviewer's hand."""
        self._add_menu('File', (self.act_open, self.act_git,
                                self._make_recent_menu(), None,
                                self.act_export, None, self.act_quit))
        self._add_menu('View', (self.act_view_check, self.act_view_compare, None,
                                *(panel.toggleViewAction() for panel in self.docks), None,
                                self.act_hide_identical, self.act_reset_layout))
        language = self._submenu('Language')
        language.addActions(self.language_group.actions())
        theme_menu = self._submenu('Theme')
        theme_menu.addActions(self.theme_group.actions())
        self._add_menu('Settings', (self.act_settings, None, self.act_settings_check,
                                    self.act_settings_compare, None,
                                    language, theme_menu))
        self._add_menu('Help', (self.act_guide, self.act_notes, None, self.act_about))
        self._sync_view_actions()
        self._sync_menu_checks()

    def _build_toolbar(self, tree_box):
        # Open, Git compare and Export live in the File menu only; the
        # one toolbar left carries the compare rules, under the Files tree
        self.compare_toolbar = QToolBar('Compare', tree_box)
        self.compare_toolbar.setMovable(False)
        self.compare_toolbar.setIconSize(QSize(20, 20))
        self.compare_toolbar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        tree_box.layout().addWidget(self.compare_toolbar)
        self.compare_toolbar.addAction(self.show_comment)
        self.compare_toolbar.addAction(self.show_unimportant)
        # one menu for the custom rules: each rule is its own category, so the
        # reviewer can fold one team's churn without touching Unimportant
        self.rules_button = QToolButton()
        self.rules_button.setPopupMode(QToolButton.InstantPopup)
        self.rules_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.rules_button.setMenu(QMenu(self.rules_button))
        self._text.bind(self.rules_button.setText, 'Custom rules')
        self._text.bind(self.rules_button.setToolTip,
                        'Mute the differences one custom rule explains, and skip them in F7/F8.')
        self._rules_action = self.compare_toolbar.addWidget(self.rules_button)
        self._rules_action.setVisible(False)
        self._source_actions = (self.act_open, self.act_git,
                                self.show_comment, self.show_unimportant)

    def _compare_toggle(self, label, glyph, checked, tooltip):
        action = QAction(icon(glyph, checked_role='chrome-checked-fg'), label, self)
        action.setCheckable(True)
        action.setChecked(checked)
        self._text.bind(action.setToolTip, tooltip)
        action.triggered.connect(self._change_compare_visibility)
        self._icon_actions.append((action, glyph, None))
        return action

    def _change_compare_visibility(self):
        self._prefs = self._prefs._replace(comment=self.show_comment.isChecked(),
                                          unimportant=self.show_unimportant.isChecked())
        self._update_compare_visibility()
        if not self._settings.save_section('display', {'comment': self._prefs.comment,
                                                       'unimportant': self._prefs.unimportant}):
            self.statusBar().showMessage(
                self._text('Settings could not be saved for the next launch.'), 5000)

    def _update_compare_visibility(self):
        self.show_comment.setChecked(self._prefs.comment)
        self.show_unimportant.setChecked(self._prefs.unimportant)
        self.diff.set_muted_categories(self._muted_categories())
        self._rebuild_rules_menu()
        self.diff.repaint_file()

    def _rebuild_rules_menu(self):
        """One checkable entry per compiled rule, in compile order: ticked =
        shown. Hidden altogether while no rule is in force."""
        menu = self.rules_button.menu()
        menu.clear()
        self._rules_action.setVisible(bool(self.user_rules))
        hunks = {t.rule: t.hunks for t in rule_tally(self._raw_results)}
        muted = set(self._prefs.muted_rules)
        for rule in self.user_rules:
            action = menu.addAction('{} ({})'.format(rule.name, hunks.get(rule.name, 0)))
            action.setCheckable(True)
            action.setChecked(rule.name not in muted)
            action.setToolTip('{}: {} \u2014 {}'.format(rule.format, ', '.join(rule.masks), rule.type))
            action.toggled.connect(partial(self._change_rule_visibility, rule.name))

    def _change_rule_visibility(self, name, shown):
        muted = set(self._prefs.muted_rules)
        muted.discard(name) if shown else muted.add(name)
        self._prefs = self._prefs._replace(muted_rules=tuple(sorted(muted)))
        self.diff.set_muted_categories(self._muted_categories())
        self.diff.repaint_file()
        if not self._settings.save_section('display', {'muted_rules': list(self._prefs.muted_rules)}):
            self.statusBar().showMessage(
                self._text('Settings could not be saved for the next launch.'), 5000)

    @staticmethod
    def _nav_button(action):
        """Small, icon-only: these sit inside the diff pane's own header, next
        to the file name, so they read as part of that row rather than as
        another toolbar competing for attention."""
        b = QToolButton()
        b.setDefaultAction(action)
        b.setToolButtonStyle(Qt.ToolButtonIconOnly)
        b.setIconSize(QSize(14, 14))
        b.setCursor(Qt.PointingHandCursor)
        b.setAutoRaise(True)  # flat until hovered -- no button chrome at rest
        return b

    def _temporary_source(self, path):
        """True for a folder under the session scratch (an unpacked ZIP or a Git
        snapshot): Auto Fix never writes into it."""
        if not path or not self._src_temp:
            return False
        try:
            return self._paths_overlap(path, self._src_temp)
        except (OSError, RuntimeError, ValueError):
            return True

    @staticmethod
    def _paths_overlap(first, second):
        a, b = Path(first).resolve(), Path(second).resolve()
        return a == b or a in b.parents or b in a.parents

    def _arxml_writing(self):
        check = getattr(self, 'code_check', None)   # asked while it is being built
        return bool(check is not None and check.writing)

    def _may_write_arxml(self):
        """Auto Fix and Undo write only while nothing else reads CURRENT."""
        check = getattr(self, 'code_check', None)
        return not (self._open_worker is not None or (self.worker and self.worker.isRunning())
                    or (check is not None and (check.is_running() or check.writing))
                    or getattr(self, '_close_pending', False))

    def _refresh_repair_buttons(self, *_args):
        check = getattr(self, 'code_check', None)
        if check is not None:
            check._refresh_fix()
            self._refresh_run_action()

    def _arxml_activity_changed(self):
        self._refresh_run_action()
        writing = self.code_check.writing
        for widget in (self.compare_page,
                       *(panel.widget() for panel in self.compare_docks)):
            widget.setEnabled(not writing)
        self._switch_workspace(self.views.currentIndex())
        if getattr(self, '_close_pending', False) and not writing:
            QTimer.singleShot(0, self.close)

    def _master_written(self, master):
        if any(self._paths_overlap(root, master) for root in (self.old, self.new) if root):
            self._raw_results = {}
            self.results = {}
            self.tree.clear()
            self.summary.set_results({})
            self.diff.clear()
            self.counts_label.clear()
            self.act_export.setEnabled(False)
            self._set_state('busy', 'STALE — run again')
            self._banner_message = 'Master changed. Rescan before reviewing or exporting.'
            self.banner.setText(self._text(self._banner_message))
            self.banner.show()

    def closeEvent(self, event):
        check = self.code_check
        running = [w for w in (self.worker, check.worker, check.fix_worker, check.write_worker)
                   if w and w.isRunning()]
        # an Auto Fix that is written stays written: closing needs no prompt.
        # Only a write the transaction could not roll back keeps the window,
        # so Undo can still restore the files.
        record = check.undo_record
        if record is not None and record.state == 'recovery_required' and not running:
            event.ignore()
            self._close_pending = False
            self.setEnabled(True)
            self._show_workspace(CHECK_VIEW)
            check.resume_recheck()   # the write's recheck waited for the close
            check._refresh_fix()
            return
        if running or self._open_worker is not None:
            # Keep source directories and QThreads alive until their reads finish.
            event.ignore()
            if not getattr(self, '_close_pending', False):
                self._close_pending = True
                self.setEnabled(False)
                for worker in running:
                    worker.finished.connect(self.close)
            return
        self.code_check.cleanup()
        if self._src_temp:
            # checkouts and unpacked zips are scratch: they live as long as the
            # session, so flipping between sources is instant, and go with it
            shutil.rmtree(self._src_temp, ignore_errors=True)
            self._src_temp = None
        self._remember_layouts()
        self._save_window_state()
        super().closeEvent(event)


    # --- opening sources: one path for the dialog, drops, Recent, Git compare and launch ---

    def _pick_sources(self):
        # never swap the sources under a running compare: its results would
        # land under the new labels, and Code Check would check another CURRENT
        if not self._may_open_source():
            return
        request = pick_open(self, self._request, self.window_state.recent)
        self._front()  # closing a native dialog can leave the window behind others
        if request is not None:
            self.open_sources(request)

    def _pick_commit(self):
        if not self._may_open_source():
            return
        current = self._request.current if self._request else None
        start = current.path if current is not None and current.kind != sources.ZIP else None
        picked = pick_commit(self, start)
        self._front()
        if picked is None:
            return
        folder = picked.folder
        current = (sources.SourceSpec(sources.GIT, folder, picked.current.sha) if picked.current
                   else sources.SourceSpec(sources.FOLDER, folder))
        self.open_sources(sources.OpenRequest(
            current, sources.SourceSpec(sources.GIT, folder, picked.baseline.sha)))

    def _run_all(self):
        """Toolbar Run: check the current source again, and compare again
        when two sources are open."""
        if not self.act_run.isEnabled():
            return
        self.code_check.run()
        if self.old and self.new and not (self.worker and self.worker.isRunning()):
            self._start_scan(compare_name=self._compare_name, check=False)

    def _refresh_run_action(self):
        act = getattr(self, 'act_run', None)
        if act is not None:
            act.setEnabled(bool(self.code_check.source_path or (self.old and self.new))
                           and not self._arxml_writing() and self._open_worker is None
                           and not self.code_check.is_running()
                           and not (self.worker and self.worker.isRunning()))

    def _front(self):
        """Bring the window back to the front and give it focus."""
        self.raise_()
        self.activateWindow()

    # --- drag & drop: drop one folder or ZIP to check it, two to compare them ---

    @staticmethod
    def _droppable(event):
        """Dropped paths that can be a compare source: a folder, or a zip."""
        return [p for p in (u.toLocalFile() for u in event.mimeData().urls())
                if p and (Path(p).is_dir() or zipsource.is_zip(p))]

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and self._droppable(event):
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls() and self._droppable(event):
            event.acceptProposedAction()

    def dropEvent(self, event):
        if not self._may_open_source():
            event.ignore()
            return
        paths = self._droppable(event)
        if not paths:
            return
        event.acceptProposedAction()
        self._front()
        specs = [self._launch_spec(path) for path in paths]
        if len(specs) == 1:
            # one folder or ZIP: check it, nothing to compare
            self.open_sources(sources.OpenRequest(specs[0]))
        else:
            # two: BASELINE, CURRENT in drop order
            self.open_sources(sources.OpenRequest(specs[1], specs[0]))

    def open_sources(self, request, *, compare_name=None):
        """Open CURRENT (and compare it with BASELINE when given). The one way a
        source enters the window. ZIP and Git sources are unpacked on a worker;
        a failure leaves the previous sources and results untouched. Returns
        False when it was refused or failed before starting."""
        if not self._may_open_source():
            return False
        specs = [request.current] + ([request.baseline] if request.baseline else [])
        if all(spec.kind == sources.FOLDER for spec in specs):
            try:
                resolved = [sources.resolve(spec, None) for spec in specs]
            except sources.SourceError as exc:
                self._open_failed(request, exc)
                return False
            self._apply_open(request, resolved, compare_name)
            return True
        if self._src_temp is None:
            self._src_temp = tempfile.mkdtemp(prefix='codegen-compare-src-')
        scratch = self._src_temp
        self._open_previous_state = self._state
        self._set_state('busy', 'Opening sources…')

        def task():
            return [sources.resolve(spec, scratch) for spec in specs]

        worker = TaskWorker(task, self)
        self._open_worker = worker
        worker.finished.connect(lambda: self._opened(request, compare_name))
        worker.start()
        self._refresh_repair_buttons()
        return True

    def _opened(self, request, compare_name):
        worker = self._open_worker
        self._open_worker = None
        worker.deleteLater()
        if getattr(self, '_close_pending', False):
            QTimer.singleShot(0, self.close)
            return
        self._refresh_repair_buttons()
        if worker.error is not None:
            self._set_state(*self._open_previous_state)
            self._open_failed(request, worker.error)
            return
        self._apply_open(request, worker.result, compare_name)

    def _open_failed(self, request, error):
        side = ''
        spec = getattr(error, 'spec', None)
        if request.baseline is not None and spec is not None:
            side = '{}: '.format(self._text('BASELINE' if spec == request.baseline else 'CURRENT'))
        reason = error.reason if isinstance(error, sources.SourceError) else str(error)
        QMessageBox.critical(self, self._text('Source could not be opened'), side + reason)

    def _source_label(self, spec, resolved, other):
        """``(label, shown, tooltip)`` for a side whose folder does not say
        what it is: a ZIP by its file name, a revision by its commit, the
        working tree when the other side is a revision of it. ``label`` is
        what the exported report says, ``shown`` what the pane shows. Plain
        folders have none."""
        if spec.kind == sources.ZIP:
            name = Path(spec.path).name
            return name, name, spec.path
        if spec.kind == sources.GIT:
            label, tip = self._git_label(resolved.commit)
            return label, label, tip
        if other is not None and other.kind == sources.GIT:
            name = Path(spec.path).name
            return ('Working tree · {}'.format(name), self._text('Working tree · {}', name),
                    self._text('Includes uncommitted changes in {}', spec.path))
        return None, None, None

    @staticmethod
    def _pinned(spec, resolved):
        """The spec with a Git revision replaced by its full commit, so Recent
        sources replay the same commit."""
        if spec.kind == sources.GIT:
            return replace(spec, rev=resolved.commit.sha)
        return spec

    def _apply_open(self, request, resolved, compare_name):
        """On the GUI thread: the sources are folders now. Reset what the
        previous sources left, then take the new ones."""
        current = resolved[0]
        baseline = resolved[1] if request.baseline is not None else None
        self._request = request
        self.old = str(baseline.root) if baseline else None
        # one CURRENT is only checked: the Compare view has nothing to compare
        self.new = str(current.root) if baseline else None
        self._compare_name = None
        self._raw_results = {}
        self.results = {}
        self.tree.clear()
        self.summary.set_results({})
        self.diff.clear()
        self.counts_label.clear()
        self.act_export.setEnabled(False)
        # a "rescan" banner belongs to the comparison that is gone
        self._clear_banner()
        self._set_state('idle', 'Ready')
        base_spec = request.baseline
        self._old_label, old_shown, old_tip = (self._source_label(base_spec, baseline, request.current)
                                               if baseline else (None, None, None))
        self._new_label, new_shown, new_tip = self._source_label(request.current, current, base_spec)
        self.diff.set_old_label(old_shown, old_tip)
        self.diff.set_new_label(new_shown, new_tip)
        spec = request.current
        self._current_display = (None if spec.kind == sources.FOLDER else
                                 spec.path if spec.kind == sources.ZIP else
                                 '{} @ {} ({})'.format(Path(spec.path).as_posix(), spec.rev,
                                                       current.commit.sha[:12]))
        self._show_workspace(CHECK_VIEW)
        pinned = replace(request, current=self._pinned(request.current, current),
                         baseline=(self._pinned(request.baseline, baseline) if baseline else None))
        try:
            remembered = self._remember_source(request_to_entry(pinned))
        except ValueError:
            remembered = True   # a pair no Recent entry can describe: nothing to remember
        if not remembered:
            self.statusBar().showMessage(self._text('Recent sources could not be saved.'), 5000)
        if baseline:
            self._start_scan(compare_name=compare_name or Path(spec.path).name or spec.path)
        else:
            self.diff.show_drop_hint()
            self.code_check.set_source(str(current.root), display=self._current_display)
        self._update_title()

    @staticmethod
    def _git_label(commit):
        tags = ', '.join(ref_label(ref) for ref in commit.refs if ref.startswith('refs/tags/'))
        label = '{}  ·  {}'.format(commit.short, commit.subject)
        if tags:
            label = '{}  [{}]'.format(label, tags)
        return label, '\n'.join((commit.sha, commit.subject, commit.when, commit.author, tags)).rstrip()

    # --- scan lifecycle ---

    # Switching a category off keeps its lines as context with a gutter marker.
    # The minimap and F7/F8 skip its hunks. The tree still shows the raw verdict.

    def _muted_categories(self):
        """The hunk categories the reviewer has switched off (see
        ``view_model.hunk_category``): played down in the panes, never
        re-judged. Unimportant covers the built-in noise only; each custom rule
        is its own ``rule:<name>``."""
        muted = []
        if not self._prefs.comment:
            muted.append('comment')
        if not self._prefs.unimportant:
            muted.append('minor')
        muted.extend('rule:' + name for name in self._prefs.muted_rules)
        return tuple(muted)

    def _start_scan(self, *, compare_name=None, check=True):
        if not (self.old and self.new) or self._arxml_writing() or self._open_worker:
            return
        if check:
            # Code Check runs on CURRENT beside every compare
            self.code_check.set_source(self.new, display=self._current_display)
        if self.worker and self.worker.isRunning():
            return
        self._clear_banner()
        self.tree.clear()
        self.summary.set_results({})
        self.diff.clear()
        self._raw_results = {}
        self.results = {}
        self.act_export.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)  # busy/indeterminate until first tick
        # the folder NAME, not the two absolute paths: a title bar is not wide
        # enough for a pair of them, and both roots are already named over the
        # diff panes -- with the full path in their tooltip
        self._compare_name = compare_name or Path(self.new).name or str(self.new)
        self._update_title()
        self.counts_label.setText('')
        self._set_state('busy', 'Scanning…')
        # the scan itself is rule-free; the rules are applied to its results,
        # so flipping a category never costs a second walk of the disk
        self.worker = ScanWorker(self.old, self.new, self.exclude, self.include,
                                 self.user_rules)
        self._set_pool_message(None)
        self.worker.progressed.connect(self._on_progress)
        self.worker.pooled.connect(self._on_pooled)
        self.worker.done.connect(self._on_done)
        self.worker.failed.connect(self._on_fail)
        self.worker.finished.connect(self._refresh_repair_buttons)
        self.worker.start()
        self._refresh_repair_buttons()

    def _may_open_source(self):
        # a running Code Check is not a reason: set_source queues the new source behind it
        return not (self._open_worker is not None or self._arxml_writing()
                    or (self.worker is not None and self.worker.isRunning()))

    def _open_recent(self, entry):
        self.open_sources(entry_to_request(entry))

    def _on_progress(self, done, total, rel):
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        # update the state chip itself, not showMessage, so the dot stays lit
        self._set_state('busy', Message('Scanning {}/{}: {}', done, total, rel))

    def _on_pooled(self, outcome):
        self._set_pool_message(Message(
            'Worker processes failed ({}); {} pair(s) compared in one process',
            outcome.failure, outcome.redone) if outcome.failure else None)

    def _set_pool_message(self, message):
        self._pool_message = message
        text = self._text(message) if message else ''
        self.pool_label.setText(text)
        self.pool_label.setToolTip(text)
        self.pool_label.setVisible(bool(message))

    def _on_done(self, results):
        self._raw_results = results
        self._autoselect = True  # consumed by _apply_rules, below
        # the rollup reports the scan itself, never the folded view: a hidden
        # category must not make the model look untouched
        self.summary.set_results(results)
        self._rebuild_rules_menu()
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.progress.setVisible(False)
        self.act_export.setEnabled(bool(results) and not self._arxml_writing())
        if not results:
            self._set_state('idle', 'No files to compare')
            return
        errs = sorted(rel for rel, r in results.items() if r['status'] == 'error')
        if errs:
            shown = ', '.join(errs[:20]) + (' …' if len(errs) > 20 else '')
            self._banner_message = Message(
                '⚠ COMPARE INCOMPLETE — {} path(s) NOT compared (treat as potentially changed): {}',
                len(errs), shown)
            self.banner.setText(self._text(self._banner_message))
            self.banner.setVisible(True)
        self._apply_rules()

    def _apply_rules(self):
        """Re-paint the scanned tree under the current category toggles. Pure
        bookkeeping on results already in memory -- no second walk of the disk,
        so a toggle is instant and the folders are read exactly once.

        The results retain the raw scan's verdicts."""
        if not self._raw_results:
            return
        keep = self._selected_rel()
        self.results = dict(self._raw_results)
        self.diff.set_muted_categories(self._muted_categories())
        self._refresh_tree()
        self._reselect(keep)  # keep the reviewer on the file they were reading
        if self._autoselect:
            self._autoselect = False
            self._select_first_change()
        counts = summarize(self.results)
        self._update_counts(counts)
        # a compare with an uncompared path is NOT a clean result: the chip
        # says so in red, matching the banner, so the state is never green when
        # something could be hiding a change
        if counts['error']:
            self._set_state('error', Message('Compare incomplete — {} not compared', counts['error']))
        else:
            self._set_state('ready', 'Ready')

    def _update_counts(self, counts=None):
        if not self.results:
            return
        counts = summarize(self.results) if counts is None else counts
        parts = []
        for key in ('real-change', 'comment-only', 'ignorable-only', 'added',
                    'deleted', 'identical', 'error'):
            label = VERDICT_TEXT[key].report
            if key == 'error' and counts[key] != 1:
                label += 's'
            parts.append('{} {}'.format(counts[key], self._text(label)))
        notes = sum(len(r.get('rule_skips', ())) for r in self.results.values())
        if notes:
            parts.append(self._text('{} custom rule note(s)', notes))
        self.counts_label.setText(' · '.join(parts))

    def _on_fail(self, msg):
        self.progress.setVisible(False)
        self.counts_label.setText('')
        self._banner_message = Message(
            '‼ SCAN FAILED — no results (treat everything as potentially changed): {}', msg)
        self.banner.setText(self._text(self._banner_message))
        self.banner.setVisible(True)
        self._set_state('error', 'Scan failed')

    # --- report export ---

    def _export_report(self):
        """Write the same self-contained HTML report the CLI produces.

        Built from the RAW scan, never from the folded view: the report is the
        record of what the compare found, so a category the reviewer collapsed
        on screen (say Comment) must still be in the file, with its real
        verdict. Otherwise an exported report could show a file as Identical
        when it was not -- the silent miss this tool exists to prevent. The
        report's own badges still let the reader hide categories while looking
        at it.
        """
        if self._arxml_writing() or not self._raw_results:
            return
        report_dir = Path(self._request.current.path).parent
        default = str(report_dir / default_report_name(self.arxml_only))
        out, _sel = QFileDialog.getSaveFileName(
            self, self._text('Export HTML report'), default, self._text('HTML report (*.html)'))
        self._front()
        if not out:
            return
        try:
            report_theme = self._config['report']['theme']
            # built from the raw scan, with both palettes so the reader can
            # still switch; the same writer as the CLI
            problems = write_report(
                self._raw_results, self.old, self.new, out,
                arxml_only=self.arxml_only,
                theme_name=report_theme, old_label=self._old_label,
                new_label=self._new_label,
                max_diff_lines=self._config['report']['max_diff_lines'])
            if problems:
                QMessageBox.warning(self, self._text('Report incomplete'), '\n'.join(problems))
                return
        except Exception as e:
            QMessageBox.critical(self, self._text('Export failed'),
                                 '{}: {}'.format(type(e).__name__, e))
            return
        # transient, with a timeout, so the state chip returns after it clears
        self.statusBar().showMessage(self._text('Report written (full scan): {}', out), 8000)
        if QMessageBox.question(
                self, self._text('Report exported'),
                self._text('Written to:\n{}\n\nIt contains the full compare, including any category hidden here.\n\nOpen it now?', out)
                ) == QMessageBox.Yes:
            webbrowser.open(Path(out).resolve().as_uri())
        self._front()

    # --- tree fill + selection ---

    def _refresh_tree(self):
        """Rebuild the tree from results under the current filter. Cheap
        enough to run on every keystroke; selection is not preserved."""
        self.tree.clear()
        query = parse_query(self.filter_edit.text(), allowed_keys=TREE_KEYS)
        counts = None
        if self.results:
            # a word (excluded or not) and `model:` both see the model name
            models = file_models(self.results) if not query.empty else None
            nodes = filter_nodes(build_nodes(self.results), query,
                                 hide_identical=self._prefs.hide_identical, models=models)
            self._fill_tree(nodes)
            if not query.empty or self._prefs.hide_identical:
                counts = (len(self._tree_rels()), len(self.results))
        self._filter_state = (tuple(query.problems), counts)
        self._update_filter_labels()

    def _update_filter_labels(self):
        """The skipped-token line and the "N of M files" count under the
        Files filter, in the current language."""
        problems, counts = self._filter_state
        show_problems(self.filter_problems, self._text, problems)
        self.filter_count.setText(self._text('{} of {} files', *counts) if counts else '')
        self.filter_count.setVisible(counts is not None)

    def _refresh_tree_keep_selection(self):
        """Rebuild the tree and put the reviewer back on the file they were
        reading. Toggling a display filter is not a reason to lose the diff on
        screen -- unless that very file is what the filter just hid."""
        keep = self._selected_rel()
        at = self.diff.reading_position()
        self._refresh_tree()
        self._reselect(keep)
        self.diff.restore_reading_position(at)

    def _fill_tree(self, nodes):
        def add(parent, node, prefix):
            marker, _label, _role = STATUS[node.status]
            label = self._text('{} (moved)', _label) if node.move else _label
            item = QTreeWidgetItem(['{}  {}'.format(marker, node.name), label])
            brush = QBrush(QColor(status_color(node.status)))
            item.setForeground(0, brush)
            item.setForeground(1, brush)
            tip = move_tooltip(node)
            item.setData(0, STATUS_ROLE, node.status)
            if tip:
                # the path it came from does not fit the column, and a file
                # that moved is exactly the row somebody wants the detail on
                item.setToolTip(0, self._text(tip))
                item.setToolTip(1, self._text(tip))
            rel = node.rel or (prefix + node.name)
            item.setData(0, PATH_ROLE, rel)  # folders included: the menu opens those too
            if not node.is_dir:
                item.setData(0, REL_ROLE, node.rel)
            for ch in node.children:
                add(item, ch, rel + '/')
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            if node.is_dir:
                item.setExpanded(True)

        for n in nodes:
            add(None, n, '')

    def _tree_menu(self, pos):
        menu = self._context_menu(self.tree.itemAt(pos))
        if menu is not None:
            menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _context_menu(self, item):
        """The right-click menu for one tree row, or None when the row has
        nothing to offer. Built apart from showing it so the menu can be
        rendered and looked at without a blocking exec()."""
        if item is None or not (self.old and self.new):
            return None
        rel = item.data(0, PATH_ROLE)
        if not rel:
            return None
        is_file = item.data(0, REL_ROLE) is not None
        # NEW is the folder being reviewed, so it is the only side worth an
        # entry -- except for a deleted path, which exists nowhere else but
        # OLD. Offering both sides everywhere was two clicks' worth of choice
        # for a question that has one answer.
        target = Path(self.new) / rel
        if not target.exists():
            target = Path(self.old) / rel
        menu = QMenu(self)
        menu.setToolTipsVisible(True)  # the tooltip carries the full path
        act = menu.addAction(self._text(_SHOW_FILE if is_file else 'Open folder'))
        exists = target.exists()
        act.setEnabled(exists)
        act.setToolTip(str(target) if exists else
                       self._text('{}\n\nNot on either side any more.', target))
        act.triggered.connect(
            lambda _checked=False, p=target, s=is_file:
            _open_in_file_manager(p, select=s))
        menu.addSeparator()
        # the FULL path of the same target the entry above opens: a relative
        # path is not something you can paste into a shell, an explorer bar or
        # a ticket, which is what a copied path is for
        full = str(target)
        copy = menu.addAction(self._text('Copy full path'))
        copy.setToolTip(full)
        copy.triggered.connect(lambda: QApplication.clipboard().setText(full))
        return menu

    def _selected_rel(self):
        items = self.tree.selectedItems()
        return items[0].data(0, REL_ROLE) if items else None

    # --- walking the files, not just the changes inside one ---
    #
    # verdicts a review pass has to look at: everything that is not noise. A
    # finished scan opens on the first of these, and F7/F8 step between them
    # once the current file runs out of changes.
    #
    # comment-only / ignorable-only are noise verdicts, but they are walkable
    # while one of their categories is shown, so a reviewer can step through
    # everything. _is_nav drops a file again once every category in it is
    # muted: those rows are off the minimap, so there is nothing in such a
    # file for F7/F8 to stop on, and stepping into it would dead-end.
    _NAV_STATUS = ('error', 'real-change', 'added', 'deleted',
                   'comment-only', 'ignorable-only')

    def _tree_rels(self):
        """Every file row, in the order the tree shows it.

        Read from the TREE and not from the results dict on purpose: rows the
        path filter or `Hide identical` took off screen must not be what F8
        jumps to, and the tree is the only thing that knows what is visible.
        """
        out = []

        def walk(item):
            rel = item.data(0, REL_ROLE)
            if rel is not None:
                out.append(rel)
            for i in range(item.childCount()):
                walk(item.child(i))

        for i in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(i))
        return out

    def _is_nav(self, rel):
        r = self.results.get(rel)
        if not r:
            return False
        # a file whose every category is muted has no stops left in it
        return r['status'] in self._NAV_STATUS and has_visible_change(
            r, self._muted_categories())

    def _select_first_change(self):
        """Open the first file a reviewer would have to read. Called once per
        scan: landing on an empty pane next to a tree full of results makes the
        reviewer's first act a hunt for where the changes are, which the tool
        already knows."""
        rel = next((r for r in self._tree_rels() if self._is_nav(r)), None)
        if rel:
            self._reselect(rel)

    def _step_file(self, delta, to_last=False):
        """Move to the next (delta +1) or previous (-1) file with something to
        review, wrapping round the whole compare. `to_last` parks on that
        file's LAST change, so stepping backwards continues where the eye is."""
        order = self._tree_rels()
        nav = [r for r in order if self._is_nav(r)]
        if not nav:
            return
        cur = self._selected_rel()
        nxt = None
        if cur in order:
            i = order.index(cur)
            after = order[i + 1:] if delta > 0 else list(reversed(order[:i]))
            nxt = next((r for r in after if self._is_nav(r)), None)
        wrapped = nxt is None
        if wrapped:
            nxt = nav[0] if delta > 0 else nav[-1]
        self._reselect(nxt)  # loads the file and parks on its first change
        if to_last:
            self.diff.last_change()
        self.statusBar().showMessage(
            self._text('Wrapped to {}', nxt) if wrapped else nxt, 4000)

    def _next_change(self):
        """F8: the next change in this file, or the first change of the next
        file with any. One key walks the whole compare instead of dead-ending
        at the bottom of whichever file happens to be open."""
        if not self.diff.next_change():
            self._step_file(1)

    def _prev_change(self):
        if not self.diff.prev_change():
            self._step_file(-1, to_last=True)

    def _jump_to_name(self, rel, key):
        """Open `rel` from the quick-changes panel, on the hunk about `key`.

        Selecting the tree item loads the file, which parks on its first
        change; the second step moves to the object the clicked row is
        actually about. A row whose name is not in a changed line (a fold is
        hiding it, or the name only occurs in context) leaves the pane on that
        first change rather than scrolling somewhere unrelated.
        """
        self._reselect(rel)
        if key:
            self.diff.goto_name(key)

    def _reselect(self, rel):
        """Re-open the file that was showing before a rescan."""
        if not rel:
            return
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, REL_ROLE) == rel:
                self.tree.setCurrentItem(item)
                return
            stack.extend(item.child(i) for i in range(item.childCount()))

    def _on_select(self):
        rel = self._selected_rel()
        if rel and rel in self.results:
            self.diff.show_file(rel, self.results[rel], self.old, self.new)


# chrome styling. Deliberately narrow: the diff editors, the minimap and the
# per-file tree colours are painted in code, and a stylesheet rule on their
# items would override those verdict colours. Colours are named as theme roles
# and filled in by apply_theme, so there is one QSS for both schemes.
_QSS = """
QTabBar#workspaceModes::tab {{ padding:9px 19px; font-size:13px;
                             font-weight:600; color:{fg-dim}; background:{chrome-bg}; }}
QTabBar#workspaceModes::tab:selected {{ color:{accent-2}; background:{chrome-hover};
                                      border-bottom:3px solid {accent-2}; }}
QToolBar#viewBar {{ padding:0 6px; spacing:4px; }}
QToolBar::separator {{ width:1px; background:{border}; margin:7px 5px; }}
QLabel#welcomeTitle {{ font-size:20px; font-weight:600; color:{fg-strong}; }}
QLabel#resultSource, QLabel#fixStatus {{ color:{fg-dim}; }}
QLabel#resultsNotice {{ background:{code-bg}; color:{fg-dim}; border:1px solid {border};
                         padding:12px; border-radius:5px; }}
QLabel#selectedProblem {{ background:{chrome-hover}; color:{fg-strong};
                          border-left:3px solid {accent-2}; padding:7px 9px; }}
QToolButton#startReview {{ padding:8px 26px; font-weight:600; border-radius:5px;
                          border:2px solid transparent; background:{primary}; color:white; }}
QToolButton#startReview:hover {{ background:{primary-hover}; }}
QToolButton#startReview:focus {{ border-color:{fg-strong}; }}
QPushButton, QDialog QToolButton#recentSource, QComboBox {{
    background:{code-bg}; color:{fg}; border:1px solid {border};
    padding:5px 10px; border-radius:4px; }}
QDialog QToolButton#recentSource {{ padding-right:17px; }}
QPushButton:hover, QComboBox:hover, QDialog QToolButton#recentSource:hover {{
    background:{chrome-hover}; border-color:{accent-2}; }}
QPushButton:pressed {{ background:{chrome-pressed}; }}
QPushButton:focus, QComboBox:focus, QTreeWidget:focus {{ border:1px solid {accent-2}; }}
QPushButton#primary:enabled {{ background:{primary}; color:white; border-color:{primary}; }}
QPushButton#primary:hover {{ background:{primary-hover}; }}
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled {{
    background:{chrome-disabled-bg}; color:{chrome-disabled-fg}; border-color:{border}; }}
QComboBox {{ padding-right:22px; }}
QGroupBox {{ border:1px solid {border}; border-radius:5px; margin-top:10px; padding-top:8px; }}
QGroupBox::title {{ subcontrol-origin:margin; left:8px; padding:0 4px; color:{fg-strong}; }}
QTabWidget::pane {{ border:1px solid {border}; }}
QTabWidget QTabBar::tab {{ padding:6px 12px; color:{fg-dim}; border-bottom:2px solid transparent; }}
QTabWidget QTabBar::tab:selected {{ color:{accent-2}; border-color:{accent-2}; background:{chrome-hover}; }}
QLabel#filterProblems {{ color:{state-error}; }}
QLabel#filterCount {{ color:{fg-muted}; }}
QDockWidget {{ color:{header-fg}; font-size:12px; font-weight:600; }}
QDockWidget::title {{ background:{chrome-bar-bg}; padding:5px 8px; text-align:left;
                     border-top:1px solid {border}; }}
QMainWindow::separator {{ background:{border}; width:3px; height:3px; }}
QMenuBar {{ background:{chrome-bg}; color:{fg}; border-bottom:1px solid {border};
           padding:2px 4px; }}
QMenuBar::item {{ background:transparent; padding:4px 10px; border-radius:4px; }}
QMenuBar::item:selected {{ background:{chrome-hover}; color:{fg-strong}; }}
QMenuBar::item:pressed {{ background:{chrome-pressed}; }}
QMenu {{ background:{panel-3}; color:{fg}; border:1px solid {border}; padding:4px; }}
QMenu::item {{ padding:5px 28px 5px 26px; border-radius:4px; }}
QMenu::item:selected {{ background:{chrome-hover}; color:{fg-strong}; }}
QMenu::item:disabled {{ color:{fg-dim}; }}
QMenu::separator {{ height:1px; background:{border}; margin:4px 8px; }}
QToolBar {{ background:{chrome-bg}; border:0; border-bottom:1px solid {border};
                padding:4px 12px 4px 6px; spacing:2px; }}
/* a tool button that carries a menu: without room the arrow is clipped
   against the window edge */
QToolBar QToolButton::menu-indicator {{ subcontrol-position: right center;
                subcontrol-origin: padding; right:-2px; }}
QToolBar QToolButton {{ padding:5px 10px; border-radius:6px; color:{icon-tint}; }}
QToolBar QToolButton:hover {{ background:{chrome-hover}; }}
QToolBar QToolButton:pressed {{ background:{chrome-pressed}; }}
QToolBar QToolButton:checked {{ background:{chrome-checked-bg};
                color:{chrome-checked-fg}; }}
QToolBar QToolButton:checked:hover {{ background:{chrome-checked-hover}; }}
QToolBar QToolButton:disabled {{ color:{chrome-disabled-fg}; }}
QTreeWidget {{ border:1px solid {border}; border-radius:6px; }}
QTreeWidget::item {{ padding:3px 0; }}
QTreeWidget::item:selected {{ background:{tree-selected}; }}
QHeaderView::section {{ background:{header-bg}; color:{header-fg}; border:0; font-weight:600;
                       border-right:1px solid {border}; padding:4px 6px; }}
QLineEdit {{ background:{code-bg}; border:1px solid {border}; border-radius:6px;
            padding:5px 8px; }}
QLineEdit:focus {{ border:1px solid {accent-2}; }}
QSplitter::handle {{ background:{border}; }}
QSplitter::handle:horizontal {{ width:3px; }}
QSplitter::handle:vertical {{ height:3px; }}
QStatusBar {{ background:{chrome-bg}; color:{status-fg}; border-top:1px solid {border}; }}
QProgressBar {{ background:{code-bg}; border:1px solid {border}; border-radius:6px;
               text-align:center; color:{fg}; }}
QProgressBar::chunk {{ background:{progress-chunk}; border-radius:5px; }}
QCheckBox {{ spacing:6px; }}
/* find strip: a band of its own between the header and the code, so it reads
   as a tool over the diff rather than as part of the file being read */
QWidget#findbar {{ background:{chrome-bar-bg}; border-top:1px solid {border};
                  border-bottom:1px solid {border}; }}
QWidget#findbar QToolButton {{ color:{st-ign}; padding:2px 6px; border-radius:4px; }}
QWidget#findbar QToolButton:hover {{ background:{chrome-hover}; color:{fg-strong}; }}
/* thin, rounded, arrow-less scrollbars -- the chunky Fusion default reads as a
   second UI panel beside the code; this one recedes until hovered */
QScrollBar:vertical {{ background:transparent; width:12px; margin:0; }}
QScrollBar:horizontal {{ background:transparent; height:12px; margin:0; }}
QScrollBar::handle:vertical {{ background:{scroll-thumb}; min-height:32px;
            border-radius:5px; margin:2px; }}
QScrollBar::handle:horizontal {{ background:{scroll-thumb}; min-width:32px;
            border-radius:5px; margin:2px; }}
QScrollBar::handle:hover {{ background:{scroll-thumb-hover}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width:0; height:0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background:transparent; }}
QAbstractScrollArea::corner {{ background:transparent; }}
"""


# Desktop chrome only. Diff syntax and the exported report use theme.py.
_CHROME = {
    'light': {
        'bg': '#f5f7fb', 'fg': '#26334a', 'fg-dim': '#506079', 'fg-muted': '#52627b',
        'chrome-bg': '#ffffff', 'chrome-bar-bg': '#e9eef6', 'chrome-hover': '#e9edff',
        'chrome-pressed': '#dce2fc', 'border': '#cbd4e2', 'header-bg': '#edf1f8',
        'header-fg': '#394761', 'accent-2': '#404fb5', 'icon-tint': '#32405b',
        'tree-selected': '#dfe6ff', 'chrome-disabled-bg': '#eef1f6',
        'chrome-disabled-fg': '#79859a', 'chrome-checked-bg': '#4656bc',
        'chrome-checked-hover': '#3545a6', 'primary': '#4656bc', 'primary-hover': '#3545a6',
    },
    'dark': {
        'bg': '#1b1e25', 'fg': '#e1e6f1', 'fg-dim': '#b2bed1', 'fg-muted': '#acb7cb',
        'chrome-bg': '#232732', 'chrome-bar-bg': '#292f3b', 'chrome-hover': '#333c58',
        'chrome-pressed': '#414c6b', 'border': '#414b5c', 'header-bg': '#2b3140',
        'header-fg': '#d3dcee', 'accent-2': '#afbcff', 'icon-tint': '#dce3f4',
        'tree-selected': '#39466f', 'chrome-disabled-bg': '#282e39',
        'chrome-disabled-fg': '#8993a5', 'primary': '#5062cc', 'primary-hover': '#4255bb',
    },
}


def apply_theme(app):
    """Palette and stylesheet for the whole application, in the current theme.

    Fusion in both directions: the native Windows style ignores most of a
    palette, so a light run under it would come out as a half-themed window
    rather than a light one.
    """
    if app.property('codegenTheme') == theme.current():
        return
    if app.style().objectName().lower() != 'fusion':
        app.setStyle('Fusion')
    p = QPalette()
    colors = {**theme.palette(), **_CHROME[theme.current()]}
    bg, base, text = (QColor(colors['bg']), QColor(colors['code-bg']), QColor(colors['fg']))
    p.setColor(QPalette.Window, bg)
    p.setColor(QPalette.Base, base)
    p.setColor(QPalette.AlternateBase, bg)
    p.setColor(QPalette.Text, text)
    p.setColor(QPalette.WindowText, text)
    p.setColor(QPalette.Button, base)
    p.setColor(QPalette.ButtonText, text)
    p.setColor(QPalette.ToolTipBase, base)
    p.setColor(QPalette.ToolTipText, text)
    p.setColor(QPalette.Highlight, QColor(colors['tree-selected']))
    p.setColor(QPalette.HighlightedText, QColor(theme.c('fg-strong')))
    # the filter boxes' placeholders: Fusion fades them so far they
    # are barely legible, so set an explicit, readable grey
    p.setColor(QPalette.PlaceholderText, QColor(colors['fg-muted']))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        p.setColor(QPalette.Disabled, role, QColor(colors['chrome-disabled-fg']))
    app.setPalette(p)
    app.setStyleSheet(_QSS.format(**colors))
    app.setProperty('codegenTheme', theme.current())


def _taskbar_identity():
    """Windows groups taskbar buttons by AppUserModelID; without our own the
    frozen exe inherits the host python's and shows its icon instead."""
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            'LongVoThien.CodeGenInspector')
    except Exception:
        pass  # not Windows, or the call is unavailable: cosmetic either way


def run_viewer(old=None, new=None, exclude=None, arxml_only=None,
               theme_name=None, project_rules=None, *, rules_warnings=(),
               app_config=None):
    app = QApplication.instance()
    owns = app is None
    if owns:
        _taskbar_identity()
        app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    win = MainWindow(old, new, exclude, arxml_only, theme_name, project_rules,
                     rules_warnings=rules_warnings, app_config=app_config)
    app.setWindowIcon(app_icon())
    win.show()
    return app.exec() if owns else 0


if __name__ == '__main__':
    sys.exit(run_viewer())
