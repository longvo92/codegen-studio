"""Offline help dialogs for the user guide, release notes and About.

The guide is embedded; release notes come from the packaged CHANGELOG.md.
GitHub links open in the external browser only when selected.
"""

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QTextBrowser,
                               QVBoxLayout)

from .. import APP_NAME, __version__, theme
from ..resources import doc_text
from .icons import app_icon, logo_pixmap
from .i18n import Texts

GUIDE = """
# User guide

## Compare

Compare a BASELINE with CURRENT and review their differences.

1. Choose **File → Open folders…** (**Ctrl+O**). Set BASELINE and CURRENT to
   folders or ZIPs and select **Compare**. You can also drop both sources
   onto Compare, BASELINE first. **File → Recent sources** opens a recent
   pair or Git comparison again.
2. In **Git compare…**, choose a folder and inspect the graph from HEAD.
   Ctrl-click two commits, then right-click and choose **Compare selected**.
   The older commit is BASELINE. Use **Swap baseline/current** to reverse the
   direction, or right-click one commit to **Compare with working tree**.
3. Select a file to read its differences. Use **F7** / **F8** for the previous
   or next change across files, and **Ctrl+F** to search the open file.
4. Filter files by path or choose **View → Hide identical**.
   Toggle off **Comment** or **Unimportant** below the folder tree to mute
   those differences and skip them with F7/F8.
   Select a **Quick changes** entry to jump to an AUTOSAR or A2L change.
5. Choose **Export report…** (**Ctrl+E**) to save the full offline HTML report.

The **Settings** menu switches language and theme directly and opens the
Settings dialog, which imports/exports YAML config. Import edits a draft; Save
applies it and remembers it for the next launch. **View** switches between
Code Check (**Ctrl+1**), the default view, and Compare (**Ctrl+2**). **Help**
holds this guide, the release notes and About.

**Modified**, **Added** and **Deleted** need review. **Comment** and
**Unimportant** contain only comments or generator noise. **Not compared**
means the file could not be compared. Regeneration advisories (related
artifacts worth checking) appear in the HTML report and the terminal output.

## Code Check

Check one CURRENT snapshot against its AUTOSAR declarations, without a baseline.

1. Choose **File → Open folder…** (**Ctrl+Shift+O**) or **Open ZIP…**, or drop
   one folder or ZIP onto the window: Code Check runs at once. Opening two
   folders (**Open folders…**, or dropping two) or a **Git compare…** checks
   CURRENT and compares too; the findings come first.
2. In **Settings → Code Check policy…**, edit policy patterns, rule severities,
   function mappings and scoped exceptions, or import a policy file. Under
   **Scope**, enter excluded file globs (one per line) and an ignored-port
   regex. Saving reruns the check.
3. Each row shows the result, its type (codegen error or rule violation), the
   problem and `file:line`; a check mark means Auto Fix fixes it. Hover a row
   for the reason, select it to see the code in **Source**. IGNORED, EXCEPTION
   and SKIPPED rows are hidden until **Show ignored**. **Run** (**F5**) checks
   again.

| Result | Meaning |
|---|---|
| PASS | No FAIL finding; ignored items, exceptions and skipped rules are listed, not a separate result |
| NOT CHECKED | Coverage was skipped and no RTE calls were checked |
| FAIL | At least one FAIL finding: a **codegen error** (C and ARXML disagree; Auto Fix or regenerate) or a **rule violation** (your policy; fix the model or the policy) |
| INCOMPLETE | Missing input, a scan error or UNCHECKED rows; the summary tooltip shows coverage |

The checker covers generated `.c` Sender/Receiver RTE calls against ARXML,
configured NVM/DEM interface packages, and forbidden function calls. Set package
paths, forbidden names/globs and each rule's severity in the policy config.
**IGNORED** lists coverage limits and regex matches. **SKIPPED** lists findings
from rules set to `skip`. **EXCEPTION** lists matched scoped exceptions and their
justifications. Compare and Code Check keep separate inputs and results when you switch views.
Every panel can be closed, moved or shown from **View** in either view; **View →
Reset layout** restores the current view's panels.

## Auto Fix

**Auto Fix (N)** above the findings fixes every codegen error at once by adding
the declarations the generated ARXML has (its Model version must match the
code), then runs Code Check again. It is all or nothing: if one codegen error
cannot be fixed, nothing is written and the button's tooltip and the line next
to it say why. Rule violations stay as they are. A ZIP or Git revision is
never changed. **Undo** reverts the last Auto Fix of this session. Set the
codegen folder and an optional AUTOSAR XSD in **Settings → Code Check → ARXML repair**.

## CLI

For CLI commands, options and configuration examples, see the
[GitHub user guide](https://github.com/longvo92/codegen-compare-tool/blob/main/docs/usage.md#command-line).
"""

