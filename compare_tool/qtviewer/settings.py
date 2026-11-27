"""Preferences for the viewer, and the single dialog that edits them."""

import json
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QMessageBox, QPlainTextEdit, QLineEdit, QPushButton,
                               QTabWidget, QVBoxLayout, QWidget)

from .. import theme
from .. import config as app_config
from ..consistency import load_checker_config
from ..userrules import read_items
from .icons import app_icon
from .policy_editor import PolicyEditor


class Preferences(NamedTuple):
    language: str = 'en'
    theme: str = theme.LIGHT
    comment: bool = True
    unimportant: bool = True
    hide_identical: bool = False

    @classmethod
    def from_config(cls, config):
        """The viewer choices a settings dictionary holds."""
        display = config['display']
        return cls(config['appearance']['language'], config['appearance']['theme'],
                   display['comment'], display['unimportant'], display['hide_identical'])


class SettingsDialog(QDialog):
    PAGES = ('general', 'code_check', 'compare')

    def __init__(self, parent, config, texts):
        """``config`` is a draft: the settings in use, with the display and
        appearance choices the window currently shows. Sections the dialog has
        no field for (report options, ``compare.arxml_only``...) are carried
        through Save and Export unchanged."""
        super().__init__(parent)
        self._text = tr = texts
        self._replaced_config = False
        self._import_dir = ''
        self.setObjectName('viewerSettings')
        self.setWindowTitle(tr('Settings'))
        self.setWindowIcon(app_icon())
        layout = QVBoxLayout(self)

        self._config = deepcopy(config)
        prefs = Preferences.from_config(self._config)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        general = QWidget()
        general_layout = QVBoxLayout(general)
        self.tabs.addTab(general, tr('General'))
        appearance = QGroupBox(tr('Appearance'))
        form = QFormLayout(appearance)
        self.language = QComboBox()
        self.language.addItem('English', 'en')
        self.language.addItem('Tiếng Việt', 'vi')
        self.language.setCurrentIndex(self.language.findData(prefs.language))
        self.theme = QComboBox()
        self.theme.addItem(tr('Light'), theme.LIGHT)
        self.theme.addItem(tr('Dark'), theme.DARK)
        self.theme.setCurrentIndex(self.theme.findData(prefs.theme))
        for key, combo in (('Language', self.language), ('Theme', self.theme)):
            label = QLabel(tr(key))
            label.setBuddy(combo)
            combo.setAccessibleName(label.text())
            form.addRow(label, combo)
        general_layout.addWidget(appearance)
        general_layout.addStretch(1)  # keep the few General fields at the top

        code_tab = QWidget()
        code_layout = QVBoxLayout(code_tab)
        # what Code Check reads: excluded files and ignored ports (YAML
        # code_check.exclude / ignore_regex); changing them reruns the check
        self.check_scope = QGroupBox(tr('Scope'))
        scope_form = QFormLayout(self.check_scope)
        self.check_exclude = QPlainTextEdit('\n'.join(self._config['code_check']['exclude']))
        self.check_exclude.setPlaceholderText(tr('Excluded globs, one per line'))
        self.check_exclude.setMaximumHeight(72)
        self.check_ignore = QLineEdit(self._config['code_check']['ignore_regex'])
        self.check_ignore.setPlaceholderText(tr('Ignored-port regex'))
        self.check_ignore.setClearButtonEnabled(True)
        for title, field in (('Exclude', self.check_exclude), ('Ignore ports', self.check_ignore)):
            label = QLabel(tr(title))
            label.setBuddy(field)
            scope_form.addRow(label, field)
        code_layout.addWidget(self.check_scope)
        # where Auto Fix finds the generated ARXML, and the XSD it writes
        # against; a section of its own, so changing it never stales a check
        self.repair = QGroupBox(tr('ARXML repair'))
        repair_form = QFormLayout(self.repair)
        self.codegen_root = QLineEdit(self._config['repair']['codegen_root'])
        self.codegen_root.setPlaceholderText(tr('Empty: search around CURRENT'))
        self.codegen_root.setClearButtonEnabled(True)
        self.repair_xsd = QLineEdit(self._config['repair']['xsd'])
        self.repair_xsd.setPlaceholderText(tr('Optional AUTOSAR_00047.xsd'))
        self.repair_xsd.setClearButtonEnabled(True)
        for title, field, picker in (('Codegen output folder', self.codegen_root, self._pick_codegen),
                                     ('AUTOSAR XSD', self.repair_xsd, self._pick_xsd)):
            row = QHBoxLayout()
            row.addWidget(field, 1)
            button = QPushButton(tr('Browse…'))
            button.clicked.connect(picker)
            row.addWidget(button)
            label = QLabel(tr(title))
            label.setBuddy(field)
            repair_form.addRow(label, row)
        code_layout.addWidget(self.repair)
        policy_row = QHBoxLayout()
        policy_row.addWidget(QLabel(tr('Code Check policy')), 1)
        self.import_policy = QPushButton(tr('Import policy file…'))
        self.import_policy.clicked.connect(self._pick_policy)
        policy_row.addWidget(self.import_policy)
        code_layout.addLayout(policy_row)
        self.policy_editor = PolicyEditor(tr)
        self.policy_editor.set_policy(self._config['code_check']['policy'])
        code_layout.addWidget(self.policy_editor)
        self.tabs.addTab(code_tab, tr('Code Check'))

        compare_tab = QWidget()
        compare_layout = QVBoxLayout(compare_tab)
        self.compare_exclude = QPlainTextEdit('\n'.join(self._config['compare']['exclude']))
        self.compare_exclude.setPlaceholderText(tr('Excluded globs, one per line'))
        compare_layout.addWidget(QLabel(tr('Compare exclusions')))
        compare_layout.addWidget(self.compare_exclude)
        self.rules = QPlainTextEdit(json.dumps(self._config['compare']['custom_rules'], indent=2))
        compare_layout.addWidget(QLabel(tr('Custom noise rules (JSON)')))
        import_rules = QPushButton(tr('Import Rules…'))
        import_rules.clicked.connect(self._import_rules)
        compare_layout.addWidget(import_rules)
        compare_layout.addWidget(self.rules)
        self.tabs.addTab(compare_tab, tr('Compare'))

        actions = QHBoxLayout()
        for label, handler in (('Import Config…', self._import_config),
                               ('Export Config…', self._export_config),
                               ('Restore Defaults', self._restore_defaults)):
            button = QPushButton(tr(label))
            button.clicked.connect(handler)
            actions.addWidget(button)
        layout.addLayout(actions)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Save).setText(tr('Save'))
        self.buttons.button(QDialogButtonBox.Cancel).setText(tr('Cancel'))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def show_page(self, page):
        """Open on one page: 'general', 'code_check' or 'compare'."""
        self.tabs.setCurrentIndex(self.PAGES.index(page))

    def preferences(self):
        display = self._config['display']
        return Preferences(self.language.currentData(), self.theme.currentData(),
                           display['comment'], display['unimportant'],
                           display['hide_identical'])

    def _pick_codegen(self):
        path = QFileDialog.getExistingDirectory(self, self._text('Codegen output folder'),
                                                self.codegen_root.text().strip())
        if path:
            self.codegen_root.setText(path)

    def _pick_xsd(self):
        path, _ = QFileDialog.getOpenFileName(self, self._text('AUTOSAR XSD'),
                                              self.repair_xsd.text().strip(), 'XSD (*.xsd)')
        if path:
            self.repair_xsd.setText(path)

    def _pick_policy(self):
        tr = self._text
        path, _ = QFileDialog.getOpenFileName(
            self, tr('Code Check policy'), self._import_dir,
            tr('Policy files (*.yaml *.yml *.json);;All files (*)'))
        if path:
            try:
                loaded = load_checker_config(path)
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, tr('Code Check policy'), str(exc))
                return
            self._import_dir = str(Path(path).parent)
            self.policy_editor.set_policy(loaded)

    def config(self):
        value = deepcopy(self._config)
        value['appearance'].update(language=self.language.currentData(), theme=self.theme.currentData())
        value['compare'].update(exclude=[x.strip() for x in self.compare_exclude.toPlainText().splitlines() if x.strip()],
                                custom_rules=json.loads(self.rules.toPlainText()))
        value['code_check']['policy'] = self.policy_editor.policy()
        value['code_check'].update(
            exclude=[x.strip() for x in self.check_exclude.toPlainText().splitlines() if x.strip()],
            ignore_regex=self.check_ignore.text().strip())
        value['repair'].update(codegen_root=self.codegen_root.text().strip(),
                               xsd=self.repair_xsd.text().strip())
        return app_config.validate(value)

    def _load_fields(self, value):
        self._config = value
        self.language.setCurrentIndex(self.language.findData(value['appearance']['language']))
        self.theme.setCurrentIndex(self.theme.findData(value['appearance']['theme']))
        self.compare_exclude.setPlainText('\n'.join(value['compare']['exclude']))
        self.rules.setPlainText(json.dumps(value['compare']['custom_rules'], indent=2))
        self.policy_editor.set_policy(value['code_check']['policy'])
        self.check_exclude.setPlainText('\n'.join(value['code_check']['exclude']))
        self.check_ignore.setText(value['code_check']['ignore_regex'])
        self.codegen_root.setText(value['repair']['codegen_root'])
        self.repair_xsd.setText(value['repair']['xsd'])

    def _import_config(self):
        path, _ = QFileDialog.getOpenFileName(self, self._text('Import Config…'), '', 'YAML (*.yaml *.yml)')
        if path:
            try:
                self._load_fields(app_config.load(path))
                self._replaced_config = True
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, self._text('Settings'), str(exc))

    def _export_config(self):
        path, _ = QFileDialog.getSaveFileName(self, self._text('Export Config…'), '', 'YAML (*.yaml *.yml)')
        if path:
            try:
                store = getattr(self.parent(), '_settings', None)
                if (store is not None and store.recovering
                        and Path(path).resolve() == store.path.resolve()):
                    raise ValueError(self._text(app_config.RECOVERY_REQUIRED))
                app_config.save(path, self.config())
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, self._text('Settings'), str(exc))

    def _restore_defaults(self):
        self._load_fields(app_config.defaults())
        self._replaced_config = True

    def _import_rules(self):
        path, _ = QFileDialog.getOpenFileName(self, self._text('Import Rules…'), '', 'JSON (*.json)')
        if path:
            try:
                rules = read_items(path)
                candidate = app_config.defaults()
                candidate['compare']['custom_rules'] = rules
                app_config.validate(candidate)
                self.rules.setPlainText(json.dumps(rules, indent=2, ensure_ascii=False))
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, self._text('Settings'), str(exc))
