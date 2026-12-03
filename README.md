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

`doctor --synova-root D:/Tools/synova-kit/synova-kit` kiểm tra đăng ký REA MCP, Node, JDK, JADX JAR, Apktool, Android SDK, capture skill và mẫu báo cáo Synova trên máy. Thêm `--require rea --require apktool --require aapt2 --require synova` để nhận mã 1 khi thiếu một trong các công cụ đó. Các kiểm tra chỉ đọc cấu hình và đường dẫn cài đặt. Phiên MCP, đăng nhập và kết nối điện thoại được kiểm tra khi chạy workflow.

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

Kết nối máy bằng USB, bật USB debugging, chấp nhận khóa ADB và mở khóa màn hình. Truyền APK đơn hoặc thư mục chứa `base.apk` cùng các split thuộc cùng phiên bản. Máy cần có ADB, aapt2, REA/JDK/JADX, Apktool JAR, Codex đã đăng nhập và skill `apk-app-analysis`; harness dùng công cụ đang có, không tự cài dependencies. Truyền `--apktool-jar PATH` hoặc đặt `ACH_APKTOOL_JAR`; nếu bỏ qua thì tìm `apktool/apktool.jar` cạnh JADX hoặc `apktool.jar` cạnh lệnh `apktool` trên PATH. Đường dẫn và SHA-256 JAR được đóng băng lúc init; thiếu tool báo lỗi ngay.

```powershell
$achPython = (uv python find).Trim()
& $achPython -m ach analyze-apk workspace/app-moi `
  --apk 'D:\Inputs\app-moi' `
  --synova-root 'D:\Tools\synova-kit\synova-kit'
```

Nếu chỉ có đúng một máy ADB ở trạng thái `device`, harness chọn máy đó. Có nhiều máy thì thêm `--serial <serial>`. Có thể chỉ định `--adb`, `--aapt2`, `--capture-skill`; mặc định tìm Android SDK theo environment hoặc SDK của user. `--init-only` tạo project để xem workflow trước khi chạy. `--skip-specialists` bỏ qua 3 lượt reviewer AI phụ trợ (`evidence-agents`) để chạy gọn hơn trong khi vẫn tạo danh mục chọn tài nguyên tĩnh `reports/asset-selection.md` ở `rea-deep` (0 token). Không đọc hồ sơ app ở thư mục cạnh APK; chỉ copy những file `.apk` trong đường dẫn đầu vào.

Workflow mới gồm bảy stage:

1. `apk-analysis`: REA đọc package và xác minh hash APK.
2. `rea-deep`: Codex chọn truy vấn từ manifest và bằng chứng vừa có; adapter chỉ chạy REA search/class/method/references bằng argv cố định. Đồng thời một worker cục bộ trích xuất assets/dữ liệu và gọi Apktool giải mã XML từ toàn bộ base + split APK đã đóng băng. Stage chỉ thành công khi cả REA lẫn danh mục tài nguyên hoàn tất; phải đọc được ít nhất một thân hàm mới qua gate.
3. `data-model` dùng REA để kiểm tra model, lưu trữ và mạng. Với Retrofit, harness lần từ từng khai báo tới nơi cấu hình client và tạo tham số. Kết quả kèm mã bằng chứng và hash.
4. `device-survey`: đối chiếu toàn bộ hash base/split đang cài. Nếu chưa có package, cài chính bộ APK đã truyền; nếu đã có bản khác thì dừng, không cài đè/gỡ/reset. Mở app, chụp PNG/XML/JPEG, gửi ảnh thật cho Codex để quan sát, chọn một bước và xem lại ảnh sau thao tác. Có tối đa 12 truy vấn REA bổ sung để đọc handler gặp trên màn hiện tại. Android CLI (`android layout --flat --no-idle --device ...`) lưu thêm layout JSON khi có sẵn; PNG ADB và JSON gốc được giữ; khi dùng CLI, XML kiểm tra selector được chuẩn hóa từ layout phẳng (nhãn trong card được nhóm theo bounds). Tránh chạy đồng thời hai UIAutomator trên cùng máy. Không dùng nhãn destination dự kiến làm bằng chứng đã đến màn đó.
5. `evidence-agents`: sau khi có bộ bằng chứng, ba agent chạy song song: code/điều hướng, bằng chứng UI đã lưu, và assets/dữ liệu. Mỗi agent chỉ nhận snapshot của phần việc mình; không chia sẻ lịch sử chat hay đọc kết quả của agent khác. Chỉ tiến trình khảo sát ở bước trước được điều khiển điện thoại.
6. `synova-compose`: tổng hợp kết quả agent cùng bằng chứng gốc để tạo core và luồng. Nhận xét của agent không tự trở thành bằng chứng quan sát. Ảnh private không đi vào báo cáo; luồng `observed` phải có cạnh đã review cho từng cặp ảnh liên tiếp. Luồng code-only/partial phải ghi đúng giới hạn.
7. `synova-export`: renderer điền template Synova đã đóng băng; tạo HTML, Markdown và coverage, rồi dừng `WAITING_APPROVAL`.

### Chuyển từ Synova sang Spec Kit

Với workspace đã có báo cáo Synova được duyệt, chạy `ach start-speckit PROJECT`. Với workspace mới, thêm `--with-speckit` khi gọi `ach analyze-apk`. Sau khi duyệt báo cáo, `ach resume PROJECT` chạy stage `speckit-handoff`. Cả hai đường dùng lệnh `specify init` trên máy với bộ skill Codex. Đã kiểm tra với Specify 1.4.4.

Mở `PROJECT/specification/speckit/` làm project trong Codex. `HANDOFF.md` liệt kê hồ sơ và hướng dẫn bắt đầu. `synova/` chứa bản sao đã đối chiếu hash của báo cáo, core functions, luồng, các file coverage nếu có và data model khi chỉ mục đã duyệt dẫn tới nó. Quyết định duyệt nằm trong SQLite, nên bản Markdown đóng băng vẫn có thể mang chữ “CHỜ DUYỆT”. Chạy lại dùng tiếp thư mục đã tạo và giữ các file người dùng chỉnh trong Spec Kit.

