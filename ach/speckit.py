"""Hand off an approved Synova export to a local Spec Kit project."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .engine import HarnessError, digest, inside
from .integrations import write_json_atomic
from .process import capture_tree, ProcessCleanupError


FOLDER = "specification/speckit"
RECEIPT = "specification/speckit-handoff.json"
REPORTS = ("docs/core-functions.md", "docs/screen-flows.md", "reports/analysis.html",
           "reports/coverage.json", "reports/interaction-map.md", "reports/evidence-index.json")
MODEL = "analysis/data-model.json"
SKILLS = ("constitution", "specify", "plan", "tasks")
CONTEXT = ("# Hồ sơ sản phẩm\n\n"
           "Khi viết đặc tả hoặc plan, đọc [bàn giao Synova](HANDOFF.md) và chọn các mã CF liên quan. "
           "Đối chiếu luồng màn hình, giới hạn khảo sát và data model có trong hồ sơ. "
           "Ghi rõ điểm cần xác minh. Các nguyên tắc kiến trúc của dự án nằm trong "
           "[Constitution](.specify/memory/constitution.md).\n")


def approved_inputs(project):
    stages = project.workflow()
    stage = next((s for s in stages if s["id"] in {"synova-export", "synova-documentation"}), None)
    if not stage:
        raise HarnessError("This workflow has no Synova report to hand off.")
    sid = stage["id"]
    row = next(r for r in project.rows() if r["id"] == sid)
    approval = project.db.execute(
        "SELECT id,artifacts FROM events WHERE stage_id=? AND action='APPROVE' ORDER BY id DESC LIMIT 1",
        (sid,)).fetchone()
    if row["state"] != "COMPLETED" or not stage.get("checkpoint", True) or not approval:
        raise HarnessError(f"Review and approve {sid} before starting Spec Kit (current state: {row['state']}).")
    hashes = json.loads(approval["artifacts"])
    if hashes != json.loads(row["artifacts"]) or hashes != project.artifacts(stage):
        raise HarnessError("Synova files differ from their approval.")
    if any(name not in hashes for name in REPORTS[:3]):
        raise HarnessError("Approved report must include core functions, screen flows and analysis HTML.")
    inputs = {name: hashes[name] for name in REPORTS if name in hashes}
    index = "reports/evidence-index.json"
    if index in inputs:
        raw = inside(project.root, index).read_bytes()
        if hashlib.sha256(raw).hexdigest() != inputs[index]:
            raise HarnessError("Synova evidence index changed during handoff.")
        for item in json.loads(raw).get("inputs", []):
            if item["path"] == MODEL:
                if digest(inside(project.root, MODEL)) != item["sha256"]:
                    raise HarnessError("Data model differs from the approved Synova evidence index.")
                inputs[MODEL] = item["sha256"]
    return {"schema_version": 1, "stage": sid, "approval_event": approval["id"], "inputs": inputs}


def handoff(project):
    receipt = approved_inputs(project)
    root = project.root
    target = inside(root, FOLDER)
    output = inside(root, RECEIPT)
    if output.exists() and json.loads(output.read_text(encoding="utf-8")) != receipt:
        raise HarnessError("An existing handoff belongs to a different approval.")

    def check_snapshot(folder):
        for name, expected in receipt["inputs"].items():
            copy = inside(folder, "synova/" + name)
            if not copy.is_file() or digest(copy) != expected:
                raise HarnessError("Spec Kit evidence differs from the approved input: " + name)
        files = [f".agents/skills/speckit-{skill}/SKILL.md" for skill in SKILLS]
        for name in [*files, ".specify/memory/constitution.md", "HANDOFF.md"]:
            if not inside(folder, name).is_file():
                raise HarnessError("Incomplete Spec Kit project: " + name)

    if target.exists():
        marker = inside(target, "synova/approval.json")
        if not marker.is_file() or json.loads(marker.read_text(encoding="utf-8")) != receipt:
            raise HarnessError("Existing Spec Kit directory belongs to another project or approval.")
        check_snapshot(target)
    else:
        executable = shutil.which("specify")
        if not executable:
            raise HarnessError("Spec Kit CLI not found. Install specify and retry the handoff.")
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".speckit-") as temporary:
            staged = Path(temporary) / "kit"
            try:
                result = capture_tree([executable, "init", "kit", "--non-interactive", "--integration", "codex",
                                       "--integration-options=--skills", "--script", "py"], cwd=temporary, timeout=120)
            except (subprocess.TimeoutExpired, ProcessCleanupError) as exc:
                raise HarnessError(f"specify init failed: {exc}") from exc
            if result.returncode:
                details = (result.stdout + result.stderr).decode("utf-8", errors="replace")[-1500:]
                raise HarnessError(f"specify init exited {result.returncode}: {details}")
            for name in receipt["inputs"]:
                dest = inside(staged, "synova/" + name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(inside(root, name), dest)
            lines = ["# Bàn giao từ Synova", "",
                     f"Harness đã đối chiếu hồ sơ với quyết định duyệt số {receipt['approval_event']}.", "",
                     "## Đầu vào đã duyệt", ""]
            lines += [f"- [{name}](synova/{name})" for name in receipt["inputs"]]
            lines += ["", "## Nguồn dữ liệu", "",
                      "Khi lập plan, kiểm tra API của ứng dụng gốc có thể dùng lại với quyền tích hợp phù hợp. "
                      "Phân biệt khai báo phía client, dịch vụ đã xác minh và mã nguồn máy chủ.",
                      "Với dữ liệu đóng gói, dùng `ach reuse-json PROJECT` để liệt kê. "
                      "Dùng `ach reuse-json PROJECT ASxxxxxx` để đưa file đã chọn vào `input-json/`. "
                      "Đối chiếu chức năng sử dụng và quyền dùng nội dung trước khi chọn làm dữ liệu ban đầu.", "",
                      "## Bắt đầu trong Codex", "",
                      "Mở thư mục này làm project. Dùng `$speckit-constitution` để chốt nguyên tắc dự án.",
                      "Dùng `$speckit-specify` với mã CF, luồng và tiêu chí nghiệp vụ đã chọn từ hồ sơ trên.",
                      "Ghi rõ hành vi còn thiếu bằng chứng. Dùng `$speckit-plan` cho quyết định kỹ thuật và "
                      "`$speckit-tasks` để tách công việc có thể kiểm thử.", ""]
            (staged / "HANDOFF.md").write_text("\n".join(lines), encoding="utf-8")
            (staged / "AGENTS.md").write_text(CONTEXT, encoding="utf-8")
            write_json_atomic(staged / "synova/approval.json", receipt)
            check_snapshot(staged)
            staged.rename(target)
    if not inside(target, "AGENTS.md").exists():
        with (target / "AGENTS.md").open("x", encoding="utf-8") as instructions:
            instructions.write(CONTEXT)
    if not output.exists():
        write_json_atomic(output, receipt)
    return target / "HANDOFF.md"


def reuse_json(project, asset_id=None):
    """List packaged JSON locally, or stage one chosen file with its provenance."""
    receipt = approved_inputs(project)
    index_name = "reports/evidence-index.json"
    catalog_name = "analysis/assets.json"
    if index_name not in receipt["inputs"]:
        raise HarnessError("This Synova export has no approved asset index.")
    index = inside(project.root, index_name).read_bytes()
    if hashlib.sha256(index).hexdigest() != receipt["inputs"][index_name]:
        raise HarnessError("Synova evidence index changed.")
    catalog_hash = next((item["sha256"] for item in json.loads(index).get("inputs", [])
                         if item["path"] == catalog_name), None)
    if not catalog_hash:
        raise HarnessError("The approved Synova index does not reference an asset catalog.")
    raw = inside(project.root, catalog_name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != catalog_hash:
        raise HarnessError("Asset catalog differs from the approved Synova evidence index.")
    catalog = json.loads(raw)
    entries = {e["id"]: e for e in catalog["entries"] if e["kind"] == "json"
               or e["member"].lower().endswith(".json") or e.get("inspection", {}).get("format_hint") == "lottie"}
    if asset_id is None:
        return [{"id": e["id"], "apk": e["apk"], "member": e["member"], "bytes": e["bytes"],
                 "kind": e["kind"], "status": e.get("inspection", {}).get("status", e["status"])}
                for e in entries.values()]
    if asset_id not in entries or not re.fullmatch(r"AS[0-9]+", asset_id):
        raise HarnessError("Choose an asset ID listed by reuse-json.")
    entry = entries[asset_id]
    if entry["status"] != "extracted" or entry.get("inspection", {}).get("status") != "structure_only":
        raise HarnessError("This file has no validated JSON structure in the catalog: " + entry["member"])
    kit = inside(project.root, FOLDER)
    marker = inside(kit, "synova/approval.json")
    if not marker.is_file() or json.loads(marker.read_bytes()) != receipt:
        raise HarnessError("Run start-speckit for this approval before importing JSON.")
    target = inside(kit, f"input-json/{asset_id}")
    source = inside(project.root, entry["path"])
    origin = {k: entry[k] for k in ("id", "apk", "member", "sha256", "bytes", "kind")}
    origin["catalog_sha256"] = catalog_hash
    if target.exists():
        if (json.loads(inside(target, "source.json").read_bytes()) != origin
                or digest(inside(target, "data.json")) != entry["sha256"]):
            raise HarnessError("Selected JSON already exists with different contents: " + asset_id)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
            staged = Path(temporary) / asset_id
            staged.mkdir()
            shutil.copyfile(source, staged / "data.json")
            if digest(staged / "data.json") != entry["sha256"]:
                raise HarnessError("Extracted JSON differs from the asset catalog: " + asset_id)
            write_json_atomic(staged / "source.json", origin)
            staged.rename(target)
    return str(target / "data.json")
