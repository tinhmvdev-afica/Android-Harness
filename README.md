# Android Cloning Harness — v0.1

CLI Python điều phối công việc tuần tự, lưu tiến độ bằng SQLite và dừng để người dùng duyệt kết quả. Đây là bản nền tảng chạy được, **chưa phải hệ thống tự clone APK hoàn chỉnh**.

## Chạy ngay trên Windows

Yêu cầu Python 3.11+. Không cần thư viện runtime ngoài standard library. Tại thư mục repository, dùng PowerShell:

```powershell
$achPython = uv python find
& $achPython -m ach --help
& $achPython -m ach doctor
& $achPython -m ach init workspace/demo --workflow workflows/demo.toml
& $achPython -m ach run workspace/demo
Get-Content workspace/demo/analysis/demo.txt
& $achPython -m ach approve workspace/demo analysis --note "Da doc ket qua demo"
& $achPython -m ach resume workspace/demo
& $achPython -m ach status workspace/demo
& $achPython -m ach report workspace/demo
```

Nếu không dùng `uv`, đặt `$achPython` thành đường dẫn Python thật đã cài. Trên máy hiện tại lệnh `python` qua WindowsApps không chạy được, nhưng `uv python find` tìm được Python 3.14.

`doctor` chỉ tìm executable trong PATH và biến Android SDK; các tool tích hợp mặc định là tùy chọn. Dùng `doctor --require git --require adb` để trả mã 1 khi thiếu tool được yêu cầu. Nó không kiểm tra đăng nhập, phiên bản tương thích hay khả năng kết nối MCP. REA không được giả định có CLI.

Có thể cài CLI vào virtual environment bằng `python -m pip install -e .` rồi dùng `ach`. Cách chạy module ở trên không cần cài package. Khi cài package, giữ bản sao thư mục `workflows` để chọn template.

## Chức năng hiện có

- `init PROJECT --workflow FILE [--apk FILE]`: tạo workspace mới, sao chép cấu hình và APK, không ghi đè thư mục đã tồn tại. Kiểm tra APK là ZIP có AndroidManifest.xml; chưa xác minh chữ ký hoặc khả năng cài đặt.
- `run PROJECT` / `resume PROJECT`: chạy từ stage đầu chưa hoàn thành, dừng khi lỗi hoặc chờ duyệt.
- `status PROJECT`: đọc trạng thái đã lưu. Việc xác minh hash diễn ra khi run/resume/approve/reject.
- `approve PROJECT STAGE --note TEXT` / `reject ...`: ghi quyết định và hash kết quả trong SQLite.
- `retry PROJECT STAGE --note TEXT`: đặt lại stage lỗi/từ chối/bị chặn cùng các stage phía sau; sau đó gọi resume. Lịch sử lần chạy và quyết định cũ được giữ lại.
- `report PROJECT`: in JSON chứa stage, attempts và events ra stdout.

Mã thoát: 0 khi lệnh thành công (bao gồm đang chờ approval), 1 khi lỗi/blocked/rejected hoặc thiếu tool, 130 khi Ctrl+C.

## Workflow Android

### Workflow REA → Codex đã nối công cụ thật

`configure-analysis` đọc đăng ký REA hiện có trong `$CODEX_HOME/config.toml` (mặc định `~/.codex/config.toml`), lấy Node, REA entry script, JAVA_HOME và JADX JAR. Lệnh tìm Codex executable đã cài trên Windows, rồi ghi argv tường minh vào workflow local; không cài tool, sửa config Codex hay sao chép credential. Hiện hỗ trợ registration dạng `node /path/to/rea.mjs mcp` và full Windows JDK.

```powershell
$achPython = uv python find
& $achPython -m ach configure-analysis
& $achPython -m ach init workspace/my-app `
  --workflow workflows/rea-codex.local.toml `
  --apk "D:\APK\base.apk"
& $achPython -m ach run workspace/my-app
```

Lệnh cấu hình không ghi đè file đã tồn tại. Nếu đã có workflow local, dùng lại nó; khi chuyển máy hoặc đường dẫn tool thay đổi, tạo file khác bằng `--output workflows/rea-codex-v2.local.toml` và dùng workspace mới. File `*.local.toml` chứa đường dẫn riêng của máy và được gitignore.

