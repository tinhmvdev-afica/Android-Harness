"""Decode packaged XML, retaining per-APK provenance and unresolved-resource warnings."""
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

from .engine import HarnessError, digest, inside
from .process import ProcessTree


def settings(rea, jar=None):
    selected = jar or os.environ.get("ACH_APKTOOL_JAR")
    if not selected:
        candidates = [Path(rea.get("jadx", "")).parent / "apktool/apktool.jar"]
        executable = shutil.which("apktool")
        if executable:
            candidates.append(Path(executable).parent / "apktool.jar")
        selected = next((p for p in candidates if p.is_file()), None)
    if not selected or not Path(selected).is_file():
        raise HarnessError("Apktool JAR missing; pass --apktool-jar or set ACH_APKTOOL_JAR")
    jar = Path(selected).resolve()
    java = Path(rea.get("java", "")) / "bin" / ("java.exe" if os.name == "nt" else "java")
    if not java.is_file():
        raise HarnessError("Apktool requires the configured Java executable")
    return {"jar": str(jar), "sha256": digest(jar), "java": str(java.resolve())}


def run(command, root, log, cancel=None, timeout=600):
    """Own the JVM tree on success, cancellation, timeout and failed startup alike."""
    tree, error, code = ProcessTree(), None, None
    with log.open("wb") as stream:
        try:
            if cancel and cancel.is_set():
                raise HarnessError("XML decoding cancelled")
            process = tree.start(command, root, stream)
            deadline = time.monotonic() + timeout
            while True:
                if cancel and cancel.is_set():
                    raise HarnessError("XML decoding cancelled")
                if time.monotonic() >= deadline:
                    raise HarnessError(f"Apktool timeout after {timeout}s")
                if log.stat().st_size > 4 * 1024 * 1024:
                    raise HarnessError("Apktool log exceeds 4 MiB")
                try:
                    code = process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
        except BaseException as exc:
            error = exc
        finally:
            cleanup = tree.stop()
    if cleanup:
        raise HarnessError(f"{error or 'Apktool finished'}; process cleanup unconfirmed: {cleanup}; see {log}")
    if error:
        raise error
    if log.stat().st_size > 4 * 1024 * 1024:
        raise HarnessError("Apktool log exceeds 4 MiB; see " + str(log))
    if code:
        raise HarnessError(f"Apktool exited {code}; see {log}")


def check_archive(apk, max_files, max_bytes):
    # Apktool receives the original archive; reject unsafe members before invoking a decoder.
    with zipfile.ZipFile(apk) as archive:
        members = archive.infolist()
        if len(members) > max_files or sum(m.file_size for m in members) > max_bytes:
            raise HarnessError("APK exceeds XML decoder input limit")
        seen = set()
        for member in members:
            name = member.filename
            parts = PurePosixPath(name).parts
            if (name.startswith("/") or ".." in parts or "\\" in name or ":" in name or any(ord(c) < 32 for c in name)
                    or stat.S_ISLNK(member.external_attr >> 16) or member.flag_bits & 1):
                raise HarnessError("Unsafe/encrypted APK entry blocks XML decoder: " + name)
            key = name.rstrip("/").casefold()
            if key in seen:
                raise HarnessError("Ambiguous duplicate APK entry blocks XML decoder: " + name)
            seen.add(key)