Spec Kit cài mẫu Constitution cho dự án. Dùng `$speckit-constitution` để chốt nguyên tắc, `$speckit-specify` để viết yêu cầu theo mã CF, sau đó dùng `$speckit-plan` và `$speckit-tasks`. Bước bàn giao chỉ khởi tạo project cục bộ và chuyển đầu vào.

Khi lập plan, ưu tiên kiểm tra hợp đồng API gốc, dịch vụ được phép tích hợp và dữ liệu đóng gói. Mã client trong APK cung cấp bằng chứng tĩnh về cách gọi API. Để tái triển khai mã máy chủ gốc cần nguồn phía server. Với ứng dụng phát hành nội dung trong JSON, chạy `ach reuse-json PROJECT` để xem ID, tên file trong base/split, loại và trạng thái đọc. Sau khi chọn file có quyền dùng, chạy `ach reuse-json PROJECT ASxxxxxx` với ID thực. Bản sao nguyên byte ở `specification/speckit/input-json/ASxxxxxx/data.json`, kèm `source.json` ghi APK, tên gốc và SHA-256. Lệnh nhập các file mà bộ phân tích đã xác nhận cấu trúc JSON. File gắn nhãn animation có thể là hiệu ứng Lottie. API trả JSON được mô tả riêng trong hợp đồng mạng.

Mặc định tối đa 12 truy vấn tĩnh, 24 truy vấn lập bản đồ điều hướng, 200 input UI và 12 truy vấn handler bổ sung. Bản đồ được dựng một lần trước khi mở app và tái dùng khi tiếp tục khảo sát. `--max-rea-queries` đổi ngân sách tĩnh; `--max-actions` đổi số input UI mỗi lần chạy (1–1000); chờ/đọc handler có giới hạn riêng, tối đa ba lần ngân sách input về lượt quan sát. Hết ngân sách vẫn giữ hàng đợi để tiếp tục, không đánh dấu đã khảo sát hết. Lệnh có thể mất nhiều phút và dùng nhiều lượt Codex; không cam kết tìm mọi màn. Feed vô hạn, canvas không có semantics, ads, đăng nhập, backend, paywall hoặc quyền hệ thống có thể chặn nhánh.

`rea-deep` ghi kế hoạch vào `analysis/deep-work.json` trước mỗi nhóm truy vấn và cập nhật nguyên tử sau từng kết quả. Khi stage FAILED hoặc BLOCKED, dùng `ach retry PROJECT rea-deep --note "..."` rồi `ach resume PROJECT`. Harness đối chiếu APK, báo cáo package, cấu hình và hash của từng kết quả trước khi tiếp tục truy vấn còn dở. Nếu đã hết ngân sách mà chưa lấy được thân phương thức nào, kế hoạch được lưu ở `logs/deep-exhausted-*.json` để lần thử sau có thể lập kế hoạch mới.

Các lượt Codex CLI trả JSON (lập kế hoạch, đọc ảnh, đề xuất luồng, tổng hợp và viết tài liệu) mặc định chạy trong thư mục tạm riêng, bỏ context chat cha và cấu hình user, tắt nạp project docs, host skills và các công cụ tích hợp; khi chưa đặt `ACH_CODEX_MODEL`, harness vẫn đọc riêng trường `model` từ `$CODEX_HOME/config.toml` để truyền qua `--model`. Đặt `ACH_CODEX_MODEL` để ghi đè model riêng cho phiên chạy. Desktop bridge chuyển yêu cầu cô lập tới host; phép đo CLI chỉ đại diện cho CLI.

`runtime/code-plan.json` giữ bản đồ điều hướng tĩnh cùng truy vấn REA, trích dẫn nguyên văn thân hàm và giới hạn. Mỗi gợi ý phải gắn với APK và hồ sơ tĩnh hiện tại; không dùng tên class đơn lẻ để coi là có đường đi. Codex đối chiếu gợi ý với control thật trong ảnh/layout, rồi bộ chọn ưu tiên route chưa được kiểm chứng hoặc dẫn tới route còn thiếu. Đi lại vẫn dùng cạnh thiết bị đã review; không mở thẳng Activity hay phát Intent dựa trên bản đồ code. Graphify hiển thị riêng các cạnh `[CODE ONLY]`; chúng không vào UI map đã xác minh.

Các item cùng loại được gán `template_family` và `behavior_variant`. Sau khi mở được một mục đại diện và review ảnh đích, các mục cùng nhóm ở những viewport khác được ghi `sampled_template`, giữ tên/selector và action đại diện. Đổi tên, ảnh, thời lượng hoặc số động tác không tự tạo nhóm hành vi mới. Loại trình phát, điều khiển, nhánh khóa và điều kiện dispatch khác vẫn tách nhóm; không rõ biến thể thì khảo sát riêng. Màn tải/quảng cáo hay ảnh riêng tư chưa đủ để xác lập đại diện. Nếu các mục đã thử cho ra cấu trúc hoặc Activity đích khác nhau, nhóm được mở lại. Coverage và interaction-map ghi rõ các mục cùng mẫu chưa được kiểm chứng riêng, không tính thành chuyển màn `observed`. Phân nhóm dựa trên code/giao diện có thể bỏ sót điều kiện dữ liệu ẩn; đây là khảo sát đại diện, không phải kiểm thử toàn bộ dữ liệu.

Hành động tự động giới hạn ở navigation, scroll và input giả cục bộ. Helper kiểm tra foreground, cấu trúc UI, selector duy nhất và nội dung control ngay trước input. Navigation/Back/scroll rõ ràng có thể dựa trên ảnh và semantics UI, lưu `ui_evidence` với `grounding=runtime_ui_only`, không tạo ID code giả. Input/nhấn giữ vẫn cần bằng chứng handler. Mọi chuyển màn phải được review ảnh sau trước khi gắn nhãn observed. Không tự mua, nhận trial, gửi/chia sẻ, đăng nhập, lưu hồ sơ, đặt launcher mặc định hoặc đổi quyền. Đây là agent có giới hạn và bộ kiểm tra, không phải một sandbox có thể chứng minh mọi tác dụng của app tùy ý; nên dùng máy/tài khoản thử.