Hai stage:

1. `apk-analysis`: REA `inspect-android-package --format json` qua JADX, lưu full Evidence trong `analysis/rea-report.json`. Gate xác minh evidence_id, operation, package và digest khớp APK trước/sau phân tích. Stage này không có checkpoint để pipeline tiếp tục tạo tài liệu.
2. `documentation`: Codex exec, sandbox read-only, nhận projection nhỏ của evidence qua stdin và trả JSON theo schema. Harness kiểm tra evidence_id, digest, scope, nội dung và unknowns, sau đó ghi `analysis/core-functions.md` và `analysis/documentation.json`. Stage dừng chờ duyệt.

Projection gửi Codex gồm package/SDK, permissions và các trường component được chọn; không đưa raw manifest metadata hoặc raw_result vào prompt. Mọi dữ liệu APK được coi là dữ liệu không tin cậy. Codex được yêu cầu không gọi tool, đọc file khác, chạy app hay gọi API app. Đây vẫn là một lần sử dụng dịch vụ Codex qua tài khoản hiện có và có thể tiêu quota của tài khoản.

```powershell
& $achPython -m ach status workspace/my-app
Get-Content workspace/my-app/analysis/core-functions.md -Encoding utf8
& $achPython -m ach approve workspace/my-app documentation --note "Da doi chieu evidence"
& $achPython -m ach resume workspace/my-app
```

**Phạm vi hiện tại là `static-package-only`:** manifest, components, permissions, counts. File tên core-functions là tài liệu sơ bộ và phải ghi rõ core chưa được xác minh; chưa đọc thân hàm, trace luồng nghiệp vụ hoặc khảo sát UI. Chỉ APK truyền bằng `--apk` được phân tích; các split bên cạnh không tự được gộp/phân tích. Đầu ra không thay cho đặc tả clone hoàn chỉnh.

Raw stdout/stderr, prompt, schema và response được giữ trong `logs/rea-<id>/` và `logs/codex-<id>/`. Nếu Codex không đăng nhập hoặc bị sandbox bên ngoài chặn truy cập hồ sơ `.codex`, stage thất bại và lưu lỗi; sửa môi trường rồi dùng `retry ... documentation --note ...` và `resume`. Không cần chạy REA lại khi evidence vẫn nguyên vẹn. Không tự tắt sandbox hoặc copy auth vào workspace.

Đã kiểm chứng trên `workspace/whipp-2.0.2`: `app.whipp` 2.0.2, 9.756 class, 1.979 resource và 42 component; APK SHA-256 `3dce4103e2fa9d98867aa60a59045a7b069ceb04955a89d59428c7e34a189741`. REA 6.9.0, JADX MCP 0.7.1/JDK 17 và Codex executable 0.171.0-alpha.13.2 đã tạo tài liệu thật, dừng WAITING_APPROVAL. Ba split trong thư mục đầu vào chưa phân tích. Mẫu này được giữ trong workspace, không đưa APK vào source package.

### Template clone đầy đủ

Sao chép `workflows/android-clone.toml`, điền lệnh thực tế rồi mới `init`. Template có các stage phân tích APK, tài liệu, kiến trúc, đặc tả, triển khai feature, review, kiểm chứng và báo cáo. Các mảng `command = []` cố ý để trống; `init` từ chối ngay và không tạo workspace. Đây là template cần cấu hình, chưa phải workflow có thể chạy nguyên trạng. Không có output giả để vượt gate.

Ví dụ schema:

```toml
name = "my-workflow"

[[stages]]
id = "analysis"
command = ["C:/tools/analyzer.exe", "--input", "{workspace}/reference/original.apk"]
cwd = "."
outputs = ["analysis/report.json"]
checkpoint = true
timeout = 1800
```

Đường dẫn executable trong ví dụ chỉ minh họa. `command` là argv, không phải shell string. `{workspace}` được thay bằng đường dẫn workspace, `{python}` bằng interpreter của harness. Output luôn tính từ workspace, dù cwd khác. Output phải là file không rỗng; chưa hỗ trợ directory/glob. Các stage chạy đúng thứ tự khai báo, chưa có DAG hoặc chạy song song.

