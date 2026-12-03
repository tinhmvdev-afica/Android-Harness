"""Bounded, offline resource index; filename/namespace hints never establish ownership."""
from collections import Counter, defaultdict, deque
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
from urllib.parse import quote
import xml.etree.ElementTree as ET

from .engine import HarnessError, inside


MAX_RESOURCES = 100_000
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_TOTAL_XML_BYTES = 128 * 1024 * 1024
MAX_XML_ELEMENTS = 200_000
MAX_REFERENCES = 512
MAX_CANDIDATES = 64
MAX_DEPENDENCIES = 2048
MAX_DEPTH = 12
MAX_REPORT_ROWS = 1200
MAX_REPORT_DEPENDENCIES = 60
MAX_REPORT_CHARS = 250_000
SDK_PREFIXES = ("abc_", "mtrl_", "material_", "design_", "exo_", "notification_", "common_google_",
                "admob_", "applovin_", "max_", "mbridge_", "bigo_", "tt_", "pangle_", "facebook_",
                "com_facebook_", "gma_", "gms_", "ironsource_", "unityads_", "vungle_", "fyber_")
SDK_NAMESPACES = ("androidx.", "android.support.", "com.google.android.material.", "com.google.android.gms.",
                  "com.applovin.", "com.mbridge.", "com.bigo.", "sg.bigo.", "com.bytedance.",
                  "com.facebook.", "com.ironsource.", "com.unity3d.ads.", "com.vungle.", "com.fyber.")
APP_LAYOUT_PREFIXES = ("activity_", "fragment_", "act_")
REFERENCE = re.compile(r"(?<![\\\w])(?:[@?](?:0x[0-9a-fA-F]{8})|[@?]\+?(?:[\w.]+:)?[\w.]+/[\w.]+|\?(?:[\w.]+:)?[\w.]+)")
CLASSES = ("app_candidate", "sdk_library_hint", "shared_dependency", "unknown")
SELECTION = "analysis/asset-selection.json"
GUIDE = "reports/asset-selection.md"


def _file_key(member):
    parts = PurePosixPath(member).parts
    if len(parts) != 3 or parts[0] != "res":
        return None, ""
    resource_type, _, qualifiers = parts[1].partition("-")
    name = parts[2].split(".", 1)[0] if parts[2].endswith(".9.png") else PurePosixPath(parts[2]).stem
    return (None if resource_type == "values" else resource_type + "/" + name), qualifiers


def _references(element, style=False):
    refs = set()
    for child in element.iter():
        for value in [*child.attrib.values(), child.text or "", child.tail or ""]:
            refs.update(REFERENCE.findall(value))
    if style:
        parent = element.get("parent")
        if parent and not parent.startswith(("@", "?")):
            refs.add("@style/" + parent if ":" not in parent else "@" + parent.replace(":", ":style/", 1))
        elif parent is None and "." in element.get("name", ""):
            refs.add("@style/" + element.get("name").rsplit(".", 1)[0])
        for child in element:
            name = child.get("name", "")
            if name:
                refs.add("?attr/" + name if ":" not in name else "?" + name.replace(":", ":attr/", 1))
    return sorted(refs)


def _classification(key, namespaces):
    name = key.split("/", 1)[-1].lower() if key else ""
    prefix = next((p for p in SDK_PREFIXES if name.startswith(p)), None)
    reasons = (["Resource prefix hint: " + prefix] if prefix else [])
    reasons += ["XML class namespace hint: " + n for n in namespaces]
    if key and key.startswith("layout/") and name.startswith(APP_LAYOUT_PREFIXES):
        return "app_candidate", ["Layout filename starts with activity_, fragment_ or act_; runtime use unverified", *reasons]
    if reasons:
        return "sdk_library_hint", reasons
    return "unknown", ["No specific app/SDK evidence; ownership and usage unknown"]