Bộ duyệt lưu frontier bền vững trong `runtime/frontier.json`: mỗi control/chiều cuộn có trạng thái pending, visited, no_change, blocked hoặc uncertain/awaiting_review. Nó ưu tiên khám phá các tab trước, sau đó tới nhánh chi tiết và cuộn; các nhánh sâu được giữ để quay lại; khi hết nhánh cục bộ thì Back hoặc tìm đường ngắn trên các cạnh đã review để đến nhánh còn thiếu. Selector lưu resource ID/class/text/description/labels, không lưu tọa độ để phát lại. Mỗi input vẫn kiểm tra control duy nhất và bounds từ UI hiện tại. Cạnh bị đổi hoặc selector không khớp bị vô hiệu hóa. Nếu cùng thao tác quay lại đưa tới đích khác do nơi mở màn/ngăn xếp điều hướng thay đổi, cache dùng kết quả mới nhất; lịch sử bằng chứng vẫn giữ nguyên. Graphify và UI map chỉ xuất các cạnh hiện còn dùng được. Cùng control đã kiểm chứng ở các viewport của cùng màn trở thành `known_route`, chỉ là gợi ý điều hướng; chỉ tạo cạnh observed sau khi thực hiện và review ảnh thật. Nhánh bị từ chối do layout stale được thử lại tối đa một lần khi log chứng minh chưa gửi input. Thao tác `no_change` vẫn được đối chiếu ảnh và kết thúc review.

Lịch có miền giá trị ngày/tháng/năm rất lớn: bộ duyệt kiểm chứng mẫu cho từng kiểu điều hướng và ghi `sampled_repeat` cho giá trị lặp, kèm action đại diện. Các giá trị đó chưa được thử hết; không đồng nghĩa đã kiểm thử mọi ngày lịch. Danh sách screen/state/nhánh giữ riêng trong coverage và đồ thị. ViewPager/HorizontalScrollView dùng gesture ngang. Mở form để đọc UI là navigation; lưu/gửi form vẫn thuộc nhánh ghi dữ liệu bị chặn. Input chưa biết kết quả không tự phát lại khi resume.

Một nhánh mua hàng, ghi hồ sơ, quyền, đăng nhập hay UI không đủ semantics được ghi blocked; bộ duyệt tiếp tục các nhánh khác. Màn riêng tư chỉ cho phép thoát bằng Back; dashboard trống/chỉ số mặc định không tự coi là dữ liệu riêng tư. Quảng cáo chỉ được đóng/bỏ qua hoặc Back. Nếu ra app khác, ghi blocker và mở lại entry của app đích bằng intent MAIN/LAUNCHER đầy đủ, không thao tác app ngoài. Khi resume ở launcher ngoài app cũng tự mở lại entry. Các lần launch thật được ghi trong runtime `launches.jsonl`; không tạo cạnh UI giả. Màn loading được chờ theo loại màn (không theo pixel), chỉ thử Back nếu hết hai lần chờ mà còn bị kẹt. Tự động không thể chứng minh đã tìm mọi màn của APK tùy ý: canvas, trạng thái phụ thuộc tài khoản/server và vòng lặp nội dung có thể để lại nhánh chưa tới. `coverage.json` luôn nêu khoảng trống.

Khi chỉ nhận ra quảng cáo qua tên Activity của SDK, harness vẫn có thể chọn nút đóng có nhãn trực tiếp như `X`. Ảnh ở trạng thái chưa rà quyền riêng tư. Chỉ khi có kết quả rà ảnh công khai thì ảnh mới đủ điều kiện vào báo cáo. Những bước chỉ có bằng chứng Activity được lưu trong nhật ký khảo sát và loại khỏi các luồng `observed`.

Bản đồ đường đi cập nhật trong workspace:

- `runtime/navigation.json`: snapshot đầy đủ sau lượt khảo sát; frontier sống ở `runtime/frontier.json` để giữ qua retry/continue.
- `graphify-out/graph.json`: đồ thị có hướng chỉ gồm cạnh đã đối chiếu ảnh, gắn ID action và ảnh trước/sau; không xuất màn riêng tư.
- `graphify-out/graph.html`: tạo bởi graphify đang cài nếu có; log lỗi export nằm trong runtime logs, không bắt cài dependency mới.
- `.codex/android/ui-map.json`: selector cache theo quy cách skill android-cli, chỉ ghi selector đã dùng thành công, không chứa bounds/center. Cache không thay cho bằng chứng hiện tại.

Tra cứu đường đã quan sát bằng graphify:

```powershell
graphify path "Tập" "Chi tiết bài tập" --graph workspace/app-moi/graphify-out/graph.json --directed
```

Tên màn có thể trùng giữa các viewport; dùng ID node trong graph để chọn chính xác. Đường chỉ tồn tại khi đã quan sát đủ cạnh; không suy ra cạnh Back tự động. Android CLI được tìm trên PATH hoặc truyền `--android-cli`; dùng `--no-idle` với timeout 30 giây rồi fallback sang UIAutomator nếu lỗi/timeout. Giữ chẩn đoán CLI cạnh ảnh. Back không cần tọa độ và vẫn yêu cầu đúng app foreground. Khi không có CLI thì dùng XML ADB. Không tự cài/cập nhật CLI.

Bước quan sát dùng Codex `medium`, JPEG đã nén ≤1080; phân tích code và tổng hợp dùng `high`. Chỉ bỏ lượt gọi model khi **cả hash pixel ảnh, chữ ký UI và selector duy nhất** khớp một màn đã xem, không riêng tư, không phải loading/ads. Trên Windows, lấy vùng nội dung từ `mStable` mà Android vừa báo để đồng hồ/pin ở thanh hệ thống không làm cache trượt; không đoán vùng cắt. Thiếu hoặc mơ hồ về frame thì đòi hash toàn ảnh. Giữ nguyên PNG, JPEG đầy đủ; fingerprint không sửa ảnh. Nội dung app đổi vẫn cần quan sát mới. Ghi `review_mode` vào lịch sử để phân biệt cache và model. Ảnh trước chỉ gửi khi có thao tác cần đối chiếu. Không dùng cache để suy ra cạnh chưa đi.

Đối chiếu bộ APK cài đặt đầy đủ lúc đầu, kiểm tra marker mỗi 60 giây và khi guard gặp lỗi; foreground được kiểm tra ở mỗi guard. Nếu bounds đổi do animation nhưng nội dung toàn cây UI không đổi, tìm lại selector duy nhất trên layout mới và dùng bounds mới. Nội dung đổi/selector mơ hồ vẫn chặn trước input. Một input đã gửi nhưng chưa rõ kết quả không tự lặp. `logs/codex-*/timing.json` ghi thời gian, effort, dung lượng prompt/ảnh của các lượt mới.