Với script Windows, khai báo interpreter rõ ràng: `pwsh -NoProfile -File ...` hoặc `cmd.exe /d /c ...`. Khi dùng cmd, phải xử lý quoting theo cmd. Đừng đưa secrets vào command: thông báo lỗi hoặc log có thể chứa chúng.

Mỗi feature cần cặp stage implement/review riêng; chạy reviewer trong phiên độc lập. Lệnh build/test phải trả exit code khác 0 khi thất bại. File báo cáo tồn tại **không chứng minh** chức năng đúng: người duyệt phải đọc báo cáo, diff và bằng chứng test. Dùng `source_git = "source"` (hoặc repository con trong `source/`) cho stage cần ràng buộc approval với source. Tool phải tạo Git commit và để working tree sạch khi kết thúc. Harness lưu commit cùng report; không tự commit code thay người dùng.

Khi approve, HEAD phải đúng commit đã ghi và working tree phải sạch, bao gồm untracked files. Khi resume các stage sau, commit đã duyệt phải là tổ tiên của HEAD. Vì thế feature-002 được phép sửa file chung và commit tiếp mà không vô hiệu hóa feature-001. Rewrite lịch sử làm mất commit đã duyệt sẽ bị chặn. Report/spec vẫn được kiểm tra hash như trước; không khai báo source vừa là `outputs` vừa là `source_git`.

Snapshot chỉ bao phủ Git tracked content; file ignored như build/cache không thuộc snapshot. Không tự chứng minh chất lượng hoặc tính đầy đủ của source. Repository phải nằm trong `source/` và `source_git` phải trỏ đúng repo root. Khởi tạo repository trong source và cấu hình Git identity trước khi chạy tool tạo commit.

TOML được chọn cho v0.1 để dùng parser sẵn trong Python. SQLite dùng trực tiếp `sqlite3`; CLI dùng `argparse`. Chưa cần Typer/Rich, SQLAlchemy hoặc YAML để kiểm chứng vòng lặp cơ bản.

## Trạng thái và phục hồi

`PENDING → RUNNING → WAITING_APPROVAL → COMPLETED`. Stage không có checkpoint chuyển thẳng COMPLETED sau khi command và kiểm tra output đạt yêu cầu. Lỗi chuyển FAILED; reject chuyển REJECTED.

Nếu tiến trình harness chết khi stage RUNNING, lần resume tiếp theo đánh dấu BLOCKED. **Kiểm tra tiến trình con và thay đổi trong workspace trước khi retry**; runner không suy đoán tác vụ đã hoàn tất. `status` và `report` đọc SQLite bằng kết nối read-only, không lấy OS lock; WAL cho phép đọc khi runner đang hoạt động. OS lock ngăn hai CLI ghi cùng điều khiển một workspace; lock tự nhả khi process kết thúc. Lock không ngăn các chương trình bên ngoài sửa file.

Khi output đã duyệt bị sửa/xóa, run/resume hoặc quyết định approval sẽ vô hiệu hóa stage đó và các stage phía sau. Không hoàn tác file nguồn tự động. Trước mỗi attempt, runner chuyển từng output cũ vào `logs/<attempt>/prev/<relative-path>`. Mỗi output phải được tạo lại; kết quả mới giống byte-for-byte vẫn hợp lệ. Không khôi phục output cũ tự động khi thất bại. Log của tool và lỗi harness ở `logs/<attempt>/attempt.log`. Các stage không được khai báo output trùng hoặc đường dẫn output cha/con chồng nhau.

Workflow được đóng băng theo hash lúc init. Đổi lệnh/phạm vi bằng template mới và workspace mới; chưa có migration workflow giữa chừng. Init dựng workspace trong thư mục tạm cạnh đích rồi rename; lỗi copy/SQLite không để lại project làm dở. DB có `schema_version=2`; lần mở ghi đầu tiên nâng DB v0.1 lên v2, giữ lịch sử cũ (actor cũ để null). Approval mới ghi tên tài khoản OS, không phải chứng thực danh tính. Sao lưu cả workspace (SQLite + WAL/SHM nếu còn, artifacts và Git repository), khi runner đã dừng.

