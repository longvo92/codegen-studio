"""Structured editor for the custom noise rules, grouped by file format.

The Compare tab of Settings embeds :class:`FileFormatsEditor`. A *file format*
names file masks (``*.c;*.h``) and holds ordered rules; a rule is one of three
types (see :mod:`compare_tool.userrules`). The editor keeps the formats as
:class:`~compare_tool.userrules.FileFormat` values and redraws its tree from
them after every edit, so what is shown is always what Save writes. Rules a
launch brought in with ``--rules`` are listed read-only under their own
heading and are never part of what the editor returns.
"""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPlainTextEdit, QPushButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from .. import userrules
from ..userrules import FileFormat, RuleSpec

# (rule type, label shown in the type list); the labels double as vi keys
TYPE_LABELS = (('replace', 'Ignore text matching'),
               ('line', 'Ignore lines matching'),
               ('block', 'Ignore block between markers'))
_ROLE = Qt.UserRole


def split_masks(text):
    """``['*.c', '*.h']`` from ``'*.c; *.h'`` (separators ``;`` and ``,``)."""
    return [part.strip() for part in text.replace(',', ';').split(';') if part.strip()]


class FileFormatDialog(QDialog):
    """Name and masks of one file format. ``check(name, masks)`` raises
    ``ValueError`` for a combination the whole list cannot take."""

    def __init__(self, tr, name='', masks=(), check=None, parent=None):
        super().__init__(parent)
        self._check = check
        self.setWindowTitle(tr('File format'))
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(name)
        self.masks = QLineEdit(';'.join(masks))
        self.masks.setPlaceholderText('*.c;*.h')
        for title, field in (('Name', self.name), ('Masks', self.masks)):
            label = QLabel(tr(title))
            label.setBuddy(field)
            field.setAccessibleName(label.text())
            form.addRow(label, field)
        layout.addLayout(form)
        layout.addWidget(QLabel(tr('Masks match file names, separated by ";" (for example *.c;*.h).')))
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName('formatError')
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def value(self):
        return self.name.text().strip(), split_masks(self.masks.text())

    def accept(self):
        name, masks = self.value()
        try:
            if self._check is not None:
                self._check(name, masks)
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        super().accept()


class RuleDialog(QDialog):
    """One rule: name, type, its fields and a Test against sample text."""

    def __init__(self, tr, spec=None, masks=('*',), check=None, parent=None):
        super().__init__(parent)
        self._tr = tr
        self._check = check
        self._masks = tuple(masks)
        self._enabled = True if spec is None else spec.enabled
        spec = spec or RuleSpec('', 'replace', True, '', '', '', '')
        self.setWindowTitle(tr('Custom rule'))
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(spec.name)
        self.type = QComboBox()
        for key, label in TYPE_LABELS:
            self.type.addItem(tr(label), key)
        self.type.setCurrentIndex(self.type.findData(spec.type))
        self.pattern = QLineEdit(spec.pattern)
        self.replacement = QLineEdit(spec.replacement)
        self.start = QLineEdit(spec.start)
        self.end = QLineEdit(spec.end)
        self._rows = {}
        for key, title, field in (('name', 'Name', self.name), ('type', 'Type', self.type),
                                  ('pattern', 'Pattern', self.pattern),
                                  ('replacement', 'Replace with', self.replacement),
                                  ('start', 'Start marker', self.start),
                                  ('end', 'End marker', self.end)):
            label = QLabel(tr(title))
            label.setBuddy(field)
            field.setAccessibleName(label.text())
            form.addRow(label, field)
            self._rows[key] = (label, field)
        layout.addLayout(form)
        self.type.currentIndexChanged.connect(self._sync_fields)
        self._sync_fields()

        test = QGroupBox(tr('Test'))
        test_layout = QVBoxLayout(test)
        self.sample = QPlainTextEdit()
        self.sample.setPlaceholderText(tr('Sample text'))
        self.sample.setMaximumHeight(110)
        test_layout.addWidget(self.sample)
        row = QHBoxLayout()
        self.test_button = QPushButton(tr('Test'))
        self.test_button.clicked.connect(self.run_test)
        row.addWidget(self.test_button)
        self.test_result = QLabel()
        self.test_result.setWordWrap(True)
        self.test_result.setObjectName('ruleTestResult')
        row.addWidget(self.test_result, 1)
        test_layout.addLayout(row)
        layout.addWidget(test)

        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName('ruleError')
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _sync_fields(self):
        kind = self.type.currentData()
        shown = {'name': True, 'type': True, 'pattern': kind != 'block',
                 'replacement': kind == 'replace', 'start': kind == 'block',
                 'end': kind == 'block'}
        for key, (label, field) in self._rows.items():
            label.setVisible(shown[key])
            field.setVisible(shown[key])

    def spec(self):
        """The rule as typed, or ``ValueError`` saying what is wrong."""
        kind = self.type.currentData()
        item = {'name': self.name.text().strip(), 'type': kind, 'enabled': self._enabled}
        if kind == 'block':
            item.update(start=self.start.text(), end=self.end.text())
        else:
            item['pattern'] = self.pattern.text()
            if kind == 'replace':
                item['replacement'] = self.replacement.text()
        return userrules.rule_spec(item)

    def run_test(self):
        """Show which sample lines the rule would ignore, or why it would not
        be applied. The per-file guards that need the real file (how comments
        and strings are read) are not part of the test."""
        tr = self._tr
        try:
            outcome = userrules.preview(self.spec(), self.sample.toPlainText(), self._masks)
        except ValueError as exc:
            self.test_result.setText(str(exc))
            return
        if outcome['reason']:
            self.test_result.setText(tr('Not applied: {}', outcome['reason']))
        elif outcome['lines']:
            self.test_result.setText(tr('{} line(s) ignored: {}', len(outcome['lines']),
                                   ', '.join(str(n) for n in outcome['lines'])))
        else:
            self.test_result.setText(tr('No line matches.'))

    def accept(self):
        try:
            spec = self.spec()
            if self._check is not None:
                self._check(spec)
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        super().accept()