Nếu Android trả `mCurrentFocus=null` trong lúc chuyển activity, harness đọc lại tối đa ba lần, cách nhau 0,5 giây, không gửi lại input. App khác hoặc cửa sổ không xác định vẫn bị chặn. Core `partial` có thể dẫn action đã review; bộ tổng hợp sẽ bổ sung đúng ảnh công khai trước/sau của action đó, không nâng trạng thái thành `observed`.

REA dùng một phiên MCP tuần tự trong mỗi stage `rea-deep`/`device-survey`, giữ JADX qua các truy vấn. Lỗi MCP/timeout không tự phát lại query; raw RPC và Evidence vẫn lưu dưới `logs/`. Báo cáo chỉ chọn các đường liên tục có thao tác và ảnh trước/sau thật; prompt tổng hợp dùng bản rút gọn, bộ bằng chứng đầy đủ vẫn giữ nguyên.

Adapter đọc cả Evidence cũ (`subject.digest.sha256`) và Evidence v2 của REA 7 (`subject.identity`), giữ kiểm tra hash APK và từ chối identity mâu thuẫn/không đầy đủ. Class/method/reference/package yêu cầu `detail=complete`; search lấy tối đa 32 tên ứng viên mỗi truy vấn và giữ thông tin phạm vi. Lập bản đồ dừng ngay khi gặp lỗi provider/configuration, thay vì dùng hết ngân sách cho cùng lỗi phiên bản. Prompt báo cáo chỉ gửi các truy vấn bản đồ được trích dẫn và đoạn mô tả màn có giới hạn; toàn bộ truy vấn, ảnh, graph và số ký tự bị lược vẫn được giữ để đối chiếu.

Đổi model riêng cho harness bằng `$env:ACH_CODEX_MODEL = 'gpt-6.2-sol'` trước lệnh chạy; không sửa cấu hình Codex chung. Khi chỉ định model, worker dùng `--ignore-user-config` để tránh nạp plugin/MCP không cần thiết; auth vẫn dùng `CODEX_HOME`, `.rules` và sandbox đọc giữ nguyên. Model/effort được ghi trong log. Khi CLI báo `Selected model is at capacity`, harness dừng retry wait, giữ ảnh/input đang chờ review và báo lỗi để `retry`/`resume`; không tự chọn model khác. Giới hạn mỗi lượt quan sát 90 giây, phân tích/tổng hợp 600 giây. Prompt đi qua file stdin, không ghi đồng bộ vào pipe có thể treo. Chỉ bỏ biến đếm thời gian/kcal không tương tác khi kiểm tra layout động; nội dung/nút khác đổi vẫn đòi ảnh mới, và fingerprint cache vẫn kiểm tra pixel thật.

Trong phiên Codex desktop có người điều phối, đặt `ACH_DESKTOP_BRIDGE=1` để chuyển yêu cầu sang phiên host thay cho CLI. Harness ghi `desktop-request.json` cùng hash prompt/schema/ảnh và chờ tối đa 600 giây cho `desktop-response.json` gắn đúng request/model; vẫn kiểm tra schema và bằng chứng như đường CLI. Log ghi provider `codex_desktop_host`. Chế độ này cần host đọc ảnh và trả lời từng yêu cầu; không phải fallback tự động hay một lệnh CLI tự chạy hết. Reviewer yêu cầu context riêng phải được host giao cho agent mới với đúng gói bằng chứng của vai trò đó.

Nếu UI tiếp tục đổi qua hai lần kiểm tra mới chưa gửi input trên cùng activity, ghi blocker cho nhóm control đó rồi giữ Back để đi nhánh khác; không phụ thuộc tên ID timer. Sau khi tự pause/ổn định màn, `continue-survey --note ...` mở lại các nhánh bị chặn vì UI động/lỗi công cụ trước input; không lặp input đã gửi. Nút điều hướng đã phân loại trong ảnh hiện tại có thể được kiểm tra bằng hình học chính xác khi quảng cáo đổi ở vùng khác: phải giữ nguyên Activity, control và vùng bấm không bị che. Control trùng selector chỉ được phân biệt bằng đúng capture hiện tại; tọa độ không trở thành selector để replay. Back không phụ thuộc selector/tọa độ của icon.

Các nhánh chức năng đã biết được ưu tiên trước lượt cuộn tiếp của danh sách lặp; phần cuộn chưa duyệt vẫn nằm trong frontier. Khi đã hết cách thoát quảng cáo và còn frontier, harness có thể xác minh lại APK rồi khởi động lại riêng package đích để đi tiếp. Không xóa dữ liệu hoặc coi khởi động lại là một cạnh UI đã quan sát; bản nháp chưa lưu có thể mất.

Android CLI chạy trong process tree riêng; luôn dọn cả JVM sau khi xong/timeout và chờ 1,5 giây trước fallback UIAutomator. Lỗi dump trước input được thử lại một lần trên ảnh mới. Lỗi từng REA query lưu thành record failed; nếu transport timeout thì không gửi thêm query trên kết nối đó và không tự phát lại query chưa rõ kết quả. Sai APK/hash/operation vẫn chặn stage.

Flow nghiệp vụ chỉ dùng action `executed` đã review và thực sự đổi trạng thái; `no_change` giữ trong audit. Sinh cả đường con 1–3 cạnh, tách đường quảng cáo/loading và dừng khi trở về màn trước. Flow `partial` giữ các bước chưa kiểm chứng; schema test dùng đúng contract của model.

Trước tap điều hướng, kiểm tra điểm chạm trong layout mới có bị control clickable khác phủ lên không (ví dụ nút cố định che hàng danh sách). Nếu có thì ghi blocker và tiếp tục nhánh cuộn/Back; code evidence không bỏ qua kiểm tra này. Container bao toàn bộ target không bị coi là nút che phủ. UI canvas không có node vẫn cần kiểm tra ảnh và selector riêng.