ABOUT_HTML = """
<p style="font-size:13px;"><b>{app_name} {version}</b></p>
<p>Compare generated code, check AUTOSAR consistency, and patch ARXML.</p>
<p>Author: <b>Long Vo Thien</b> &middot; MIT License<br>
Built with Python and PySide6</p>
<p><a style="color:{link};"
href="https://github.com/longvo92/codegen-compare-tool">github.com/longvo92/codegen-compare-tool</a></p>
"""

GUIDE_VI = """
# Hướng dẫn sử dụng

## So sánh

Đối chiếu BASELINE với CURRENT và review các khác biệt.

1. Chọn **File → Mở thư mục…** (**Ctrl+O**). Chọn thư mục hoặc file ZIP
   cho BASELINE và CURRENT rồi bấm **So sánh**. Bạn cũng có thể kéo thả
   cả hai nguồn vào view **So sánh**, BASELINE trước. **File → Nguồn gần đây**
   mở lại một cặp nguồn hoặc phép so sánh Git gần đây.
2. Trong **So sánh với Git…**, chọn thư mục và xem graph từ HEAD. Giữ Ctrl
   để chọn hai commit, bấm chuột phải rồi chọn **So sánh các commit đã chọn**.
   Commit cũ hơn là BASELINE. Dùng **Đổi chỗ BASELINE và CURRENT** để đảo chiều,
   hoặc bấm chuột phải vào một commit để **So sánh với working tree**.
3. Chọn file để xem Diff. Dùng **F7** / **F8** để đến thay đổi trước hoặc
   tiếp theo giữa các file. Dùng **Ctrl+F** để tìm trong file đang mở.
4. Lọc theo đường dẫn hoặc chọn **Xem → Ẩn file Identical**.
   Tắt **Comment** hoặc **Unimportant** dưới cây thư mục để làm mờ
   và bỏ qua các khác biệt đó khi dùng F7/F8.
   Chọn một mục trong **Thay đổi chính** để đến thay đổi AUTOSAR hoặc A2L.
5. Chọn **Xuất report…** (**Ctrl+E**) để lưu HTML report đầy đủ, đọc offline.

Menu **Cài đặt** đổi ngôn ngữ và theme trực tiếp, và mở hộp thoại Cài đặt để
nhập/xuất config YAML. Bấm **Lưu** để áp dụng ngay và ghi nhớ cho lần mở sau.
**Xem** chuyển giữa Code Check (**Ctrl+1**), view mặc định, và So sánh (**Ctrl+2**).
**Trợ giúp** chứa hướng dẫn này, ghi chú phát hành và Giới thiệu.

**Modified**, **Added** và **Deleted** cần review. **Comment** và
**Unimportant** chỉ chứa thay đổi comment hoặc generator noise.
**NOT compared** nghĩa là file chưa so sánh được. Regeneration advisories (các
artifact liên quan nên kiểm tra) nằm trong HTML report và output terminal.

## Code Check

Đối chiếu một bản CURRENT với khai báo AUTOSAR tương ứng.

1. Chọn **File → Mở thư mục…** (**Ctrl+Shift+O**) hoặc **Mở ZIP…**, hoặc thả một
   thư mục hay ZIP vào cửa sổ: Code Check chạy ngay. Mở hai thư mục
   (**Mở các thư mục…**, hoặc thả hai thư mục) hay **So sánh với Git…** sẽ kiểm tra
   CURRENT và so sánh luôn; danh sách finding hiện trước.
2. Trong **Cài đặt → Policy Code Check…**, chỉnh các mẫu, rule, ánh xạ hàm và ngoại lệ,
   hoặc nhập file policy. Trong **Phạm vi**, nhập glob loại trừ (mỗi dòng một mẫu)
   và regex bỏ qua Port. Bấm **Lưu** sẽ chạy lại check.
3. Mỗi dòng có kết quả, loại (lỗi codegen hoặc vi phạm rule), lỗi và `file:line`;
   dấu tích nghĩa là Auto Fix sửa được. Rê chuột lên dòng để xem lý do, chọn dòng
   để xem code trong **Source**. Các dòng IGNORED, EXCEPTION và SKIPPED bị ẩn cho
   tới khi bật **Hiện mục bỏ qua**. **Chạy** (**F5**) kiểm tra lại.

| Kết quả | Ý nghĩa |
|---|---|
| PASS | Không có finding FAIL; mục ignored, exception và rule bị skip được liệt kê, không thành kết quả riêng |
| NOT CHECKED | Có phần bị bỏ qua và chưa kiểm tra RTE call nào |
| FAIL | Có ít nhất một finding FAIL: **lỗi codegen** (C và ARXML không khớp; Auto Fix hoặc gen lại code) hoặc **vi phạm rule** (policy của bạn; sửa model hoặc policy) |
| INCOMPLETE | Thiếu input, có lỗi quét hoặc dòng UNCHECKED; tooltip của dòng tóm tắt ghi coverage |

Code Check đối chiếu RTE call Sender/Receiver trong file `.c` được sinh với
ARXML, kiểm tra Interface Package NVM/DEM đã cấu hình và lời gọi hàm bị cấm.
Khai báo đường dẫn Package, tên/glob bị cấm và severity của từng rule trong
policy config. **IGNORED** liệt kê giới hạn coverage và mục khớp regex.
**SKIPPED** liệt kê finding của rule đặt thành `skip`. **EXCEPTION** liệt kê
exception theo phạm vi cùng lý do áp dụng. Hai view giữ riêng input và kết quả.
Mỗi panel có thể đóng, di chuyển hoặc bật lại từ **Xem** ở cả hai view; **Xem →
Khôi phục bố cục** đưa panel của view hiện tại về mặc định.

## Auto Fix

**Auto Fix (N)** phía trên danh sách finding sửa một lần toàn bộ lỗi codegen bằng
cách bổ sung các khai báo có trong ARXML đã generate (Model version phải khớp với
code), rồi tự chạy lại Code Check. Auto Fix là all-or-nothing: chỉ cần một lỗi
codegen không sửa được thì không ghi gì, tooltip của nút và dòng bên cạnh nút
nói rõ lý do. Vi phạm rule giữ nguyên. ZIP hoặc Git revision không bao giờ bị
sửa. **Hoàn tác** khôi phục lần Auto Fix gần nhất trong phiên. Đặt thư mục codegen
và XSD AUTOSAR tùy chọn trong **Cài đặt → Code Check → Sửa ARXML**.

## CLI

Xem lệnh, tùy chọn và ví dụ cấu hình trong
[hướng dẫn trên GitHub](https://github.com/longvo92/codegen-compare-tool/blob/main/docs/vi/usage.md).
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
    guide = GUIDE_VI if tr.language == 'vi' else GUIDE
    _TextDialog(parent, tr('User guide') + ' — ' + APP_NAME, guide).exec()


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