Lệnh con chạy với quyền người dùng hiện tại. Kiểm tra đường dẫn/cwd **không phải sandbox**. Chỉ chạy workflow tin cậy; cấu hình sandbox của Codex/tool riêng khi tích hợp. Trên Windows, mỗi attempt chạy trong Job Object có kill-on-close. Launcher chờ được gắn vào job rồi mới chạy lệnh. Runner terminate job và chờ không còn process hoạt động trước khi hash output, kể cả exit 0. Cleanup không xác nhận được sẽ ghi BLOCKED và giữ lỗi gốc trong DB/log. Tham khảo [Microsoft Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects).

Trên POSIX, runner dừng process group ở mọi nhánh; process tự `setsid()` có thể thoát group, nên chưa bảo đảm containment như Windows Job Object. Các daemon đã tồn tại bên ngoài job cũng không thuộc quyền quản lý của attempt; chạy Gradle với `--no-daemon` và tránh giao việc cho service ngoài job. Mất điện vẫn cần đối soát.

## APK mới + một máy Android: không cần hồ sơ cũ

Kết nối máy bằng USB, bật USB debugging, chấp nhận khóa ADB và mở khóa màn hình. Truyền APK đơn hoặc thư mục chứa `base.apk` cùng các split thuộc cùng phiên bản. Máy cần có ADB, aapt2, REA/JDK/JADX, Codex đã đăng nhập và skill `apk-app-analysis`; harness dùng công cụ đang có, không tự cài dependencies.

```powershell
$achPython = (uv python find).Trim()
& $achPython -m ach analyze-apk workspace/app-moi `
  --apk 'D:\Inputs\app-moi' `
  --synova-root 'D:\Tools\synova-kit\synova-kit'
```

Nếu chỉ có đúng một máy ADB ở trạng thái `device`, harness chọn máy đó. Có nhiều máy thì thêm `--serial <serial>`. Có thể chỉ định `--adb`, `--aapt2`, `--capture-skill`; mặc định tìm Android SDK theo environment hoặc SDK của user. `--init-only` tạo project để xem workflow trước khi chạy. Không đọc hồ sơ app ở thư mục cạnh APK; chỉ copy những file `.apk` trong đường dẫn đầu vào.

Workflow mới gồm năm stage:

1. `apk-analysis`: REA đọc package và xác minh hash APK.
2. `rea-deep`: Codex chọn truy vấn từ manifest và bằng chứng vừa có; adapter chỉ chạy REA search/class/method/references bằng argv cố định. Lưu full Evidence; phải đọc được ít nhất một thân hàm mới qua gate.
3. `device-survey`: đối chiếu toàn bộ hash base/split đang cài. Nếu chưa có package, cài chính bộ APK đã truyền; nếu đã có bản khác thì dừng, không cài đè/gỡ/reset. Mở app, chụp PNG/XML/JPEG, gửi ảnh thật cho Codex để quan sát, chọn một bước và xem lại ảnh sau thao tác. Có tối đa 12 truy vấn REA bổ sung để đọc handler gặp trên màn hiện tại. Android CLI (`android layout --flat --no-idle --device ...`) lưu thêm layout JSON khi có sẵn; PNG ADB và JSON gốc được giữ; khi dùng CLI, XML kiểm tra selector được chuẩn hóa từ layout phẳng (nhãn trong card được nhóm theo bounds). Tránh chạy đồng thời hai UIAutomator trên cùng máy. Không dùng nhãn destination dự kiến làm bằng chứng đã đến màn đó.
4. `synova-compose`: tạo core mới và luồng mới từ method evidence + ảnh + chuyển trạng thái đã review. Ảnh được đánh dấu private không đi vào báo cáo; luồng `observed` phải có cạnh đã review cho từng cặp ảnh liên tiếp. Luồng code-only/partial phải ghi đúng giới hạn.
5. `synova-export`: renderer điền template Synova đã đóng băng; tạo HTML, Markdown và coverage, rồi dừng `WAITING_APPROVAL`.