Nếu sáu cạnh gần nhất cứ quay giữa hai hoặc ba activity, có UI động đã bị chặn và màn hiện tại không còn nhánh mới ngoài Back, harness thử khởi động lại tiến trình app qua launcher một lần cho nhóm activity đó. Việc này giữ dữ liệu đã lưu nhưng bỏ trạng thái đang chạy trong RAM; ghi trong `launches.jsonl`, không tạo cạnh chuyển màn. Nếu vẫn mắc cùng vòng lặp, khảo sát dừng và báo cáo liệt kê các nhánh còn lại. Không tự chọn nút có thể lưu kết quả để thoát.

Lúc chờ loading, lưu cả ảnh trước/sau cùng action `wait` không gửi input. Chỉ nối cạnh đồ thị sau khi review hai ảnh; có thể dùng lại đường chờ đã quan sát với tối đa hai lần chờ mới. Cạnh này ghi nhận chuyển trạng thái trong khoảng chờ, không chứng minh nguyên nhân hay handler. Không dựng cạnh bằng việc ghép ảnh đại diện.

Với no-ads: cần profile riêng khớp SHA-256 APK/splits và các ad gate đã đọc code theo `apk-noads-builder`; không có bản vá chung áp được cho APK bất kỳ. Workflow hiện tại khảo sát đúng APK gốc, chưa tự build/cài no-ads. Bản thử ký lại thường không cập nhật được app chính thức; không tự gỡ app/xóa dữ liệu để thay. Nếu chọn no-ads cho phiên mới, cần tách APK gốc dùng cho REA/Monetization và APK thử dùng cho attestation/UI trước khi chạy.

Ảnh/cây UI được đưa tới dịch vụ Codex để phân tích trong phạm vi tác vụ này. Không dùng màn hình có bí mật hoặc dữ liệu cá nhân; raw captures và log có thể chứa nội dung thiết bị, lưu cục bộ trong workspace. Phân loại private bằng model không thay thế việc dùng dữ liệu thử.

Cache khi đọc ảnh thủ công và cache của ba reviewer gắn với model thực tế. Đổi model trong cấu hình rồi chạy lại bước tương ứng sẽ tạo kết quả mới. Khi bản nháp sai schema hoặc viện dẫn bằng chứng sai, `flow-proposal` và `synova-compose` cho model sửa một lượt. Lỗi kết nối hoặc thay đổi bằng chứng dừng bước đang chạy.

Đầu ra chính nằm trong workspace mới:

- `reports/analysis.html`, `docs/core-functions.md`, `docs/screen-flows.md`.
- `reports/interaction-map.md`: control đã thấy, purpose/effect và trạng thái thao tác.
- `reports/coverage.json`: ảnh, cạnh đã review, nhánh chưa tới được và lý do dừng; không giả phần trăm hoàn tất.
- `reports/evidence-index.json`: chỉ mục hash và đường dẫn bằng chứng.
- `analysis/deep.json`, `analysis/runtime.json`, `analysis/fresh-bundle.json`, `analysis/fresh-analysis.json`: bằng chứng và nội dung có cấu trúc.
- `analysis/assets.json`, `reports/assets.md`: danh mục entry theo APK/split, loại file, kích thước, SHA-256, đường dẫn bản trích xuất và trạng thái đọc dữ liệu. File thật nằm trong `assets/<attempt>/`, đặt tên theo hash để tránh ghi đè khi split có cùng tên entry; tên gốc vẫn giữ trong danh mục. Không dùng tên trong ZIP làm đường dẫn ghi file.

Trích xuất assets chạy song song với REA, không gọi model hay điều khiển điện thoại. Giữ nguyên ảnh, font, media, XML/resource, dữ liệu và các file phụ; bỏ DEX, native library, metadata code và chữ ký. JSON/CSV được đọc cấu trúc/số mục; SQLite đọc schema và số hàng của tối đa 32 bảng thường ở chế độ read-only, có timeout. Dữ liệu gốc giữ cục bộ; prompt tổng hợp chỉ nhận số lượng và mẫu cấu trúc có giới hạn, không nhận giá trị dữ liệu gốc. File mã hóa (`.enc`) và định dạng chưa hỗ trợ giữ nguyên bytes, không coi là đã giải mã. Chưa ánh xạ asset vào màn hình, chưa kéo dữ liệu riêng trên thiết bị hoặc tải dữ liệu server.

Apktool chạy `d --no-src --no-assets` riêng từng APK, dùng Java đã cấu hình và framework cache nằm trong workspace. Chỉ giữ manifest và XML trong `res/` của kết quả giải mã; bản `original/AndroidManifest.xml` nhị phân không bị tính nhầm thành XML văn bản. XML mới nằm trong `assets/decoded-<attempt>/<số>-<APK>/`, giữ cấu trúc thư mục để mở layout/strings/styles thuận tiện. `analysis/assets.json` schema 2 có cả `entries` nguyên bản và `decoded` dẫn về entry XML hoặc `resources.arsc` gốc bằng ID; mỗi file và log đều có hash. `reports/assets.md` đặt bảng XML đọc được ở đầu, kèm link và cảnh báo theo APK.

Mỗi lần decode có giới hạn 600 giây, dọn process tree cả khi thành công, lỗi hoặc bị hủy. JAR/input thay đổi, thiếu manifest đọc được hoặc Apktool exit khác 0 làm worker thất bại, không công bố danh mục mới. XML khác bị lỗi parse và cảnh báo tài nguyên được ghi `partial`, không coi là giải mã hoàn chỉnh. Giải mã riêng base/split không bảo đảm mọi tham chiếu chéo đã được giải quyết; không ghép APK giả hoặc tự xóa cảnh báo. XML khôi phục không được coi là source giống từng byte, và chưa kiểm chứng khả năng build lại.

Giới hạn bảo vệ: 100.000 entry, 512 MiB/file, 2 GiB giải nén; JSON/CSV tối đa 16 MiB khi đọc cấu trúc. File bị bỏ qua có lý do; danh mục ghi phạm vi chưa hoàn tất. ZIP lỗi/hash APK sai làm stage thất bại; lỗi đọc cấu trúc một file chỉ đánh dấu file đó. Khi resume, danh mục có sẵn phải khớp bộ APK, báo cáo danh mục và hash các file đã trích xuất. Compose/export kiểm tra lại bằng chứng trước khi xuất báo cáo.

Với workspace cũ, bổ sung assets mà không chạy lại REA hoặc khảo sát máy:

