import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ach.asset_selection import build_selection, render_selection
from ach.engine import HarnessError


class AssetSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog = {"schema_version": 2, "entries": [], "decoded": []}

    def xml(self, member, text, apk="base.apk"):
        path = f"assets/decoded/{apk}/{member}"
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        item = {"id": f"DX{len(self.catalog['decoded'])+1:06}", "apk": apk, "member": member,
                "path": path, "source_member": "resources.arsc", "source_ids": ["AS000001"]}
        self.catalog["decoded"].append(item)
        return item

    def raw(self, member, apk="base.apk"):
        item = {"id": f"AS{len(self.catalog['entries'])+1:06}", "apk": apk, "member": member,
                "path": f"assets/raw/{apk}/{member}", "status": "extracted"}
        target = self.root / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"raw fixture")
        self.catalog["entries"].append(item)
        return item

    def test_cross_split_numeric_references_keep_density_and_locale_variants(self):
        self.xml("res/layout/activity_main.xml", '<View image="@0x7f010001" text="@string/title" font="@font/body"/>')
        self.xml("res/values/public.xml", '<resources><public type="drawable" name="logo" id="0x7f010001"/></resources>')
        self.xml("res/values/strings.xml", '<resources><string name="title">DO_NOT_COPY_TEXT</string></resources>')
        self.xml("res/values-vi/strings.xml", '<resources><string name="title">Vietnamese</string></resources>', "vi.apk")
        self.raw("res/drawable-mdpi/logo.png", "mdpi.apk")
        self.raw("res/drawable-xxhdpi/logo.png", "xxhdpi.apk")
        self.raw("res/font/body.ttf")
        before = copy.deepcopy(self.catalog)
        result = build_selection(self.root, self.catalog)
        deps = result["candidate_layouts"][0]["dependencies"]
        self.assertEqual({d["qualifiers"] for d in deps if d["key"] == "drawable/logo"}, {"mdpi", "xxhdpi"})
        self.assertEqual({d["apk"] for d in deps if d["key"] == "string/title"}, {"base.apk", "vi.apk"})
        self.assertIn("font/body", {d["key"] for d in deps})
        self.assertEqual(self.catalog, before)
        self.assertFalse((self.root / "analysis/asset-selection.json").exists())
        self.assertNotIn("DO_NOT_COPY_TEXT", json.dumps(result))
        self.assertEqual(build_selection(self.root, self.catalog), result)

    def test_styles_are_item_scoped_and_follow_only_the_selected_parent(self):
        self.xml("res/layout/activity_main.xml", '<View style="@style/App.Card"/>')
        self.xml("res/values/styles.xml", '''<resources>
            <style name="App"><item name="android:background">@drawable/background</item></style>
            <style name="App.Card"><item name="android:text">@string/title</item></style>
            <style name="AdStyle"><item name="android:src">@drawable/applovin_ad</item></style>
        </resources>''')
        self.xml("res/values/strings.xml", '<resources><string name="title">App</string><string name="other">@drawable/applovin_ad</string></resources>')
        self.raw("res/drawable/background.png")
        self.raw("res/drawable/applovin_ad.png")
        result = build_selection(self.root, self.catalog)
        deps = result["candidate_layouts"][0]["dependencies"]
        self.assertEqual({d["key"] for d in deps}, {"style/App.Card", "style/App", "drawable/background", "string/title"})
        self.assertEqual(next(d["distance"] for d in deps if d["key"] == "drawable/background"), 3)
        self.assertTrue(any(n["key"] == "drawable/applovin_ad" for n in result["resources"]))

    def test_identical_filenames_and_keys_keep_apk_identity_and_stable_ids(self):
        self.xml("res/layout/activity_main.xml", '<include layout="@layout/content"/>')
        self.xml("res/layout/content.xml", '<View image="@drawable/icon"/>', "base.apk")
        self.xml("res/layout/content.xml", '<View image="@drawable/second"/>', "feature.apk")
        self.raw("res/drawable/icon.png")
        self.raw("res/drawable/second.png", "feature.apk")
        first = build_selection(self.root, self.catalog)
        deps = first["candidate_layouts"][0]["dependencies"]
        content = [d for d in deps if d["key"] == "layout/content"]
        self.assertEqual(len(content), 2)
        self.assertNotEqual(content[0]["id"], content[1]["id"])
        self.catalog["decoded"].reverse()
        second = build_selection(self.root, self.catalog)
        self.assertEqual(first["resources"], second["resources"])
        self.assertEqual(first["candidate_layouts"], second["candidate_layouts"])

    def test_heuristics_are_uncertain_and_sdk_dependencies_remain_visible(self):
        self.xml("res/layout/activity_main.xml", '<androidx.constraintlayout.widget.ConstraintLayout><include layout="@layout/abc_widget"/></androidx.constraintlayout.widget.ConstraintLayout>')
        self.xml("res/layout/abc_widget.xml", '<View/>')
        self.xml("res/layout/vendor_view.xml", '<com.applovin.SomeView/>')
        self.xml("res/layout/mystery.xml", '<View/>')
        result = build_selection(self.root, self.catalog)
        by_key = {n["key"]: n for n in result["resources"]}
        self.assertEqual(by_key["layout/activity_main"]["classification"], "app_candidate")
        self.assertEqual(by_key["layout/abc_widget"]["classification"], "sdk_library_hint")
        self.assertEqual(by_key["layout/vendor_view"]["classification"], "sdk_library_hint")
        self.assertEqual(by_key["layout/mystery"]["classification"], "unknown")
        layout = result["candidate_layouts"][0]
        self.assertEqual(layout["confidence"], "low")
        self.assertIsNone(layout["observed_screen"])
        self.assertIn("layout/abc_widget", {d["key"] for d in layout["dependencies"]})
        self.assertIn("do not prove SDK ownership", " ".join(result["limits"]))

    def test_cycles_and_unresolved_references_terminate_with_source_evidence(self):
        self.xml("res/layout/activity_main.xml", '<View style="@style/A" missing="@drawable/missing" external="@android:color/white" numeric="@0x7f123456"/>')
        self.xml("res/values/styles.xml", '<resources><style name="A" parent="B"/><style name="B" parent="A"/></resources>')
        result = build_selection(self.root, self.catalog)
        layout = result["candidate_layouts"][0]
        self.assertEqual({d["key"] for d in layout["dependencies"]}, {"style/A", "style/B"})
        self.assertEqual({r["reference"] for r in layout["unresolved_references"]}, {"@drawable/missing", "@android:color/white", "@0x7f123456"})
        self.assertTrue(all(r["source_id"] == layout["id"] for r in layout["unresolved_references"]))

    def test_declared_package_refs_and_ambiguous_public_ids_preserve_all_matches(self):
        self.xml("AndroidManifest.xml", '<manifest package="example.app"/>')
        self.xml("res/layout/activity_main.xml", '<View a="@example.app:drawable/icon" b="@0x7f010001"/>')
        self.xml("res/values/public.xml", '<resources><public type="drawable" name="icon" id="0x7f010001"/></resources>')
        self.xml("res/values/public.xml", '<resources><public type="drawable" name="other" id="0x7f010001"/></resources>', "feature.apk")
        self.raw("res/drawable/icon.png")
        self.raw("res/drawable/other.png", "feature.apk")
        result = build_selection(self.root, self.catalog)
        self.assertEqual({d["key"] for d in result["candidate_layouts"][0]["dependencies"]}, {"drawable/icon", "drawable/other"})
        self.assertEqual(result["candidate_layouts"][0]["unresolved_references"], [])

    def test_parse_traversal_and_markdown_limits_report_omissions(self):
        self.xml("res/layout/activity_main.xml", '<View a="@drawable/one" b="@drawable/two"/>')
        self.raw("res/drawable/one.png")
        self.raw("res/drawable/two.png")
        self.xml("res/values/broken.xml", '<resources>')
        self.xml("res/values/dtd.xml", '<!DOCTYPE resources [<!ENTITY a "bad">]><resources/>')
        with patch("ach.asset_selection.MAX_DEPENDENCIES", 1):
            result = build_selection(self.root, self.catalog)
        self.assertEqual(result["candidate_layouts"][0]["omitted"]["dependencies"], 1)
        self.assertEqual(result["omitted"]["unparsed_values_files"], 2)
        self.assertEqual(sum(result["summary"]["xml_issues"].values()), 2)
        with patch("ach.asset_selection.MAX_REPORT_ROWS", 0):
            report = render_selection(result)
        self.assertIn("Bỏ khỏi bảng Markdown 1 dòng dependency", report)
        self.assertIn("](../assets/decoded/base.apk/res/layout/activity_main.xml)", report)
        with patch("ach.asset_selection.MAX_XML_BYTES", 1):
            limited = build_selection(self.root, self.catalog)
        self.assertEqual(limited["summary"]["xml_issues"]["xml_size_limit"], 3)
        self.assertEqual(limited["candidate_layouts"][0]["dependencies"], [])

    def test_catalog_paths_cannot_escape_workspace(self):
        item = self.xml("res/layout/activity_main.xml", '<View/>')
        item["path"] = "../outside.xml"
        with self.assertRaises(HarnessError):
            build_selection(self.root, self.catalog)

    def test_catalog_binding_rejects_stale_input_and_report_size_is_bounded(self):
        self.xml("res/layout/activity_main.xml", '<View/>')
        (self.root / "analysis").mkdir()
        content = json.dumps(self.catalog, indent=2).encode()
        (self.root / "analysis/assets.json").write_bytes(content)
        selection = build_selection(self.root, self.catalog)
        self.assertEqual(selection["catalog_sha256"], hashlib.sha256(content).hexdigest())
        with patch("ach.asset_selection.MAX_REPORT_CHARS", 1200):
            report = render_selection(selection)
        self.assertLessEqual(len(report), 1200)
        self.assertIn("Giới hạn Markdown: bỏ", report)
        self.catalog["schema_version"] = 3
        with self.assertRaisesRegex(HarnessError, "catalog differs"):
            build_selection(self.root, self.catalog)

    def test_utf16_dtd_is_rejected_before_entity_expansion(self):
        item = self.xml("res/values/strings.xml", '<resources/>')
        (self.root / item["path"]).write_bytes('<!DOCTYPE resources [<!ENTITY x "unexpected">]><resources><string name="x">&x;</string></resources>'.encode("utf-16"))
        selection = build_selection(self.root, self.catalog)
        self.assertEqual(selection["summary"]["xml_issues"]["xml_dtd_rejected"], 1)
        self.assertEqual(selection["omitted"]["unparsed_values_files"], 1)


if __name__ == "__main__":
    unittest.main()