def _rule_summary(rule, tr):
    labels = dict(TYPE_LABELS)
    if rule.type == 'block':
        detail = '{} … {}'.format(rule.start, rule.end)
    elif rule.type == 'replace' and rule.replacement:
        detail = '{} → {}'.format(rule.pattern, rule.replacement)
    else:
        detail = rule.pattern
    return '{}: {}'.format(tr(labels[rule.type]), detail)


class FileFormatsEditor(QWidget):
    """Edit ``compare.file_formats``; show the project layer read-only."""

    def __init__(self, tr, project_layer=None, parent=None):
        super().__init__(parent)
        self._tr = tr
        self._project = project_layer
        self._formats: list[FileFormat] = []
        self._building = False
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr('Custom rules')))
        self.tree = QTreeWidget()
        self.tree.setObjectName('fileFormats')
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels([tr('File format / rule'), tr('Masks / details')])
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setRootIsDecorated(True)
        self.tree.setMinimumHeight(180)
        self.tree.setColumnWidth(0, 240)
        self.tree.itemChanged.connect(self._toggled)
        self.tree.itemSelectionChanged.connect(self._sync_buttons)
        self.tree.itemDoubleClicked.connect(lambda *_: self.edit_selected())
        layout.addWidget(self.tree, 1)

        row = QHBoxLayout()
        self.buttons = {}
        for key, label, handler in (
                ('add_format', 'Add format…', self.add_format_dialog),
                ('add_rule', 'Add rule…', self.add_rule_dialog),
                ('edit', 'Edit…', self.edit_selected),
                ('delete', 'Delete', self.delete_selected),
                ('up', 'Move up', lambda: self.move_selected(-1)),
                ('down', 'Move down', lambda: self.move_selected(1))):
            button = QPushButton(tr(label))
            button.clicked.connect(lambda _checked=False, handler=handler: handler())
            row.addWidget(button)
            self.buttons[key] = button
        layout.addLayout(row)
        row = QHBoxLayout()
        self.import_button = QPushButton(tr('Import Rules…'))
        self.import_button.clicked.connect(self.import_dialog)
        self.export_button = QPushButton(tr('Export Rules…'))
        self.export_button.clicked.connect(self.export_dialog)
        row.addWidget(self.import_button)
        row.addWidget(self.export_button)
        row.addStretch(1)
        layout.addLayout(row)
        self._redraw()

    # --- model ---

    def set_formats(self, items):
        """Show these ``file_formats`` items (the settings layer)."""
        self._formats = list(userrules.validate_formats(items))
        self._redraw()

    def formats(self):
        """The edited ``file_formats`` list, ready for the settings."""
        return userrules.formats_as_items(self._formats)

    def _validated(self, formats):
        userrules.validate_formats(userrules.formats_as_items(formats))
        return formats

    def _selection(self):
        """``(format index, rule index or None)`` of the selected settings
        row, or None (nothing, or a read-only project row)."""
        items = self.tree.selectedItems()
        if not items:
            return None
        return items[0].data(0, _ROLE)

    # --- drawing ---

    def _redraw(self, select=None):
        self._building = True
        try:
            self.tree.clear()
            selected = None
            for fi, fmt in enumerate(self._formats):
                top = self._format_item(fmt, (fi, None))
                self.tree.addTopLevelItem(top)
                if select == (fi, None):
                    selected = top
                for ri, rule in enumerate(fmt.rules):
                    child = self._rule_item(rule, (fi, ri))
                    top.addChild(child)
                    if select == (fi, ri):
                        selected = child
                top.setExpanded(True)
            self._project_rows()
            if selected is not None:
                self.tree.setCurrentItem(selected)
        finally:
            self._building = False
        self._sync_buttons()

    def _format_item(self, fmt, where, editable=True):
        item = QTreeWidgetItem([fmt.name, '; '.join(fmt.masks)])
        item.setData(0, _ROLE, where)
        if editable:
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked if fmt.enabled else Qt.Unchecked)
        return item

    def _rule_item(self, rule, where, editable=True):
        item = QTreeWidgetItem([rule.name, _rule_summary(rule, self._tr)])
        item.setData(0, _ROLE, where)
        if editable:
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked if rule.enabled else Qt.Unchecked)
        return item

    def _project_rows(self):
        if self._project is None or not self._project.formats:
            return
        head = QTreeWidgetItem([self._tr('Project rules file'), str(self._project.label)])
        head.setFlags(Qt.NoItemFlags)   # read-only and greyed
        self.tree.addTopLevelItem(head)
        for fmt in self._project.formats:
            top = self._format_item(fmt, None, editable=False)
            top.setFlags(Qt.NoItemFlags)
            head.addChild(top)
            for rule in fmt.rules:
                child = self._rule_item(rule, None, editable=False)
                child.setFlags(Qt.NoItemFlags)
                top.addChild(child)
            top.setExpanded(True)
        head.setExpanded(True)

    def _sync_buttons(self):
        where = self._selection()
        has = where is not None
        self.buttons['add_rule'].setEnabled(has)
        self.buttons['edit'].setEnabled(has)
        self.buttons['delete'].setEnabled(has)
        count = len(self._formats) if not has or where[1] is None else len(self._formats[where[0]].rules)
        index = 0 if not has else (where[0] if where[1] is None else where[1])
        self.buttons['up'].setEnabled(has and index > 0)
        self.buttons['down'].setEnabled(has and index < count - 1)

    def _toggled(self, item, column):
        where = item.data(0, _ROLE)
        if self._building or column != 0 or where is None:
            return
        on = item.checkState(0) == Qt.Checked
        fi, ri = where
        fmt = self._formats[fi]
        if ri is None:
            self._formats[fi] = fmt._replace(enabled=on)
        else:
            rules = list(fmt.rules)
            rules[ri] = rules[ri]._replace(enabled=on)
            self._formats[fi] = fmt._replace(rules=tuple(rules))

    # --- editing (the dialogs call these; tests may call them directly) ---

    def add_format(self, name, masks):
        """Append an empty format. ``ValueError`` when the list cannot take it."""
        candidate = self._formats + [FileFormat(name, tuple(masks), True, ())]
        self._formats = list(self._validated(candidate))
        self._redraw((len(self._formats) - 1, None))

    def add_rule(self, fi, spec):
        fmt = self._formats[fi]
        candidate = list(self._formats)
        candidate[fi] = fmt._replace(rules=fmt.rules + (spec,))
        self._formats = list(self._validated(candidate))
        self._redraw((fi, len(fmt.rules)))

    def update_format(self, fi, name, masks):
        candidate = list(self._formats)
        candidate[fi] = candidate[fi]._replace(name=name, masks=tuple(masks))
        self._formats = list(self._validated(candidate))
        self._redraw((fi, None))

    def update_rule(self, fi, ri, spec):
        candidate = list(self._formats)
        rules = list(candidate[fi].rules)
        rules[ri] = spec
        candidate[fi] = candidate[fi]._replace(rules=tuple(rules))
        self._formats = list(self._validated(candidate))
        self._redraw((fi, ri))

    def _check_format(self, fi, name, masks):
        """Would the list still be valid with this name and masks? (``fi``
        None: a new format.)"""
        if fi is None:
            self._validated(self._formats + [FileFormat(name, tuple(masks), True, ())])
        else:
            candidate = list(self._formats)
            candidate[fi] = candidate[fi]._replace(name=name, masks=tuple(masks))
            self._validated(candidate)

    def _check_rule(self, fi, ri, spec):
        candidate = list(self._formats)
        rules = list(candidate[fi].rules)
        if ri is None:
            rules.append(spec)
        else:
            rules[ri] = spec
        candidate[fi] = candidate[fi]._replace(rules=tuple(rules))
        self._validated(candidate)

    def add_format_dialog(self):
        dialog = FileFormatDialog(self._tr, check=lambda n, m: self._check_format(None, n, m),
                                  parent=self)
        if dialog.exec() == QDialog.Accepted:
            self.add_format(*dialog.value())

    def add_rule_dialog(self):
        where = self._selection()
        if where is None:
            return
        fi = where[0]
        dialog = RuleDialog(self._tr, masks=self._formats[fi].masks,
                            check=lambda spec: self._check_rule(fi, None, spec), parent=self)
        if dialog.exec() == QDialog.Accepted:
            self.add_rule(fi, dialog.spec())

    def edit_selected(self):
        where = self._selection()
        if where is None:
            return
        fi, ri = where
        fmt = self._formats[fi]
        if ri is None:
            dialog = FileFormatDialog(self._tr, fmt.name, fmt.masks,
                                      check=lambda n, m: self._check_format(fi, n, m), parent=self)
            if dialog.exec() == QDialog.Accepted:
                self.update_format(fi, *dialog.value())
        else:
            dialog = RuleDialog(self._tr, fmt.rules[ri], fmt.masks,
                                check=lambda spec: self._check_rule(fi, ri, spec), parent=self)
            if dialog.exec() == QDialog.Accepted:
                self.update_rule(fi, ri, dialog.spec())

    def delete_selected(self):
        where = self._selection()
        if where is None:
            return
        fi, ri = where
        if ri is None:
            del self._formats[fi]
            self._redraw()
        else:
            fmt = self._formats[fi]
            self._formats[fi] = fmt._replace(rules=fmt.rules[:ri] + fmt.rules[ri + 1:])
            self._redraw((fi, None))

    def move_selected(self, delta):
        where = self._selection()
        if where is None:
            return
        fi, ri = where
        if ri is None:
            target = fi + delta
            if 0 <= target < len(self._formats):
                self._formats[fi], self._formats[target] = self._formats[target], self._formats[fi]
                self._redraw((target, None))
            return
        fmt = self._formats[fi]
        target = ri + delta
        if 0 <= target < len(fmt.rules):
            rules = list(fmt.rules)
            rules[ri], rules[target] = rules[target], rules[ri]
            self._formats[fi] = fmt._replace(rules=tuple(rules))
            self._redraw((fi, target))

    # --- import / export ---

    def import_path(self, path):
        """Append the formats of a rules file (legacy or version 2). Nothing is
        imported when any of it is invalid or clashes with a name already here;
        a format name already used gets a numeric suffix."""
        formats, _warnings = userrules.parse_document(userrules.read_document(path), True, str(path))
        taken = {fmt.name for fmt in self._formats}
        added = []
        for fmt in formats:
            name, n = fmt.name, 1
            while name in taken:
                n += 1
                name = '{} ({})'.format(fmt.name, n)
            taken.add(name)
            added.append(fmt._replace(name=name))
        self._formats = list(self._validated(self._formats + added))
        self._redraw()

    def export_path(self, path):
        """Write the settings formats as a version 2 rules file."""
        text = json.dumps(userrules.to_document(self._formats), indent=2, ensure_ascii=False)
        Path(path).write_text(text + '\n', encoding='utf-8')

    def import_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, self._tr('Import Rules…'), '', 'JSON (*.json)')
        if path:
            try:
                self.import_path(path)
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, self._tr('Settings'), str(exc))

    def export_dialog(self):
        path, _ = QFileDialog.getSaveFileName(self, self._tr('Export Rules…'), 'rules.json', 'JSON (*.json)')
        if path:
            try:
                self.export_path(path)
            except (OSError, UnicodeError) as exc:
                QMessageBox.warning(self, self._tr('Settings'), str(exc))