```powershell
& $achPython -m ach extract-assets workspace/app-moi --apktool-jar 'D:\Tools\apktool\apktool.jar'
```

Lệnh giữ nguyên workflow và báo cáo Synova cũ; lần compose/export tiếp theo sẽ đưa danh mục vào hồ sơ và evidence index. Danh mục raw cũ chưa gắn với stage hoàn tất được sao lưu rồi bổ sung XML, dùng lại file nguyên bản; nếu đã gắn với kết quả hoàn tất thì phải retry stage tạo danh mục trước, không thay hash ngầm. Danh mục đã giải mã được dùng lại sau khi kiểm tra hash, không gọi Apktool lần nữa. Workspace tạo mới tự chạy phần này trong `rea-deep`, không cần lệnh riêng.

## Kiểm tra data model

Khi khảo sát bản thử gỡ quảng cáo, thêm `--runtime-apk C:\path\app-noads-test.apk` vào `analyze-apk`. Bộ `--apk` gốc vẫn dùng cho REA và assets; harness đóng băng riêng APK thử, yêu cầu cùng package/versionCode và đối chiếu hash APK đã cài với bản thử. App đang cài khác hash sẽ bị chặn; harness không tự gỡ app hoặc xóa dữ liệu để thay chữ ký.

Đã tái dùng danh mục assets/base/splits và cấu trúc JSON/SQLite; không trích lại nội dung. `data-model` dùng một phiên REA MCP riêng, phân trang class theo namespace từ manifest (có thể khác application ID), loại namespace SDK, bỏ UI binding và tìm cả package `.db`, `.database`, `.network`, `.api` có tên class bị rút gọn. Tham chiếu API lưu trữ giúp tìm call site, không dùng tên class để chứng minh cơ chế lưu.

Ngân sách kiểm tra riêng: 18 query model/DTO, 24 storage, 32 network, ngoài discovery có giới hạn 8 trang × 512 class mỗi namespace. Mỗi lớp có thể còn phương thức chưa đọc; báo cáo ghi số ứng viên và giới hạn. Lượt REA thành công được checkpoint để tiếp tục; APK, nguồn hoặc raw evidence đổi sẽ bị chặn. Không dùng Codex để tự đoán schema ở bước này.

Đầu ra `analysis/data-model.json` và `reports/data-model.md` gồm trường/kiểu khai báo, literal keys/storage API/DDL đã đọc, URL hoặc HTTP annotation có bằng chứng, metadata dữ liệu đóng gói và E IDs trỏ raw REA. Không xuất giá trị mặc định, token, credentials hoặc nội dung JSON/DB; URL bỏ userinfo/query/fragment. URL literal chưa phải endpoint đã xác minh; receiver/call site, nullability, đơn vị, serialized key, SQL động và nội dung mã hóa có thể vẫn unknown. Chưa khảo sát data nằm riêng trong code DEX của split.

Trong `remote_endpoints`, bản ghi `kind=traced_api` gắn route với đúng interface, method và DEX descriptor của overload. Harness dùng dexlib2 trong JAR REA/JADX và đối chiếu các method liên quan qua REA. Nó lần qua builder, Kotlin lazy, hằng chuỗi, getter cấu hình và một số bảng chuyển enum do R8 tạo. Với `getString(id)`, nó tra tài nguyên XML đã giải mã. `parameter_keys` chứa tên khóa đọc được ở annotation, `Map.put`, các cặp Kotlin hoặc hàm trung gian. `dex_sites` ghi method và offset theo đơn vị mã DEX. Nhiều client hoặc nhiều cấu hình có thể cho các host khác nhau. Khi chưa phân giải được một host duy nhất, `base_url` là `null`. Host nhận từ server và khóa Map sinh lúc chạy cần bằng chứng runtime. APK cũ có thể chạy lại bằng `analyze-data --refresh` theo quy tắc duyệt hiện có.

Với workspace cũ chưa duyệt:

```powershell
& $achPython -m ach analyze-data workspace/app-moi
& $achPython -m ach analyze-evidence workspace/app-moi
& $achPython -m ach resume workspace/app-moi
```

`analyze-data --refresh` lưu bản data report cũ rồi chọn lại từ cache và bằng chứng mới. Khi data model thay đổi, harness giữ kết quả khảo sát màn hình, cập nhật hash của stage `data-model` rồi đặt các stage dùng dữ liệu đó về PENDING. `analyze-evidence` cũng ghi hash của toàn bộ output vào stage tương ứng. Lệnh `resume` tiếp tục từ stage còn thiếu. Workspace cũ thiếu một trong hai stage vẫn dùng được hai lệnh này. Một báo cáo đã duyệt cần workspace mới khi thay đổi phạm vi.

Nếu REA bị timeout hoặc bạn bấm Ctrl+C trong khi làm mới dữ liệu, chạy lại `ach analyze-data <project> --refresh`. Harness đọc checkpoint đã ghi thành công và giữ kết quả `device-survey`.

Với APK bị R8 đổi tên, harness theo tham chiếu API hoặc constructor Room tới các class ở root và `defpackage`. Với constructor nhận kiểu cha hoặc có thêm tham số phân nhánh kiểu `int`, harness kiểm tra tham chiếu ngược về method tạo delegate. Method dùng chung giữa app và thư viện có ghi chú về quyền sở hữu dữ liệu. Khi truy vấn thành công nhưng chưa tìm thấy lớp phù hợp, báo cáo ghi rõ giới hạn và các nguồn đóng gói đã xác định. Synova nhận `DATA_MODEL` và kiểm tra hash lúc export. Bước bàn giao sang Spec Kit dùng SHA-256 trong chỉ mục Synova để kiểm tra data model.

## Chọn tài nguyên và ba agent độc lập

`reports/asset-selection.md` là điểm bắt đầu khi muốn lấy tài nguyên để dựng lại app. Danh mục tập trung vào các layout ứng viên của app và lần theo resource reference tới ảnh, font, style, string... qua cả base/splits. `res/values` được xét theo từng resource, không kéo toàn bộ `styles.xml` vào một màn. Giữ các biến thể ngôn ngữ/mật độ; SDK/library chỉ là nhãn gợi ý từ tên/namespace, không phải kết luận sở hữu hoặc hướng dẫn xóa. `analysis/asset-selection.json` giữ đồ thị đầy đủ, hash catalog, nguồn và tham chiếu chưa giải quyết. Chưa xác nhận layout nào tương ứng màn đã quan sát nếu không có bằng chứng nối code/runtime.

