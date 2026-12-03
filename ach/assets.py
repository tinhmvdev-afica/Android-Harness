"""Offline inventory and bounded extraction of packaged APK resources (never executes them)."""
from collections import Counter
from contextlib import closing
import csv
import hashlib
import html
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import tempfile
import time
from urllib.parse import quote
import uuid
import zipfile

from .asset_selection import publish_selection
from .engine import HarnessError, digest, inside, now


MAX_FILES = 100_000
MAX_FILE_BYTES = 512 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
MAX_PARSE_BYTES = 16 * 1024 * 1024
CATALOG = "analysis/assets.json"
REPORT = "reports/assets.md"
LIMITS = [
    "Chỉ tài nguyên đóng gói trong bộ APK gốc; không thu dữ liệu trên máy hay tải từ server.",
    "Không trích DEX, thư viện native và chữ ký; không thực thi file hoặc truy cập URL tìm thấy.",
    "XML nhị phân, resources.arsc, dữ liệu mã hóa/nén riêng được giữ nguyên, chưa giải mã.",
    "Loại file được nhận diện bằng header/phần mở rộng; chưa xác minh file thuộc màn hay chức năng nào.",
    "Giới hạn: 100.000 entry, 512 MiB/file, 2 GiB giải nén; JSON/CSV chỉ đọc cấu trúc tối đa 16 MiB.",
]


def inputs(root, config):
    items = config.get("inputs", [])
    if not items or sum(i.get("base") is True for i in items) != 1:
        raise HarnessError("Asset extraction requires exactly one base APK and its frozen split set")
    seen = set()
    for item in items:
        path = inside(root, item["path"])
        if str(path).casefold() in seen or digest(path) != item["sha256"]:
            raise HarnessError("Frozen asset input changed or duplicated: " + item["path"])
        seen.add(str(path).casefold())
        if item["base"] and digest(root / "reference/original.apk") != item["sha256"]:
            raise HarnessError("Asset base APK differs from REA input")
    return [{k: i[k] for k in ("path", "sha256", "base")} for i in items]


def kind(name, head=b""):
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in {".dex", ".so", ".kotlin_module", ".prof", ".profm"}:
        return "code"
    if name.upper().startswith("META-INF/"):
        return "signature"
    if head.startswith(b"SQLite format 3\x00") or suffix in {".db", ".sqlite", ".sqlite3"}:
        return "sqlite"
    if suffix in {".enc", ".encrypted"}:
        return "opaque_data"
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".svg", ".avif"} or head.startswith((b"\x89PNG", b"\xff\xd8", b"GIF8")) or head[8:12] == b"WEBP":
        return "image"
    if suffix in {".ttf", ".otf", ".woff", ".woff2", ".ttc"}:
        return "font"
    if suffix in {".mp3", ".wav", ".ogg", ".aac", ".m4a", ".flac", ".opus"}:
        return "audio"
    if suffix in {".mp4", ".webm", ".mkv", ".3gp", ".mov"}:
        return "video"
    if suffix == ".json" or head.lstrip().startswith((b"{", b"[")):
        return "json"
    if suffix in {".csv", ".tsv"}:
        return "csv"
    if suffix == ".arsc" or (suffix == ".xml" and head.startswith(b"\x03\x00\x08\x00")):
        return "compiled_resource"
    if suffix == ".xml":
        return "xml"
    if suffix in {".txt", ".html", ".htm", ".js", ".css", ".properties"}:
        return "text"
    return "other"