def build_selection(root: Path, catalog: dict) -> dict:
    """Read catalog evidence, returning an index without writing or deleting anything."""
    root = Path(root)
    catalog_path = inside(root, "analysis/assets.json")
    if catalog_path.is_file():
        catalog_bytes = catalog_path.read_bytes()
        if json.loads(catalog_bytes) != catalog:
            raise HarnessError("Asset selection catalog differs from analysis/assets.json")
        catalog_hash = hashlib.sha256(catalog_bytes).hexdigest()
    else:
        catalog_hash = hashlib.sha256(json.dumps(catalog, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    resources, by_key, numeric, packages = [], defaultdict(list), defaultdict(set), set()
    omitted, issues = Counter(), Counter()
    total_xml = 0
    decoded = sorted(catalog.get("decoded", []), key=lambda e: (e["apk"], e["member"], e.get("id", "")))
    decoded_members = {(e["apk"], e["member"]) for e in decoded}

    def add(item, key, qualifiers, refs=(), namespaces=(), occurrence=0, parse_status="not_applicable"):
        if len(resources) >= MAX_RESOURCES:
            omitted["resources"] += 1
            return
        identity = [item["apk"], item["member"], key, occurrence, item.get("ordinal", 0)]
        rid = "R" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:20]
        classification, reasons = _classification(key, namespaces)
        node = {"id": rid, "key": key, "apk": item["apk"], "member": item["member"], "path": item["path"],
                "qualifiers": qualifiers, "source_member": item.get("source_member", item["member"]),
                "source_ids": list(dict.fromkeys([item.get("id", ""), *item.get("source_ids", [])])),
                "classification": classification, "reasons": reasons, "references": list(refs[:MAX_REFERENCES]),
                "omitted_references": max(0, len(refs) - MAX_REFERENCES), "parse_status": parse_status}
        omitted["references"] += node["omitted_references"]
        resources.append(node)
        if key:
            by_key[key].append(node)

    def parse(item):
        nonlocal total_xml
        path = inside(root, item["path"])
        try:
            size = path.stat().st_size
            if size > MAX_XML_BYTES or total_xml + size > MAX_TOTAL_XML_BYTES:
                issues["xml_size_limit"] += 1
                return None, "size_limit"
            total_xml += size
            with path.open("rb") as stream:
                data = stream.read(MAX_XML_BYTES + 1)
            if len(data) > MAX_XML_BYTES:
                issues["xml_size_limit"] += 1
                return None, "size_limit"
            markup = data.replace(b"\x00", b"").upper()
            if b"<!DOCTYPE" in markup or b"<!ENTITY" in markup:
                issues["xml_dtd_rejected"] += 1
                return None, "dtd_rejected"
            tree = ET.fromstring(data)
            if sum(1 for _ in tree.iter()) > MAX_XML_ELEMENTS:
                issues["xml_element_limit"] += 1
                return None, "element_limit"
            return tree, "parsed"
        except (OSError, ValueError, ET.ParseError) as exc:
            issues["xml_" + type(exc).__name__] += 1
            return None, "unreadable"

    # Resolve IDs across all APKs; declarations are metadata, not a values-file dependency.
    for item in decoded:
        inside(root, item["path"])
        if item["member"] == "AndroidManifest.xml" or PurePosixPath(item["member"]).name == "public.xml":
            tree, _ = parse(item)
            if tree is None:
                continue
            if tree.tag == "manifest" and tree.get("package"):
                packages.add(tree.get("package"))
            for child in tree:
                if child.tag == "public" and child.get("type") and child.get("name") and child.get("id"):
                    key = child.get("type") + "/" + child.get("name")
                    numeric[child.get("id").lower()].add(key)

    for item in decoded:
        member = item["member"]
        if member == "AndroidManifest.xml" or PurePosixPath(member).name == "public.xml":
            continue
        key, qualifiers = _file_key(member)
        tree, status = parse(item)
        is_values = len(PurePosixPath(member).parts) == 3 and PurePosixPath(member).parts[1].split("-")[0] == "values"
        if is_values:
            if tree is None:
                omitted["unparsed_values_files"] += 1
                continue
            occurrences = Counter()
            for child in tree:
                name = child.get("name")
                kind = child.get("type") if child.tag == "item" else child.tag
                kind = {"string-array": "array", "integer-array": "array", "declare-styleable": "styleable"}.get(kind, kind)
                if not name or not kind or child.tag == "public":
                    continue
                key = kind + "/" + name
                occurrences[key] += 1
                add(item, key, qualifiers, _references(child, kind == "style"), occurrence=occurrences[key], parse_status=status)
        else:
            namespaces = sorted({prefix for child in tree.iter() for value in [child.tag, child.get("class", ""), child.get("name", "")]
                                 for prefix in SDK_NAMESPACES if value.startswith(prefix)}) if tree is not None else []
            add(item, key, qualifiers, _references(tree) if tree is not None else [], namespaces, parse_status=status)

    for item in sorted(catalog.get("entries", []), key=lambda e: (e["apk"], e["member"], e.get("ordinal", 0))):
        if item.get("status") != "extracted" or not item.get("path") or (item["apk"], item["member"]) in decoded_members:
            continue
        inside(root, item["path"])
        key, qualifiers = _file_key(item["member"])
        add(item, key, qualifiers, parse_status="raw_only")

    def resolve(reference):
        token = reference[1:].lstrip("+")
        if re.fullmatch("0x[0-9a-fA-F]{8}", token):
            keys = sorted(numeric.get(token.lower(), []))
            if not keys:
                return [], "numeric ID missing from public.xml"
        else:
            if ":" in token:
                package, token = token.split(":", 1)
                if package == "android" or package not in packages:
                    return [], "external/framework package or package not established by manifest"
            keys = ["attr/" + token if "/" not in token else token]
        matches = {n["id"]: n for key in keys for n in by_key.get(key, [])}
        return sorted(matches.values(), key=lambda n: n["id"]), "resource definition absent from bounded index"

    candidates = sorted((n for n in resources if n["classification"] == "app_candidate"), key=lambda n: (n["key"], n["apk"], n["member"]))
    omitted["candidate_layouts"] = max(0, len(candidates) - MAX_CANDIDATES)
    selections, used = [], set()
    for candidate in candidates[:MAX_CANDIDATES]:
        queue, seen = deque([(candidate, 0)]), {candidate["id"]}
        dependencies, unresolved, truncated = [], [], Counter()
        unresolved_seen = set()
        while queue:
            node, distance = queue.popleft()
            if distance >= MAX_DEPTH:
                truncated["depth_limited_references"] += len(node["references"])
                continue
            for reference in node["references"]:
                matches, reason = resolve(reference)
                if not matches:
                    marker = (node["id"], reference)
                    if marker not in unresolved_seen:
                        unresolved_seen.add(marker)
                        if len(unresolved) < MAX_DEPENDENCIES:
                            unresolved.append({"source_id": node["id"], "reference": reference, "reason": reason})
                        else:
                            truncated["unresolved_references"] += 1
                for target in matches:
                    if target["id"] in seen:
                        continue
                    seen.add(target["id"])
                    if len(dependencies) >= MAX_DEPENDENCIES:
                        truncated["dependencies"] += 1
                        continue
                    dependencies.append({**{k: target[k] for k in ("id", "key", "apk", "member", "path", "qualifiers")},
                                         "distance": distance + 1, "via": node["id"], "reference": reference})
                    used.add(target["id"])
                    queue.append((target, distance + 1))
        selections.append({**{k: candidate[k] for k in ("id", "key", "apk", "member", "path", "qualifiers", "source_ids")},
                           "confidence": "low" if any("namespace" in r for r in candidate["reasons"]) else "medium",
                           "reason": "; ".join(candidate["reasons"]), "dependencies": dependencies,
                           "unresolved_references": unresolved, "omitted": dict(truncated), "observed_screen": None})

    for node in resources:
        if node["id"] in used and node["classification"] == "unknown":
            node["classification"] = "shared_dependency"
            node["reasons"] = ["Referenced by a candidate layout or its dependencies; ownership still unknown"]
    resources.sort(key=lambda n: (n["key"] or "", n["apk"], n["member"], n["id"]))
    groups = {kind: {"count": 0, "resource_ids": []} for kind in CLASSES}
    for node in resources:
        group = groups[node["classification"]]
        group["count"] += 1
        group["resource_ids"].append(node["id"])
    return {"schema_version": 1, "catalog_sha256": catalog_hash,
            "catalog_digest_source": "analysis/assets.json" if catalog_path.is_file() else "canonical_json",
            "resources": resources, "groups": groups, "candidate_layouts": selections,
            "summary": {"indexed_resources": len(resources), "candidate_layouts": len(selections),
                        "referenced_resources": len(used), "public_resource_ids": len(numeric),
                        "classifications": {k: v["count"] for k, v in groups.items()}, "xml_issues": dict(issues)},
            "omitted": dict(omitted),
            "bounds": {"resources": MAX_RESOURCES, "xml_bytes_per_file": MAX_XML_BYTES, "total_xml_bytes": MAX_TOTAL_XML_BYTES,
                       "xml_elements_per_file": MAX_XML_ELEMENTS, "references_per_resource": MAX_REFERENCES,
                       "candidate_layouts": MAX_CANDIDATES, "dependencies_per_layout": MAX_DEPENDENCIES, "dependency_depth": MAX_DEPTH,
                       "report_rows": MAX_REPORT_ROWS, "report_dependencies_per_layout": MAX_REPORT_DEPENDENCIES, "report_characters": MAX_REPORT_CHARS},
            "limits": ["Heuristics only: prefixes/namespaces do not prove SDK ownership or deletability. All raw evidence is retained.",
                       "No observed-screen mapping: activity_/fragment_/act_ filenames suggest starting points, not runtime proof.",
                       "Values references are indexed per named item; sharing styles.xml/strings.xml never implies sharing all their resources.",
                       "All matching APK, density, orientation and locale variants are retained; Android runtime configuration selection is not simulated.",
                       "Unresolved references remain explicit; framework resources, theme resolution, code-generated references, Compose and downloaded resources are not inferred.",
                       "Public numeric IDs resolve across the frozen APK set; ambiguous IDs retain all matching definitions.",
                       "Parsing/traversal/report limits are explicit; dependency omissions count discovered nodes only, not unvisited descendants."]}


def render_selection(selection: dict) -> str:
    def cell(value):
        return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")

    def link(path, label="Mở file"):
        return "[" + cell(label).replace("[", "&#91;").replace("]", "&#93;") + "](../" + quote(path, safe="/") + ")"

    lines = ["# Tài nguyên nên bắt đầu đọc", "", "Các layout ứng viên và tài nguyên tham chiếu; chưa đối chiếu màn hình chạy thực tế.", "",
             "Chỉ mục đầy đủ: [asset-selection.json](../analysis/asset-selection.json). Bản gốc: [assets.json](../analysis/assets.json).", "",
             "| Nhóm | Số tài nguyên |", "|---|---:|"]
    lines += [f"| {kind} | {selection['groups'][kind]['count']} |" for kind in CLASSES]
    lines += ["", "## Cách chọn", "",
              "1. Chọn layout gần với chức năng cần dựng trong bảng dưới, rồi đối chiếu với ảnh khảo sát và code.",
              "2. Lấy các dependency trực tiếp trước: layout con, ảnh, font, màu, style và chuỗi. Chọn biến thể phù hợp ngôn ngữ/mật độ máy.",
              "3. Dependency bắc cầu và SDK chỉ đọc khi cần giải quyết tham chiếu; chưa cần sao chép toàn bộ kho tài nguyên.", "",
              "Tên file là gợi ý; chưa xác nhận layout này được dùng ở màn nào. Dữ liệu gốc xem [danh mục assets](assets.md).", "",
              "| Layout ứng viên | APK | Dependency trực tiếp / tổng | Tham chiếu chưa giải quyết |",
              "|---|---|---:|---:|"]
    for layout in selection["candidate_layouts"]:
        direct = sum(d["distance"] == 1 for d in layout["dependencies"])
        lines.append(f"| {link(layout['path'], layout['key'])} | {cell(PurePosixPath(layout['apk']).name)} | {direct} / {len(layout['dependencies'])} | {len(layout['unresolved_references'])} |")
    lines += ["", "## Layout ứng viên", ""]
    rows, omitted_rows = 0, 0
    nodes = {n["id"]: n for n in selection["resources"]}
    for layout in selection["candidate_layouts"]:
        lines += ["### " + cell(layout["key"]) + " — " + cell(PurePosixPath(layout["apk"]).name), "",
                  f"{link(layout['path'], layout['member'])} · `{layout['id']}` · confidence: {layout['confidence']}", "",
                  cell(layout["reason"]), "", "| Mức | Tài nguyên | Biến thể / APK | Nhóm | Bằng chứng |", "|---|---|---|---|---|"]
        priority = {kind: rank for rank, kind in enumerate(("layout", "drawable", "mipmap", "font", "raw", "style", "color", "string", "array", "dimen", "attr", "id"))}
        dependencies = sorted(layout["dependencies"], key=lambda d: (d["distance"] != 1, priority.get((d["key"] or "").split("/")[0], 9), d["key"] or "", d["qualifiers"], d["apk"]))
        take = max(0, min(MAX_REPORT_DEPENDENCIES, MAX_REPORT_ROWS - rows))
        for dependency in dependencies[:take]:
            node = nodes[dependency["id"]]
            level = "trực tiếp" if dependency["distance"] == 1 else f"bắc cầu {dependency['distance']}"
            lines.append(f"| {level} | {cell(dependency['key'])} | {cell(dependency['qualifiers'] or 'default')} / {cell(PurePosixPath(dependency['apk']).name)} | {node['classification']} | {link(dependency['path'], dependency['id'])} |")
        shown = min(take, len(dependencies))
        rows += shown
        omitted_rows += len(dependencies) - shown
        lines += ["", f"Đã hiển thị {shown}/{len(dependencies)} dependency; phần còn lại có trong JSON. {len(layout['unresolved_references'])} tham chiếu chưa giải quyết."]
        for ref in layout["unresolved_references"][:8]:
            lines.append(f"- `{cell(ref['reference'])}` từ `{ref['source_id']}`: {cell(ref['reason'])}")
        if len(layout["unresolved_references"]) > 8:
            lines.append(f"- Bỏ khỏi Markdown {len(layout['unresolved_references']) - 8} tham chiếu chưa giải quyết; xem JSON.")
        if layout["omitted"]:
            lines.append("Giới hạn duyệt: `" + cell(json.dumps(layout["omitted"], sort_keys=True)) + "`.")
        lines.append("")
    for kind in ("sdk_library_hint", "unknown"):
        members = [n for n in selection["resources"] if n["classification"] == kind]
        lines += ["## " + kind, "", f"{len(members)} tài nguyên; chỉ là gợi ý phân nhóm, không phải danh sách được phép xóa.", ""]
        for node in members[:12]:
            lines.append(f"- {cell(node['key'] or node['member'])}: {link(node['path'], node['id'])}")
        lines += [f"", f"Bỏ khỏi phần mẫu {max(0, len(members)-12)} tài nguyên; ID và lý do đầy đủ trong JSON.", ""]
    lines += ["## Giới hạn", "", *["- " + line for line in selection["limits"]], "",
              f"Bỏ khỏi bảng Markdown {omitted_rows} dòng dependency.",
              "Giới hạn chỉ mục: `" + json.dumps(selection["bounds"], sort_keys=True) + "`.",
              "Số bỏ qua khi dựng chỉ mục: `" + json.dumps(selection["omitted"], sort_keys=True) + "`.",
              "Lỗi/giới hạn XML: `" + json.dumps(selection["summary"]["xml_issues"], sort_keys=True) + "`."]
    bounded, size = [], 0
    for index, line in enumerate(lines):
        if size + len(line) + 1 > MAX_REPORT_CHARS - 400:
            bounded += ["", f"Giới hạn Markdown: bỏ {len(lines)-index} dòng cuối; xem JSON để đọc đủ dữ liệu, giới hạn và số bỏ qua.",
                        "Gợi ý tên/namespace không xác nhận quyền sở hữu SDK, khả năng xóa hoặc màn hình thực tế. Bản gốc được giữ nguyên."]
            break
        bounded.append(line)
        size += len(line) + 1
    return "\n".join(bounded) + "\n"


def publish_selection(root: Path, catalog: dict, *, renderer=render_selection, verify_only=False) -> dict:
    """Build and atomically write CPU-only asset selection outputs when missing or stale."""
    root = Path(root)
    selection = build_selection(root, catalog)
    guide_text = renderer(selection)
    selection_text = json.dumps(selection, ensure_ascii=False, indent=2)
    selection_path = inside(root, SELECTION)
    guide_path = inside(root, GUIDE)
    selection_path.parent.mkdir(parents=True, exist_ok=True)
    guide_path.parent.mkdir(parents=True, exist_ok=True)
    for path, text in ((selection_path, selection_text), (guide_path, guide_text)):
        expected = text.replace("\n", os.linesep).encode("utf-8")
        if not path.is_file() or path.read_bytes() != expected:
            if verify_only:
                raise HarnessError("Asset selection differs from verified catalog: " + path.name)
            temp = path.with_suffix(path.suffix + ".tmp")
            temp.write_bytes(expected)
            temp.replace(path)
    return selection