Mặc định tối đa 12 truy vấn tĩnh, 200 input UI và 12 truy vấn handler bổ sung. `--max-rea-queries` đổi ngân sách tĩnh; `--max-actions` đổi số input UI mỗi lần chạy (1–1000); chờ/đọc handler có giới hạn riêng, tối đa ba lần ngân sách input về lượt quan sát. Hết ngân sách vẫn giữ hàng đợi để tiếp tục, không đánh dấu đã khảo sát hết. Lệnh có thể mất nhiều phút và dùng nhiều lượt Codex; không cam kết tìm mọi màn. Feed vô hạn, canvas không có semantics, ads, đăng nhập, backend, paywall hoặc quyền hệ thống có thể chặn nhánh.

Hành động tự động giới hạn ở navigation, scroll và input giả cục bộ. Helper kiểm tra foreground, cấu trúc UI, selector duy nhất và nội dung control ngay trước input. Navigation/Back/scroll rõ ràng có thể dựa trên ảnh và semantics UI, lưu `ui_evidence` với `grounding=runtime_ui_only`, không tạo ID code giả. Input/nhấn giữ vẫn cần bằng chứng handler. Mọi chuyển màn phải được review ảnh sau trước khi gắn nhãn observed. Không tự mua, nhận trial, gửi/chia sẻ, đăng nhập, lưu hồ sơ, đặt launcher mặc định hoặc đổi quyền. Đây là agent có giới hạn và bộ kiểm tra, không phải một sandbox có thể chứng minh mọi tác dụng của app tùy ý; nên dùng máy/tài khoản thử.

Bộ duyệt lưu frontier bền vững trong `runtime/frontier.json`: mỗi control/chiều cuộn có trạng thái pending, visited, no_change, blocked hoặc uncertain/awaiting_review. Nó ưu tiên khám phá các tab trước, sau đó tới nhánh chi tiết và cuộn; các nhánh sâu được giữ để quay lại; khi hết nhánh cục bộ thì Back hoặc tìm đường ngắn trên các cạnh đã review để đến nhánh còn thiếu. Selector lưu resource ID/class/text/description/labels, không lưu tọa độ để phát lại. Mỗi input vẫn kiểm tra control duy nhất và bounds từ UI hiện tại. Cạnh bị đổi hoặc selector không khớp bị vô hiệu hóa. Nếu cùng thao tác quay lại đưa tới đích khác do nơi mở màn/ngăn xếp điều hướng thay đổi, cache dùng kết quả mới nhất; lịch sử bằng chứng vẫn giữ nguyên. Graphify và UI map chỉ xuất các cạnh hiện còn dùng được. Cùng control đã kiểm chứng ở các viewport của cùng màn trở thành `known_route`, chỉ là gợi ý điều hướng; chỉ tạo cạnh observed sau khi thực hiện và review ảnh thật. Nhánh bị từ chối do layout stale được thử lại tối đa một lần khi log chứng minh chưa gửi input. Thao tác `no_change` vẫn được đối chiếu ảnh và kết thúc review.

Lịch có miền giá trị ngày/tháng/năm rất lớn: bộ duyệt kiểm chứng mẫu cho từng kiểu điều hướng và ghi `sampled_repeat` cho giá trị lặp, kèm action đại diện. Các giá trị đó chưa được thử hết; không đồng nghĩa đã kiểm thử mọi ngày lịch. Danh sách screen/state/nhánh giữ riêng trong coverage và đồ thị. ViewPager/HorizontalScrollView dùng gesture ngang. Mở form để đọc UI là navigation; lưu/gửi form vẫn thuộc nhánh ghi dữ liệu bị chặn. Input chưa biết kết quả không tự phát lại khi resume.

Một nhánh mua hàng, ghi hồ sơ, quyền, đăng nhập hay UI không đủ semantics được ghi blocked; bộ duyệt tiếp tục các nhánh khác. Màn riêng tư chỉ cho phép thoát bằng Back; dashboard trống/chỉ số mặc định không tự coi là dữ liệu riêng tư. Quảng cáo chỉ được đóng/bỏ qua hoặc Back. Nếu ra app khác, ghi blocker và mở lại entry của app đích bằng intent MAIN/LAUNCHER đầy đủ, không thao tác app ngoài. Khi resume ở launcher ngoài app cũng tự mở lại entry. Các lần launch thật được ghi trong runtime `launches.jsonl`; không tạo cạnh UI giả. Màn loading được chờ theo loại màn (không theo pixel), chỉ thử Back nếu hết hai lần chờ mà còn bị kẹt. Tự động không thể chứng minh đã tìm mọi màn của APK tùy ý: canvas, trạng thái phụ thuộc tài khoản/server và vòng lặp nội dung có thể để lại nhánh chưa tới. `coverage.json` luôn nêu khoảng trống.

