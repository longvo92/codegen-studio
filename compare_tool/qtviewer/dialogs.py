"""Offline help dialogs for the user guide, release notes and About.

The guide comes from resources/help/user_guide*.md and the release notes from
the packaged CHANGELOG.md; both ship with the app and open offline.
GitHub links open in the external browser only when selected.
"""

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QTextBrowser,
                               QVBoxLayout)

from .. import APP_NAME, __version__, theme
from ..resources import doc_text, guide_text
from .icons import app_icon, logo_pixmap
from .i18n import Texts

ABOUT_HTML = """
<p style="font-size:13px;"><b>{app_name} {version}</b></p>
<p>Compare generated code, check AUTOSAR consistency, and patch ARXML.</p>
<p>Author: <b>Long Vo Thien</b> &middot; MIT License<br>
Built with Python and PySide6</p>
<p><a style="color:{link};"
href="https://github.com/longvo92/codegen-compare-tool">github.com/longvo92/codegen-compare-tool</a></p>
"""

ABOUT_HTML_VI = """
<p style="font-size:13px;"><b>{app_name} {version}</b></p>
<p>So sánh generated code và kiểm tra tính nhất quán giữa AUTOSAR RTE và ARXML.</p>
<p>Tác giả: <b>Long Vo Thien</b> &middot; MIT License<br>
Phát triển bằng Python và PySide6</p>
<p><a style="color:{link};"
href="https://github.com/longvo92/codegen-compare-tool">github.com/longvo92/codegen-compare-tool</a></p>
"""

_NO_NOTES = ('The release notes (CHANGELOG.md) are not shipped with this '
             'install.\n\nSee the releases page:\n'
             'https://github.com/longvo92/codegen-compare-tool/releases')

_NO_GUIDE = ('The user guide is not shipped with this install.\n\n'
             'Read it on GitHub:\n'
             'https://github.com/longvo92/codegen-compare-tool/blob/main/resources/help/user_guide.md')

_RELEASE_HEADING = re.compile(r'## \[\d+\.\d+\.\d+\][ \t]+[-—][ \t]+\d{4}-\d{2}-\d{2}[ \t]*')


def published_release_notes(changelog):
    sections = re.split(r'(?m)(?=^## )', changelog)
    return '\n\n'.join(section.strip() for section in sections
                       if _RELEASE_HEADING.fullmatch(section.split('\n', 1)[0]))


class _TextDialog(QDialog):
    """Read-only scrollable text page with a Close button."""

    def __init__(self, parent, title, text, markdown=True, size=(760, 620)):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowIcon(app_icon())
        self.resize(*size)
        view = QTextBrowser()
        view.setOpenExternalLinks(True)
        # setMarkdown lands in Qt 5.14; fall back to the raw text rather than
        # failing to open the dialog at all
        if markdown and hasattr(view, 'setMarkdown'):
            view.setMarkdown(text)
        else:
            view.setPlainText(text)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText(_texts(parent)('Close'))
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        lay = QVBoxLayout(self)
        lay.addWidget(view, 1)
        lay.addWidget(buttons)


def _texts(parent):
    return getattr(parent, '_text', None) or Texts()


def show_user_guide(parent):
    tr = _texts(parent)
    title = tr('User guide') + ' — ' + APP_NAME
    try:
        text = guide_text(tr.language)
    except (OSError, UnicodeError) as e:
        text = tr('Could not read {}\n\n{}: {}', 'user_guide.md', type(e).__name__, e)
        _TextDialog(parent, title, text, markdown=False).exec()
        return
    if text is None:
        _TextDialog(parent, title, tr(_NO_GUIDE), markdown=False).exec()
        return
    _TextDialog(parent, title, text).exec()


def show_release_notes(parent):
    tr = _texts(parent)
    title = tr('Release notes') + ' — ' + APP_NAME
    try:
        text = doc_text('CHANGELOG.md')
    except (OSError, UnicodeError) as e:
        text = tr('Could not read {}\n\n{}: {}', 'CHANGELOG.md', type(e).__name__, e)
        _TextDialog(parent, title, text, markdown=False).exec()
        return
    if text is None:
        _TextDialog(parent, title, tr(_NO_NOTES), markdown=False).exec()
        return
    _TextDialog(parent, title, published_release_notes(text) or tr('No release notes available.')).exec()


def show_about(parent):
    tr = _texts(parent)
    dlg = QDialog(parent)
    dlg.setWindowTitle(tr('About {}', APP_NAME))
    dlg.setWindowIcon(app_icon())
    lay = QVBoxLayout(dlg)
    lay.setSpacing(12)
    pm = logo_pixmap(300)
    if pm is not None:
        logo = QLabel()
        logo.setPixmap(pm)
        logo.setAlignment(Qt.AlignCenter)
        lay.addWidget(logo)
    # the one <a> in here needs an explicit colour (QLabel rich text does not
    # inherit the app palette for links), so it takes the theme's accent rather
    # than a hex literal -- hard-coded, the dark theme's blue stayed on the
    # light page, which is the whole failure mode rule 3 exists to stop
    about = ABOUT_HTML_VI if tr.language == 'vi' else ABOUT_HTML
    body = QLabel(about.format(app_name=APP_NAME, version=__version__,
                                    link=theme.c('accent-2')))
    body.setWordWrap(True)
    body.setTextFormat(Qt.RichText)
    body.setOpenExternalLinks(True)
    lay.addWidget(body, 1)
    buttons = QDialogButtonBox(QDialogButtonBox.Close)
    buttons.button(QDialogButtonBox.Close).setText(tr('Close'))
    buttons.rejected.connect(dlg.reject)
    buttons.accepted.connect(dlg.accept)
    lay.addWidget(buttons)
    dlg.resize(460, 460)
    dlg.exec()