def inspect_data(path, category, name, cancel):
    """Only structure/counts leave this function; original values stay in local files."""
    if category == "opaque_data":
        return {"status": "not_decoded", "reason": "Encrypted/opaque suffix; original bytes retained"}
    if category not in {"json", "csv", "sqlite"}:
        return {"status": "raw_only"}
    try:
        if category == "sqlite":
            deadline = time.monotonic() + 3
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                db.set_progress_handler(lambda: int(time.monotonic() > deadline or bool(cancel and cancel.is_set())), 1000)
                names = db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' AND sql NOT LIKE 'CREATE VIRTUAL TABLE%' ORDER BY name LIMIT 33").fetchall()
                tables = []
                for (table,) in names[:32]:
                    quoted = '"' + table.replace('"', '""') + '"'
                    columns = db.execute("PRAGMA table_info(" + quoted + ")").fetchall()
                    tables.append({"name": table, "columns": [{"name": c[1], "type": c[2]} for c in columns[:64]],
                                   "omitted_columns": max(0, len(columns) - 64),
                                   "rows": db.execute("SELECT count(*) FROM " + quoted).fetchone()[0]})
                return {"status": "structure_only", "tables": tables, "more_tables": len(names) > 32,
                        "scope": "Ordinary tables only; views/virtual tables and row values not inspected"}
        if path.stat().st_size > MAX_PARSE_BYTES:
            return {"status": "not_parsed", "reason": "Structure inspection size limit; full file extracted"}
        if category == "json":
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            summary = {"status": "structure_only", "type": type(value).__name__}
            if isinstance(value, dict):
                summary.update(keys=list(value)[:32], omitted_keys=max(0, len(value) - 32),
                               array_lengths={k: len(v) for k, v in list(value.items())[:32] if isinstance(v, list)})
                if {"v", "fr", "layers"} <= value.keys():
                    summary["format_hint"] = "lottie"
            elif isinstance(value, list):
                summary.update(items=len(value), sample_item_keys=sorted({k for v in value[:16] if isinstance(v, dict) for k in v})[:32],
                               sampled_items=min(16, len(value)))
            return summary
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, delimiter="\t" if name.lower().endswith(".tsv") else ",")
            header = next(reader, [])
            rows = 0
            for _ in reader:
                rows += 1
                if rows >= 100_000 or (cancel and cancel.is_set()):
                    return {"status": "structure_only", "columns": header[:64], "rows_at_least": rows, "complete": False}
            return {"status": "structure_only", "columns": header[:64], "omitted_columns": max(0, len(header) - 64), "rows": rows, "complete": True}
    except (ValueError, UnicodeError, sqlite3.Error, csv.Error, RecursionError) as exc:
        return {"status": "not_parsed", "reason": type(exc).__name__ + "; original bytes retained"}


def markdown(catalog):
    def cell(value):
        return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")
    summary = catalog["summary"]
    lines = ["# Assets và dữ liệu đóng gói trong APK", "", f"{summary['extracted']} entry trích xuất từ {len(catalog['inputs'])} APK; {summary['unique_files']} file lưu riêng (gộp nội dung trùng cùng phần mở rộng).", "",
             *["- " + line for line in catalog["limits"]], "", "Danh mục máy đọc: `../analysis/assets.json`. Không đồng nghĩa đã xác minh cách app sử dụng từng file.", ""]
    if catalog.get("xml_decoding"):
        lines += ["## XML đã giải mã", "", "Apktool " + catalog["xml_decoding"]["version"] + "; giải mã riêng từng APK, chưa bảo đảm đã giải quyết mọi tham chiếu giữa các split.", "",
                  "| APK | XML đọc được | Cảnh báo | Log |", "|---|---:|---:|---|"]
        for run in catalog["xml_decoding"]["runs"]:
            lines.append(f"| {cell(PurePosixPath(run['apk']).name)} | {run['parsed_xml']} | {run['warnings']} | [Log](../{quote(run['log'], safe='/')}) |")
        lines += ["", "| APK | File XML | Nguồn trong APK | Trạng thái | XML văn bản |", "|---|---|---|---|---|"]
        for item in catalog["decoded"]:
            lines.append("| " + " | ".join(cell(x) for x in (PurePosixPath(item["apk"]).name, item["member"], item["source_member"], item["inspection"]["status"])) + f" | [Mở XML](../{quote(item['path'], safe='/')}) |")
        lines += ["", "## File nguyên bản", ""]
    lines += [
             "| APK | Entry gốc | Loại | Bytes | Trạng thái | File trích xuất |", "|---|---|---|---:|---|---|"]
    for item in catalog["entries"]:
        target = "[Mở file](../" + quote(item["path"], safe="/") + ")" if item.get("path") else ""
        state = item.get("inspection", {}).get("status", item["status"])
        lines.append("| " + " | ".join(cell(x) for x in (PurePosixPath(item["apk"]).name, item["member"], item["kind"], item["bytes"], state)) + " | " + target + " |")
    return "\n".join(lines) + "\n"