Bản đồ đường đi cập nhật trong workspace:

- `runtime/navigation.json`: snapshot đầy đủ sau lượt khảo sát; frontier sống ở `runtime/frontier.json` để giữ qua retry/continue.
- `graphify-out/graph.json`: đồ thị có hướng chỉ gồm cạnh đã đối chiếu ảnh, gắn ID action và ảnh trước/sau; không xuất màn riêng tư.
- `graphify-out/graph.html`: tạo bởi graphify đang cài nếu có; log lỗi export nằm trong runtime logs, không bắt cài dependency mới.
- `.codex/android/ui-map.json`: selector cache theo quy cách skill android-cli, chỉ ghi selector đã dùng thành công, không chứa bounds/center. Cache không thay cho bằng chứng hiện tại.

Tra cứu đường đã quan sát bằng graphify:

```powershell
graphify path "Tập" "Chi tiết bài tập" --graph workspace/app-moi/graphify-out/graph.json --directed
```

Tên màn có thể trùng giữa các viewport; dùng ID node trong graph để chọn chính xác. Đường chỉ tồn tại khi đã quan sát đủ cạnh; không suy ra cạnh Back tự động. Android CLI được tìm trên PATH hoặc truyền `--android-cli`; dùng `--no-idle` với timeout 30 giây để animation không chặn phiên đọc; nếu vẫn lỗi, giữ ảnh và blocker. Back không cần tọa độ và vẫn yêu cầu đúng app foreground. Khi không có CLI thì dùng XML ADB. Không tự cài/cập nhật CLI.

Ảnh/cây UI được đưa tới dịch vụ Codex để phân tích trong phạm vi tác vụ này. Không dùng màn hình có bí mật hoặc dữ liệu cá nhân; raw captures và log có thể chứa nội dung thiết bị, lưu cục bộ trong workspace. Phân loại private bằng model không thay thế việc dùng dữ liệu thử.

Đầu ra chính nằm trong workspace mới:

- `reports/analysis.html`, `docs/core-functions.md`, `docs/screen-flows.md`.
- `reports/interaction-map.md`: control đã thấy, purpose/effect và trạng thái thao tác.
- `reports/coverage.json`: ảnh, cạnh đã review, nhánh chưa tới được và lý do dừng; không giả phần trăm hoàn tất.
- `reports/evidence-index.json`: chỉ mục hash và đường dẫn bằng chứng.
- `analysis/deep.json`, `analysis/runtime.json`, `analysis/fresh-bundle.json`, `analysis/fresh-analysis.json`: bằng chứng và nội dung có cấu trúc.

Khi runtime bị chặn nhưng đã attest được app, pipeline có thể xuất báo cáo một phần, kể cả chưa có ảnh công khai hoặc chưa đủ bằng chứng để đề xuất core. File trống về chức năng phải nói rõ thiếu bằng chứng; `WAITING_APPROVAL` chỉ xác nhận artifact đã được tạo, không khẳng định đã khảo sát đủ app.

Sau khi tự xử lý màn hệ thống/đăng nhập hoặc mở màn tiếp theo trên điện thoại, tiếp tục bản **chưa duyệt**:

```powershell
& $achPython -m ach continue-survey workspace/app-moi --note "Da xu ly man he thong, app dang mo tai Home"
```

Lệnh giữ ảnh và intent cũ, chụp lại trạng thái hiện tại, không lặp một action đã ghi intent trên cùng trạng thái; tạo lại các báo cáo phía sau. Báo cáo đã approve phải dùng workspace mới để mở rộng phạm vi. Nếu harness bị ngắt ở `RUNNING`, dùng `resume` để phát hiện gián đoạn rồi `retry <stage> --note ...` sau khi kiểm tra trạng thái thiết bị. Không tự chạy lại input chưa biết kết quả. `status` và `report` xem được trong lúc đang chạy.

