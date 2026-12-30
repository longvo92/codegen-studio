# Hướng dẫn sử dụng

CodeGen Studio mở ở **Code Check**: mở một thư mục hoặc ZIP code AUTOSAR đã generate, công cụ liệt kê mọi
chỗ code C và ARXML không khớp. **Auto Fix** sửa các khai báo ARXML còn thiếu. **So sánh** cho thấy
điều gì đã đổi giữa hai lần generate. Chuyển view ở thanh dưới menu, bằng **Xem** hoặc **Ctrl+1**
(Code Check) và **Ctrl+2** (So sánh).

## Bắt đầu nhanh

1. **File → Mở…** (**Ctrl+O**), nhập hoặc duyệt tới CURRENT (thư mục hoặc ZIP) rồi bấm **Kiểm tra**,
   hoặc thả thư mục/ZIP vào cửa sổ. Code Check chạy ngay.
2. Đọc danh sách finding. Chọn một dòng để xem code trong **Source**; rê chuột lên dòng để xem lý do.
3. Nếu **Auto Fix (N)** bật, bấm để sửa toàn bộ lỗi codegen trong một bước.
4. Để so sánh hai lần generate, điền **So sánh với** trong cùng hộp thoại. **Xuất report…** (**Ctrl+E**) lưu HTML report đọc offline; ô lọc của
   report còn có **Search in changed lines** để tìm trong các dòng thay đổi.

## Code Check

Code Check kiểm tra một bản CURRENT, không cần BASELINE. Mở hai thư mục hoặc So sánh với Git cũng kiểm
tra CURRENT và hiện finding trước. **Chạy** (**F5**) kiểm tra lại.

Chọn một finding để đọc đầy đủ nội dung **Lỗi** dưới bảng và xem **Vị trí** trong **Source**.

| Loại | Ý nghĩa | Cần làm |
|---|---|---|
| Lỗi codegen | C và ARXML không khớp | Chạy **Auto Fix**, hoặc sửa ARXML / generate lại code |
| Vi phạm rule | Code vi phạm policy của bạn | Sửa model hoặc policy |

| Kết quả | Ý nghĩa |
|---|---|
| PASS | Không có finding FAIL. Mục ignored, exception và rule bị skip được liệt kê, không thành kết quả riêng |
| FAIL | Có ít nhất một finding FAIL |
| INCOMPLETE | Thiếu input, lỗi quét, hoặc có lời gọi chưa kiểm tra được |
| NOT CHECKED | Có phần bị bỏ qua và chưa kiểm tra RTE call nào |

Dấu tích trên dòng nghĩa là Auto Fix sửa được. Các dòng **IGNORED**, **EXCEPTION**, **SKIPPED** (giới hạn
coverage, exception khớp, rule đặt `skip`) bị ẩn cho tới khi bật **Hiện mục bỏ qua**; dòng tóm tắt ghi số
lượng, tooltip liệt kê coverage và các thiết lập đã áp dụng.

Ô lọc phía trên kết quả thu hẹp các dòng; **Cây file** trong So sánh và report xuất ra dùng cùng cú pháp.
Gõ `result:IGNORED` (hoặc `EXCEPTION`, `SKIPPED`) sẽ liệt kê các dòng đó cả khi chưa bật **Hiện mục bỏ
qua**. Phần nào ô lọc không dùng được sẽ được ghi màu đỏ bên dưới và bỏ qua.

| Gõ | Hiện |
|---|---|
| `rte speed` | Dòng chứa cả hai từ |
| `"Rte_Read Speed"` | Đúng cụm từ |
| `*.c`, `rte_*.h` | File có tên khớp mẫu |
| `-word`, `-status:identical` | Dòng không chứa nó |
| `a OR b` | Dòng có một trong hai |
| `status:modified,added` | So sánh: file có verdict đó (`modified`, `comment`, `unimportant`, `added`, `deleted`, `identical`, `error`, `moved`) |
| `ext:c`, `path:src`, `model:Ctrl` | So sánh: phần mở rộng, đường dẫn, model |
| `result:FAIL`, `type:codegen`, `file:Rte` | Code Check: kết quả, loại, file |