def validate_catalog(root, config, *, require_decoded=True):
    catalog = json.loads(inside(root, CATALOG).read_text(encoding="utf-8"))
    if catalog.get("schema_version") not in {1, 2} or catalog.get("inputs") != inputs(root, config):
        raise HarnessError("Asset catalog does not match frozen APK set")
    decoding = catalog.get("xml_decoding")
    if require_decoded and config.get("apktool") and not decoding:
        raise HarnessError("XML decoding missing from asset catalog")
    if catalog["schema_version"] == 2:
        if not decoding or [r["apk"] for r in decoding["runs"]] != [i["path"] for i in catalog["inputs"]]:
            raise HarnessError("Decoded XML does not cover the frozen APK set")
        if config.get("apktool") and decoding["tool"] != config["apktool"]:
            raise HarnessError("Asset catalog uses a different Apktool configuration")
    checked = set()
    for item in [catalog["report"], *[e for e in catalog["entries"] if e["status"] == "extracted"],
                 *catalog.get("decoded", []), *(decoding or {}).get("artifacts", [])]:
        pair = item["path"], item["sha256"]
        if pair not in checked:
            if digest(inside(root, item["path"])) != item["sha256"]:
                raise HarnessError("Asset evidence changed: " + item["path"])
            checked.add(pair)
    return catalog


def publish(root, catalog):
    report, path = inside(root, REPORT), inside(root, CATALOG)
    report.parent.mkdir(exist_ok=True)
    path.parent.mkdir(exist_ok=True)
    report_temp, temp = report.with_suffix(".md.tmp"), path.with_suffix(".json.tmp")
    report_temp.write_text(markdown(catalog), encoding="utf-8")
    catalog["report"] = {"path": REPORT, "sha256": digest(report_temp)}
    temp.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    previous = report.with_suffix(".md.prev-" + uuid.uuid4().hex)
    if report.exists():
        report.rename(previous)
    try:
        report_temp.replace(report)
        temp.replace(path)
    except BaseException:
        if previous.exists():
            previous.replace(report)
        raise
    if previous.exists():
        previous.unlink()