Skill gốc yêu cầu app thử no-ads đã cài, standalone APK và code evidence trước mọi thao tác. Adapter mới phục vụ yêu cầu khảo sát trực tiếp bộ APK người dùng cung cấp: hỗ trợ exact base/split attestation, cài khi package chưa có và điều hướng quan sát dựa trên UI thật. Nguồn code và nguồn UI được ghi riêng; không tạo no-ads, không giả phiên khảo sát lịch sử. Các ranh giới hành động nhạy cảm và kiểm tra đúng app vẫn được giữ.

## Phân tích Synova từ bộ bằng chứng đã có

`configure-analysis` hỗ trợ skill `skills/app-analysis/SKILL.md` của Synova. Nhánh này dành cho hồ sơ đã có bằng chứng code/runtime và ảnh được chọn; không tự điều khiển thiết bị hoặc suy ra luồng màn hình từ manifest. Workflow mặc định không truyền hai option dưới vẫn là `static-package-only`.

```powershell
$achPython = (uv python find).Trim()
& $achPython -m ach configure-analysis `
  --synova-root 'D:\Tools\synova-kit\synova-kit' `
  --evidence-bundle workspace/whipp-synova-input-v2.json `
  --output workflows/whipp-synova-v2.local.toml
& $achPython -m ach init workspace/whipp-2.0.2-synova-v2 `
  --workflow workflows/whipp-synova-v2.local.toml `
  --apk 'D:\Tools\analysis\apps\whipp\inputs\2.0.2\base.apk'