Code Check đọc file `.c` được sinh: RTE call Sender/Receiver so với ARXML, Interface Package NVM/DEM và lời
gọi hàm bị cấm. Không expand macro và không kiểm tra tích hợp BSW.

**Cài đặt → Policy Code Check…** chứa policy: prefix và hàm bị cấm, Package NVM/DEM, severity của từng rule
(`fail`, `warn`, `skip`, `off`), ánh xạ hàm và exception theo phạm vi. Trong **Phạm vi**, nhập glob loại trừ
(mỗi dòng một mẫu) và regex bỏ qua Port. **Lưu** sẽ chạy lại check. **Nhập file policy…** nạp file policy YAML hoặc JSON vào
trình sửa; xem [checker-policy.yaml](https://github.com/longvo92/codegen-studio/blob/main/examples/checker-policy.yaml).

## Auto Fix

**Auto Fix (N)** bổ sung các khai báo có trong ARXML đã generate cho cả N lỗi codegen một lần, rồi chạy lại
Code Check. **Hoàn tác** bên cạnh khôi phục lần Auto Fix gần nhất của phiên. Không có preview và không hỏi
xác nhận.

- All-or-nothing. Chỉ cần một lỗi codegen không sửa được (access mode không khớp, Model version không
  khớp, xung đột với định nghĩa sẵn có) thì không ghi gì; tooltip của nút và dòng bên cạnh nói rõ lý do.
- Vi phạm rule và cảnh báo không chặn Auto Fix và không bị thay đổi.
- Công cụ tự tìm ARXML đã generate: thư mục `<Model>_autosar_rtw` có cùng Model version với code. Nếu
  không tìm thấy, đặt thư mục codegen trong **Cài đặt → Code Check → Sửa ARXML**. XSD AUTOSAR tùy chọn ở đó
  dùng để kiểm tra kết quả.
- ZIP hoặc Git revision không bao giờ bị sửa: hãy mở thư mục.
- Hỗ trợ bổ sung: datatype, interface, port, connector, data element và access point Sender/Receiver.
  Client/Server, NV data và tạo component/runnable nằm ngoài phạm vi.
- Hoàn tác chỉ có trong phiên. Hãy để CURRENT dưới version control.

## So sánh

1. **File → Mở…**: CURRENT là bản đang review, **So sánh với** là BASELINE. Mỗi bên là thư mục, ZIP hoặc
   Git revision (branch, tag, commit hay `HEAD~1`) của thư mục ở ô còn lại. Khi CURRENT là thư mục trong
   repository Git, **Bản generate trước** gợi ý `HEAD~1` làm BASELINE. Cũng có thể thả cả hai vào cửa sổ,
   BASELINE trước. **File → Nguồn gần đây** mở lại một cặp nguồn hoặc phép
   so sánh Git gần đây.
2. **File → So sánh với Git…** so sánh hai commit của một thư mục trong repository Git: chọn thư mục, giữ
   Ctrl để chọn hai commit, bấm chuột phải rồi chọn **So sánh các commit đã chọn**. Commit cũ hơn là
   BASELINE; **Đổi chỗ BASELINE và CURRENT** đảo chiều. **So sánh với working tree** gồm cả thay đổi chưa
   commit. Chỉ dùng commit local; không fetch hay checkout.
3. Chọn file trong **Cây file** để xem diff. **F7** / **F8** đến thay đổi trước / sau giữa các file,
   **Ctrl+F** tìm trong file đang mở. Chọn một mục trong **Thay đổi chính** để đến thay đổi AUTOSAR hoặc A2L.
4. Lọc file trong ô phía trên **Cây file** (cú pháp ở phần Code Check), hoặc dùng **Xem → Ẩn file Identical**. **Comment** và **Unimportant** dưới cây
   file là quy tắc so sánh: tắt một mục sẽ làm mờ các khác biệt đó và F7/F8 bỏ qua chúng. **Quy tắc tùy
   chỉnh** (hiện khi đã thêm quy tắc) liệt kê từng quy tắc tùy chỉnh theo cách đó, nên có thể làm mờ riêng
   một quy tắc.

| Verdict | Ý nghĩa |
|---|---|
| Modified | Thay đổi thật; cần review |
| Added / Deleted | Chỉ có ở CURRENT / chỉ có ở BASELINE |
| Comment / Unimportant | Chỉ comment / chỉ là generator noise đã được chứng minh |
| Identical | Không khác biệt |
| Not compared | File không đọc hoặc không so sánh được |

Chỉ generator noise đã được chứng minh mới bị lọc: comment, đổi tên identifier sinh tự động đã xác minh một-một,
metadata UUID/ngày/mô tả trong ARXML, và định dạng. Mọi thứ khác vẫn là thay đổi thật, kể cả đổi thứ tự câu
lệnh. Thêm quy tắc noise riêng trong **Cài đặt → Quy tắc Compare…**, mục **Quy tắc tùy chỉnh**: thêm một định
dạng tệp (mẫu tên tệp như `*.c;*.h`), rồi các quy tắc bỏ qua đoạn khớp, dòng khớp hoặc khối giữa hai dấu, và
kiểm tra từng quy tắc bằng **Thử**. Quy tắc sẽ ẩn quá nhiều nội dung của file thì không được áp dụng và
phần đầu file có ghi chú.

## Cài đặt và bố cục

- **Cài đặt → Cài đặt…** chứa ngôn ngữ (English hoặc Tiếng Việt), theme và nhập/xuất YAML. Tùy chọn report đặt trong file YAML hoặc dòng lệnh (xem tài liệu CLI).
  Nhập chỉ sửa bản nháp; **Lưu** áp dụng và ghi nhớ, **Hủy** bỏ. **Cài đặt → Ngôn ngữ** và **Theme** đổi ngay.
- Mỗi panel có thể đóng, di chuyển hoặc bật lại từ **Xem**. Mỗi view giữ bố cục riêng; **Xem → Khôi phục
  bố cục** đưa view hiện tại về mặc định.

| Phím tắt | Tác vụ |
|---|---|
| **Ctrl+O** / **Ctrl+G** | Mở / So sánh với Git |
| **Ctrl+L** | Đưa con trỏ vào ô lọc của Code Check hoặc Cây file |
| **F5** | Chạy: kiểm tra lại, và so sánh lại khi đã mở hai nguồn |
| **Ctrl+1** / **Ctrl+2** | View Code Check / So sánh |
| **F7** / **F8** | Thay đổi trước / sau giữa các file |
| **Ctrl+Home** / **Ctrl+End** | Thay đổi đầu / cuối trong file |
| **Ctrl+F**, **F3** / **Shift+F3** | Tìm, kết quả sau / trước |
| **Ctrl+E** | Xuất report |
| **Ctrl+,** | Cài đặt |
| **F1** | Hướng dẫn này |

## Dòng lệnh và CI

Mọi thứ trên cũng chạy được trong terminal, cho script và pipeline:

```powershell
compare-tool --check-current Current
compare-tool Baseline Current --report report.html
```

Exit code `0` là sạch, `1` có thay đổi thật hoặc rule FAIL, `2` quét chưa hoàn tất hoặc có lỗi. Danh sách đầy đủ
các tùy chọn, exit code, JSON/SARIF và file policy nằm trong
[tài liệu dòng lệnh](https://github.com/longvo92/codegen-studio/blob/main/docs/cli.md) (tiếng Anh), hoặc chạy `compare-tool --help`.