Ba agent dùng ba phiên `codex exec --ephemeral`, mỗi phiên có thư mục làm việc tạm ngoài repo, input/output/log riêng; không resume hội thoại khác. Bỏ session/pipe của chat cha trong môi trường tiến trình con, không đọc cấu hình user, không nạp project instructions, tắt shell/apps/plugins/browser/computer-use và agent lồng nhau cho bước reviewer. Giữ execution-policy rules. Đây là tách context công việc, không phải ba máy ảo: vẫn dùng chung máy, đăng nhập và cache Codex. Không sửa cấu hình Codex chung; `ACH_CODEX_MODEL` vẫn chỉ chọn model cho các lệnh harness.

Agent code nhận phương thức/class đã lấy từ REA; agent UI nhận mô tả màn công khai và thao tác đã review, không nhận ảnh/private captures; agent assets nhận đồ thị resource và cấu trúc dữ liệu, không nhận bytes media hoặc giá trị dữ liệu gốc. Prompt có giới hạn, ghi rõ phần lược bỏ. Mỗi nhận xét phải dẫn ID trong context của chính agent. Kết quả từng agent lưu/hash riêng; một agent lỗi không công bố aggregate thành công, nhưng giữ cache của các agent đã xong. Khi hủy/timeout, dọn cây tiến trình của worker. Báo cáo tổng hợp chỉ dùng nhận xét làm tham khảo, vẫn kiểm chứng primary evidence như trước.

Với bộ bằng chứng đã có, chạy ba agent mà không điều khiển máy:

```powershell
$env:ACH_CODEX_MODEL = 'gpt-6.2-sol'
& $achPython -m ach analyze-evidence workspace/app-moi
```

Đầu ra thêm: `analysis/agents.json`, `reports/agent-analysis.md`, `analysis/asset-selection.json`, `reports/asset-selection.md`. Dùng lại aggregate nếu bằng chứng không đổi. Khi bằng chứng thay đổi, lệnh lưu bản cũ rồi tạo snapshot mới; chỉ chạy lại những context thay đổi và đặt báo cáo tổng hợp chưa duyệt về PENDING. Báo cáo đã duyệt phải dùng workspace mới khi đổi phạm vi. Lệnh này không tự xuất lại `analysis.html`; tiếp tục compose/export bằng workflow sau khi kiểm tra kết quả.

Bước tổng hợp nhận toàn bộ nhận xét và khoảng trống của cả ba agent. Nếu tổng prompt vượt giới hạn 250 KB, harness báo lỗi để thu gọn bằng chứng, không âm thầm bỏ kết luận của agent.

Khi runtime bị chặn nhưng đã attest được app, pipeline có thể xuất báo cáo một phần, kể cả chưa có ảnh công khai hoặc chưa đủ bằng chứng để đề xuất core. File trống về chức năng phải nói rõ thiếu bằng chứng; `WAITING_APPROVAL` chỉ xác nhận artifact đã được tạo, không khẳng định đã khảo sát đủ app.

Đổi máy bằng `continue-survey <project> --serial <serial-moi> --note "Ly do doi may"`. Harness đối chiếu lại toàn bộ APK/splits trước khi chuyển session, giữ attestation và ảnh của máy trước; không coi dữ liệu ứng dụng giữa hai máy là liên tục. Nếu máy mới chưa có package thì cài bộ APK đã đóng băng, không ghi đè package có sẵn. Prompt tổng hợp chỉ gửi các khai báo entry MAIN, kèm số component lược khỏi prompt và đường dẫn báo cáo đầy đủ.

Sau khi tự xử lý màn hệ thống/đăng nhập hoặc mở màn tiếp theo trên điện thoại, tiếp tục bản **chưa duyệt**:

```powershell
& $achPython -m ach continue-survey workspace/app-moi --note "Da xu ly man he thong, app dang mo tai Home"
```

Nếu cần báo cáo phần đã khảo sát khi thiết bị/nhánh bị chặn, chạy `finish-survey <project> --note "Ly do chua khao sat tiep"`. Lệnh dùng checkpoint đã lưu, không gọi ADB/REA hay gửi thêm input; tạo lại đồ thị và chạy compose/export. Báo cáo giữ `complete=false`, các nhánh còn lại và lý do dừng, rồi chờ duyệt. Có thể dùng `continue-survey` để mở rộng bản chưa duyệt sau đó; không cần phân tích lại APK từ đầu.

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
- `ach/navigation.py`: frontier, Back theo stack, đường đi có bằng chứng và export graphify/UI map.
- `ach/code_map.py`: kiểm tra trích dẫn bản đồ code và định danh nhóm item/biến thể để khảo sát đại diện.
- `ach/rea_session.py`: phiên REA MCP dùng chung cho từng stage.
- `ach/compress_shot.ps1`: tái dùng helper nén đã pin và tính fingerprint vùng app; đóng gói cùng Python package.
- `ach/process.py`, `ach/process_gate.py`: quản lý cây process và Windows Job Object.
- `workflows/`: demo chạy thật bằng Python và template Android chưa nối tool.
- `tests/test_engine.py`: trạng thái, approval, hash, retry, timeout, lock và validation.

## Phương án ảnh chụp thủ công và duyệt luồng

Khi app nhiều quảng cáo, dùng `--screenshots` để thay bước điều khiển điện thoại bằng ảnh PNG/JPG bạn tự chụp. APK vẫn là đầu vào cho REA, assets, XML và data-model; chế độ này không cần ADB, Android CLI hoặc thiết bị kết nối. Không kết hợp với `--serial`, `--adb`, `--android-cli` hay `--runtime-apk`. Tạo workspace mới để giữ nguyên báo cáo cũ.

```powershell
$env:ACH_CODEX_MODEL = 'gpt-6.1-sol'
& $achPython -m ach analyze-apk workspace/emoji-manual-01 `
  --apk workspace/emoji-battery-icon-1.1.10-oppo-20261202/reference/apks `
  --screenshots D:/Screenshots/emoji `
  --synova-root D:/Tools/synova-kit/synova-kit