& $achPython -m ach run workspace/whipp-2.0.2-synova-v2
& $achPython -m ach status workspace/whipp-2.0.2-synova-v2
```

Với workspace đã tạo, dùng `status`/`resume`; không chạy lại `configure`/`init` vào cùng đích. Hai option `--synova-root` và `--evidence-bundle` đi cùng nhau. Cấu hình lưu bản sao skill, template và bằng chứng trong `*.evidence.json`, pin hash vào workflow. File này chứa ảnh/nội dung hồ sơ riêng nên được gitignore. Đổi bằng chứng hoặc template cần cấu hình và workspace mới.

1. `apk-analysis` chạy REA thật và xác nhận hash APK.
2. `synova-documentation` kiểm tra bộ bằng chứng thuộc cùng APK; gửi nội dung đã chọn và skill cho Codex qua stdin. Ảnh không được gửi; Codex dùng mô tả ảnh và các bản ghi khảo sát do người chuẩn bị bundle đối chiếu. Codex đề xuất luồng, rủi ro và câu hỏi; renderer giữ nguyên danh sách CF từ bundle, điền đúng template Synova. Tài liệu luôn ghi rõ tái sử dụng khảo sát cũ.
3. Harness kiểm tra output rồi dừng `WAITING_APPROVAL`. Không tự duyệt phạm vi.

Đầu ra:

- `reports/analysis.html`: bảy phần theo template Synova, ảnh JPEG nhúng, cạnh dài ≤1080, dưới 15 MB, không JavaScript hoặc tải tài nguyên ngoài. Hyperlink HTTPS tới nguồn được phép.
- `docs/core-functions.md`: CF01…; tên, ưu tiên và tiêu chí nghiệm thu; trạng thái `CHỜ DUYỆT`.
- `docs/screen-flows.md`: từng nhánh màn hình, mức bằng chứng và bước chưa xác minh.
- `analysis/synova.json`: kết quả có cấu trúc, hash bundle và REA evidence ID.
- `analysis/synova-evidence.json`: bản sao đầy đủ nguồn, ảnh, skill và template đã dùng, có SHA-256.

Sau khi đã đọc và duyệt:

```powershell
& $achPython -m ach approve workspace/whipp-2.0.2-synova-v2 synova-documentation --note "Da doi chieu luong, CF va cac muc chua xac minh"
& $achPython -m ach resume workspace/whipp-2.0.2-synova-v2
```

Approval CLI nằm trong DB và gắn với hash tài liệu; không tự sửa chữ `CHỜ DUYỆT` trong file. Giữ nguyên output khi approve: sửa file sau khi stage kết thúc sẽ làm hash không khớp và bị chặn. Khi cần sửa nội dung, chuẩn bị bundle và workspace mới để duyệt bản mới. Renderer và runner đều từ chối thay `docs/core-functions.md` có `ĐÃ DUYỆT`, kể cả trước bước archive output cũ. Chưa đồng bộ quyết định trong DB thành nhãn duyệt bên trong Markdown.

Bundle JSON schema 1 (xem `tests/test_synova.py` để có fixture tối thiểu):

- `apk_sha256`: hash APK gốc, chữ thường; `metadata`: `name`, `author`, `date`, `store_url` HTTPS, `downloads`, `rating`, `monetization`.
- `scope_notes`: các câu nêu ngày khảo sát, phiên bản, giới hạn và nguồn chưa có.
- `records`: map ID → `{origin, text, sha256}`. Hash tính trên byte UTF-8 của text, giữ nguyên newline. Chỉ đưa báo cáo được chọn, không đưa token, dữ liệu tài khoản hay network dump.
- `core_functions`: `{id, name, priority, criteria, data_source, implementation, evidence, evidence_ids}`. ID liên tiếp từ CF01; priority là `Bắt buộc` / `Nên có` / `Phụ`; evidence_ids phải tồn tại trong records.
- `screens`: `{id, name, components, captured, origin, quality: 80, jpeg, sha256}`. `jpeg` là base64 JPEG đã nén; hash của byte ảnh. `quality` ghi nhận công đoạn chuẩn bị, không thể xác minh chính xác mức nén từ JPEG. Chọn một ảnh cho mỗi nhóm màn, đối chiếu ảnh thật và chú thích trước khi chạy.

Nhánh `configure-analysis` tái sử dụng bằng chứng lịch sử. Hash chứng minh dữ liệu không đổi, không chứng minh mọi mô tả trong hồ sơ là đúng. Nhánh này không tạo `session.json` hoặc giả lập attestation mới; Codex chỉ nhận phần văn bản đã chọn. Với APK chưa có hồ sơ, dùng `analyze-apk` ở trên để chạy REA class/method, khảo sát thiết bị và gửi ảnh thật cho Codex.

## Kiểm thử và cấu trúc

```powershell
& $achPython -m unittest discover -s tests -v
```

- `ach/engine.py`: workflow, SQLite, process, checkpoint, recovery.
- `ach/cli.py`: CLI và doctor.
- `ach/integrations.py`: cấu hình tool hiện có, REA package inspection và Codex documentation.
- `ach/synova.py`: pin skill/template/evidence, Codex tổng hợp luồng và xuất báo cáo Synova.
- `ach/fresh.py`: phân tích APK mới, đối chiếu base/split đã cài, khảo sát thiết bị và tạo bằng chứng/báo cáo mới.
- `ach/process.py`, `ach/process_gate.py`: quản lý cây process và Windows Job Object.
- `workflows/`: demo chạy thật bằng Python và template Android chưa nối tool.
- `tests/test_engine.py`: trạng thái, approval, hash, retry, timeout, lock và validation.

## Lộ trình tiếp theo

1. Mở rộng độ bao phủ handler/model dữ liệu ngoài ngân sách khảo sát mặc định; hiện đã có REA class/method/reference và đối chiếu runtime base/split.
2. Duyệt core function và các khoảng trống code/runtime trước khi chuyển báo cáo thành đặc tả.
3. Nối Spec Kit, implement/review từng feature và Gradle qua workflow.
4. Kiểm thử toàn tuyến APK đầu vào → APK build + báo cáo, bao gồm gián đoạn thực tế.

Chưa triển khai dashboard, parallel agents, tự so sánh screenshot hay tự xác nhận chất lượng Android. Đã có test process cháu sống sau exit 0, lỗi cleanup, Ctrl+C mô phỏng, source Git qua nhiều feature và CLI end-to-end. Chưa kiểm thử mất điện, Ctrl+C từ terminal thật, POSIX và clone app thực tế.