def decode(root, config, catalog, cancel=None):
    from .assets import MAX_FILES, MAX_PARSE_BYTES, MAX_TOTAL_BYTES, inputs
    tool = config["apktool"]
    if digest(Path(tool["jar"])) != tool["sha256"]:
        raise HarnessError("Configured Apktool JAR changed")
    sources = inputs(root, config)
    for source in sources:
        check_archive(inside(root, source["path"]), MAX_FILES, MAX_TOTAL_BYTES)
    logs = inside(root, "logs/apktool-" + uuid.uuid4().hex)
    logs.mkdir(parents=True)
    version_log = logs / "version.log"
    prefix = [tool["java"], "-jar", tool["jar"]]
    run(prefix + ["--version"], root, version_log, cancel, timeout=30)
    version = version_log.read_text(encoding="utf-8", errors="replace").strip()
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?", version):
        raise HarnessError("Unrecognized Apktool version; see " + str(version_log))
    store = inside(root, "assets/decoded-" + uuid.uuid4().hex)
    store.mkdir(parents=True)
    original = {}
    for item in catalog["entries"]:
        original.setdefault((item["apk"], item["member"]), []).append(item)
    decoded, runs, artifacts, total = [], [], [], 0
    artifacts.append({"path": version_log.relative_to(root).as_posix(), "sha256": digest(version_log)})
    for number, source in enumerate(sources, 1):
        if cancel and cancel.is_set():
            raise HarnessError("XML decoding cancelled")
        apk = inside(root, source["path"])
        label = f"{number:02}-" + re.sub(r"[^A-Za-z0-9_.-]", "_", apk.stem)[:80]
        log = logs / (label + ".log")
        started = time.monotonic()
        print(f"XML: Apktool decoding {apk.name} ({number}/{len(sources)})", flush=True)
        with tempfile.TemporaryDirectory(prefix="decode-", dir=logs) as temporary:
            output = Path(temporary) / "output"
            command = prefix + ["d", "--no-src", "--no-assets", "-j", "2", "-p", str(logs / "framework"), "-o", str(output), str(apk)]
            run(command, root, log, cancel)
            manifest = output / "AndroidManifest.xml"
            candidates = [manifest, *sorted((output / "res").rglob("*.xml"))]
            if len(decoded) + len(candidates) > MAX_FILES:
                raise HarnessError("Decoded XML count exceeds inventory limit")
            run_entries = []
            for path in candidates:
                if cancel and cancel.is_set():
                    raise HarnessError("XML decoding cancelled")
                if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(output.resolve()):
                    raise HarnessError("Missing/unsafe decoded XML: " + str(path))
                relative = path.relative_to(output).as_posix()
                size = path.stat().st_size
                total += size
                if total > MAX_TOTAL_BYTES:
                    raise HarnessError("Decoded XML byte limit exceeded")
                target = inside(root, (store / label / relative).relative_to(root).as_posix())
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                inspection = {"status": "not_parsed", "reason": "XML inspection size limit"}
                if size <= MAX_PARSE_BYTES:
                    try:
                        tree = ET.parse(target)
                        inspection = {"status": "parsed_xml", "root_tag": tree.getroot().tag,
                                      "elements": sum(1 for _ in tree.iter())}
                        if tree.getroot().tag == "resources":
                            inspection["resource_items"] = len(tree.getroot())
                            inspection["strings"] = sum(c.tag == "string" for c in tree.getroot())
                    except ET.ParseError:
                        inspection = {"status": "invalid_xml", "reason": "Apktool output failed XML parsing"}
                if path == manifest and inspection["status"] != "parsed_xml":
                    raise HarnessError("Apktool did not produce a readable manifest: " + str(log))
                source_member = relative if (source["path"], relative) in original else "resources.arsc"
                parents = original.get((source["path"], source_member), [])
                if not parents:
                    raise HarnessError("Decoded XML has no original resource provenance: " + relative)
                item = {"id": f"DX{len(decoded)+1:06}", "apk": source["path"], "member": relative,
                        "source_member": source_member, "source_ids": [p["id"] for p in parents], "kind": "decoded_xml",
                        "path": target.relative_to(root).as_posix(), "sha256": digest(target), "bytes": size,
                        "status": "derived", "inspection": inspection}
                decoded.append(item)
                run_entries.append(item)
                for parent in parents:
                    parent.setdefault("decoded_ids", []).append(item["id"])
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        warnings = sum(line.startswith("W:") for line in lines)
        unresolved = sum("Unresolved resource reference:" in line for line in lines)
        parsed = sum(e["inspection"]["status"] == "parsed_xml" for e in run_entries)
        runs.append({"apk": source["path"], "apk_sha256": source["sha256"], "base": source["base"],
                     "status": "complete" if not warnings and parsed == len(run_entries) else "partial",
                     "xml_files": len(run_entries), "parsed_xml": parsed, "warnings": warnings, "unresolved_references": unresolved,
                     "elapsed_seconds": round(time.monotonic() - started, 3), "command": command,
                     "log": log.relative_to(root).as_posix()})
        artifacts.append({"path": log.relative_to(root).as_posix(), "sha256": digest(log)})
        print(f"XML: {apk.name}: {parsed} readable XML, {warnings} warnings", flush=True)
    if inputs(root, config) != sources or digest(Path(tool["jar"])) != tool["sha256"]:
        raise HarnessError("APK set or Apktool changed during decoding")
    catalog.update(schema_version=2, decoded=decoded, xml_decoding={"provider": "apktool", "version": version,
                   "tool": tool, "runs": runs, "artifacts": artifacts,
                   "complete": all(r["status"] == "complete" for r in runs),
                   "limits": ["Decoded separately per base/split; no synthetic merged APK or claim that cross-split references are fully resolved.",
                              "XML reconstructed from compiled resources; not byte-identical authoring source. Warning counts and full logs are retained."]})
    catalog["summary"].update(decoded_xml=len(decoded), parsed_xml=sum(r["parsed_xml"] for r in runs),
                              xml_warnings=sum(r["warnings"] for r in runs))
    catalog["limits"][2] = "Giữ cả resource nhị phân gốc và XML văn bản khôi phục bằng Apktool; dữ liệu mã hóa/nén riêng chưa giải mã."
    return catalog