```

Hãy đặt các ảnh cần phân tích trong thư mục đầu vào. Mặc định chỉ đọc PNG/JPG ở ngay thư mục đó, không quét thư mục con. Có thể thêm `screenshots.json` để chọn ảnh, ghi chú và loại ảnh riêng tư **trước khi gửi model**:

```json
{
  "screens": [
    {"file": "01-home.png", "name": "Trang chủ", "note": "Đang ở tab Home"},
    {"file": "02-search.jpg", "name": "Tìm kiếm"},
    {"file": "03-account.png", "private": true}
  ]
}
```

Tên và thứ tự ảnh chỉ là gợi ý, không tự tạo cạnh điều hướng. Harness giữ bản gốc và hash, tạo JPEG cạnh dài tối đa 1080/quality 80, đọc từng ảnh rồi **tự đề xuất** các kết nối `F001…` với thao tác dự kiến, độ tin cậy và lý do. Sau đó dừng `WAITING_APPROVAL` ở stage `flow-proposal`; chưa chạy ba reviewer hoặc tổng hợp core functions.

Prompt v2 gọn là mặc định khi đọc ảnh. Ở chế độ ảnh thủ công, harness ghi nhận các nút nhìn thấy, rồi suy ra luồng theo từng nhóm tối đa 16 ảnh nguồn với danh sách tên của toàn bộ màn đích. Sau khi ghép các nhóm, harness đối chiếu chiều về còn thiếu. Ví dụ, màn thư viện có mục “Atlas”, màn chi tiết mang tên “Atlas” có nút “Quay lại” và đã có đề xuất mở chi tiết từ thư viện. Khi đó bản duyệt có thể đề xuất thêm chiều về và ghi rõ hai dấu hiệu đã dùng. Nếu có nhiều màn gọi khác tên cùng thỏa các điều kiện, bước đối chiếu để ngỏ đích của nút. Bạn vẫn duyệt các đề xuất trước khi chúng xuất hiện trong báo cáo.

Mở `reviews/flow-proposal.html` để xem ảnh cùng các luồng suy đoán, hoặc `reviews/flow-proposal.md` để xem Mermaid và bảng từng mũi tên. JSON có cấu trúc ở `analysis/flow-proposal.json`. Muốn sửa/bỏ mũi tên, sao chép JSON ra file khác, giữ `source_sha256` để gắn đúng bộ ảnh, sửa `flows` rồi áp dụng:

```powershell
Copy-Item workspace/emoji-manual-01/analysis/flow-proposal.json workspace/emoji-manual-01/reviews/flows-edited.json
# Sửa flows-edited.json: sửa from/to/action, hoặc bỏ một dòng trong flows.
& $achPython -m ach revise-flows workspace/emoji-manual-01 `
  --file workspace/emoji-manual-01/reviews/flows-edited.json --note 'Sửa các mũi tên theo app thật'
& $achPython -m ach approve workspace/emoji-manual-01 flow-proposal --note 'Đã duyệt sơ đồ luồng'
& $achPython -m ach resume workspace/emoji-manual-01
```

Nếu cần model đề xuất lại, dùng `reject ... flow-proposal --note ...`, sau đó `retry ... flow-proposal --note ...` và `resume`; ghi chú lần retry được đưa vào bước đề xuất. Không sửa trực tiếp ba output đang chờ duyệt: hash sẽ không còn khớp. `revise-flows` lưu bản trước trong `logs/flow-revision-*`, cập nhật hash và vẫn chờ duyệt; nó không tự approve. Sau khi duyệt, chỉ các mũi tên trong bản đã duyệt được đưa vào báo cáo cuối.

Các file proposal là snapshot lúc đề xuất; quyết định duyệt xem bằng `status`. Nhãn luồng đã duyệt nằm trong báo cáo cuối, không sửa ngược snapshot để đổi nhãn.

Ba reviewer code/UI/assets và renderer Synova tiếp tục như workflow thường. Kết quả vẫn là `reports/analysis.html`, `docs/core-functions.md`, `docs/screen-flows.md`, coverage và evidence index. Luồng được gắn nhãn **suy đoán đã được người dùng duyệt, chưa chạy thử trên thiết bị**; không có attestation cài đặt hoặc action giả. Ảnh có thể khác phiên bản APK, nguồn dữ liệu/lưu cấu hình vẫn phải có bằng chứng code riêng. Không có đủ ảnh để nối luồng thì để trống thay vì bịa.

Ảnh công khai được gửi tới Codex/OpenAI qua công cụ đã cấu hình. Ảnh `private: true` không được chuẩn hóa, gửi hoặc nhúng; bản gốc vẫn lưu cục bộ trong workspace. Hãy loại/che dữ liệu riêng trước khi nhập: model không thể phát hiện dữ liệu riêng trước lần gửi đầu tiên. Giới hạn đầu vào: 1–200 ảnh, mỗi ảnh tối đa 32 MB/40 megapixel, cả bộ tối đa 250 MB; HTML cuối vẫn phải dưới 15 MB. Khi cần thêm ảnh sau khi đã đóng băng đầu vào, tạo workspace mới.

## Lộ trình tiếp theo

1. Mở rộng độ bao phủ handler/model dữ liệu ngoài ngân sách khảo sát mặc định; hiện đã có REA class/method/reference và đối chiếu runtime base/split.
2. Duyệt core function và các khoảng trống code/runtime trước khi chuyển báo cáo thành đặc tả.
3. Nối các bước implement/review từng feature và Gradle sau khi chốt đặc tả trong Spec Kit.
4. Kiểm thử toàn tuyến APK đầu vào → APK build + báo cáo, bao gồm gián đoạn thực tế.

Chưa triển khai dashboard hoặc tự chấm độ giống UI clone với app mẫu. Đã có ba agent phân tích bằng chứng song song; khảo sát thiết bị vẫn chỉ có một luồng điều khiển. Fingerprint chỉ kiểm tra ảnh vùng app không đổi để dùng lại phân loại. Đã có test process cháu sống sau exit 0, lỗi cleanup, Ctrl+C mô phỏng, source Git qua nhiều feature và CLI end-to-end. Chưa kiểm thử mất điện, Ctrl+C từ terminal thật, POSIX và clone app thực tế.