def extract_assets(root, config, cancel=None):
    if inside(root, CATALOG).exists():
        catalog = validate_catalog(root, config, require_decoded=False)
        if config.get("apktool") and not catalog.get("xml_decoding"):
            from .apktool import decode
            catalog = decode(root, config, catalog, cancel)
            publish(root, catalog)
        publish_selection(root, catalog)
        return catalog
    sources = inputs(root, config)
    store = inside(root, "assets")
    store.mkdir(exist_ok=True)
    run_id = uuid.uuid4().hex
    folder = inside(root, "assets/" + run_id)
    log = inside(root, "logs/assets-" + run_id + ".log")
    log.parent.mkdir(exist_ok=True)
    started = time.monotonic()
    log.write_text(now() + " extraction started\n", encoding="utf-8")
    print("Assets: extracting packaged resources", flush=True)
    entries, total, extracted_bytes, unique, member_count = [], 0, 0, set(), 0
    try:
        # Store under generated names; archive paths never become filesystem destinations.
        with tempfile.TemporaryDirectory(prefix=".extract-", dir=store) as temporary:
            staged = Path(temporary) / "files"
            staged.mkdir()
            for source in sources:
                with zipfile.ZipFile(inside(root, source["path"])) as archive:
                    member_count += len(archive.infolist())
                    if member_count > MAX_FILES:
                        raise HarnessError("APK entry count exceeds asset inventory limit")
                    for ordinal, member in enumerate(archive.infolist()):
                        if cancel and cancel.is_set():
                            raise HarnessError("Asset extraction cancelled")
                        if member.is_dir():
                            continue
                        name = member.filename
                        category = kind(name)
                        item = {"id": f"AS{len(entries)+1:06}", "apk": source["path"], "member": name, "ordinal": ordinal,
                                "bytes": member.file_size, "compressed_bytes": member.compress_size, "kind": category, "status": "excluded"}
                        entries.append(item)
                        if category in {"code", "signature"}:
                            item["reason"] = "Outside packaged resource scope"
                            continue
                        unsafe = ("\\" in name or name.startswith("/") or ".." in PurePosixPath(name).parts or ":" in name or "\x00" in name)
                        if unsafe or stat.S_ISLNK(member.external_attr >> 16) or member.flag_bits & 1:
                            item.update(status="skipped", reason="Unsafe path, symlink or ZIP encryption")
                            continue
                        if member.file_size > MAX_FILE_BYTES or total + member.file_size > MAX_TOTAL_BYTES:
                            item.update(status="skipped", reason="Extraction size limit")
                            continue
                        total += member.file_size
                        temporary_file = staged / "current.part"
                        checksum, size, head = hashlib.sha256(), 0, b""
                        with archive.open(member) as stream, temporary_file.open("xb") as output:
                            while chunk := stream.read(1024 * 1024):
                                if cancel and cancel.is_set():
                                    raise HarnessError("Asset extraction cancelled")
                                size += len(chunk)
                                if size > member.file_size:
                                    raise HarnessError("APK member exceeds declared size")
                                if not head:
                                    head = chunk[:128]
                                checksum.update(chunk)
                                output.write(chunk)
                        if size != member.file_size:
                            raise HarnessError("Truncated APK resource")
                        hashed = checksum.hexdigest()
                        suffix = PurePosixPath(name).suffix.lower()
                        suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) else ".bin"
                        filename = hashed + suffix
                        path = staged / filename
                        if path.exists():
                            temporary_file.unlink()
                        else:
                            temporary_file.rename(path)
                        category = kind(name, head)
                        inspection = inspect_data(path, category, name, cancel)
                        if inspection.get("format_hint") == "lottie":
                            category = "animation"
                        item.update(status="extracted", kind=category, path=f"assets/{run_id}/{filename}", sha256=hashed, inspection=inspection)
                        unique.add(filename)
                        extracted_bytes += size
            if inputs(root, config) != sources:
                raise HarnessError("APK set changed during asset extraction")
            if cancel and cancel.is_set():
                raise HarnessError("Asset extraction cancelled")
            summary = {"entries": len(entries), "extracted": sum(e["status"] == "extracted" for e in entries),
                       "skipped": sum(e["status"] == "skipped" for e in entries), "excluded": sum(e["status"] == "excluded" for e in entries),
                       "unique_files": len(unique), "extracted_bytes": extracted_bytes,
                       "by_kind": dict(Counter(e["kind"] for e in entries if e["status"] == "extracted")),
                       "inspection": dict(Counter(e["inspection"]["status"] for e in entries if e["status"] == "extracted"))}
            catalog = {"schema_version": 1, "generated": now(), "scope": "packaged-resources-only", "inputs": sources,
                       "summary": summary, "extraction_complete": summary["skipped"] == 0, "limits": list(LIMITS), "entries": entries}
            staged.rename(folder)
        if config.get("apktool"):
            from .apktool import decode
            catalog = decode(root, config, catalog, cancel)
        catalog["elapsed_seconds"] = round(time.monotonic() - started, 3)
        publish(root, catalog)
        publish_selection(root, catalog)
        with log.open("a", encoding="utf-8") as out:
            out.write(now() + " completed " + json.dumps(summary) + "\n")
        print(f"Assets: {summary['extracted']} extracted, {summary['skipped']} skipped, {catalog['elapsed_seconds']}s; {CATALOG}", flush=True)
        return catalog
    except BaseException as exc:
        try:
            with log.open("a", encoding="utf-8") as out:
                out.write(now() + " failed: " + type(exc).__name__ + ": " + str(exc) + "\n")
        except OSError:
            pass  # Preserve the extraction error even when its filesystem is full/unavailable.
        if isinstance(exc, (zipfile.BadZipFile, RuntimeError, NotImplementedError)):
            raise HarnessError("Asset extraction failed; see " + str(log.relative_to(root))) from exc
        raise


def projection(catalog):
    samples = []
    for item in catalog["entries"]:
        if item["kind"] in {"json", "sqlite", "csv", "opaque_data"} and item["status"] == "extracted":
            candidate = {"member": item["member"], "apk": item["apk"], "kind": item["kind"], "inspection": item["inspection"]}
            if len(json.dumps(samples + [candidate], ensure_ascii=False).encode("utf-8")) <= 4000:
                samples.append(candidate)
    decoding = catalog.get("xml_decoding")
    return {"origin": CATALOG, "scope": catalog["scope"], "summary": catalog["summary"], "limits": catalog["limits"],
            "xml_decoding": {"provider": decoding["provider"], "version": decoding["version"], "complete": decoding["complete"],
                             "runs": [{k: r[k] for k in ("apk", "parsed_xml", "warnings", "unresolved_references")} for r in decoding["runs"][:20]],
                             "omitted_runs": max(0, len(decoding["runs"])-20), "limits": decoding["limits"]} if decoding else None,
            "data_structure_samples": samples, "sampled_data_files": len(samples),
            "note": "Structure samples only, no original values uploaded; file presence does not prove runtime usage or a screen mapping."}
