import base64
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ach.engine import HarnessError, Project, digest, initialize
from ach.integrations import write_json
from ach.synova import document, jpeg_dimensions, prepare, render, sha, validate_bundle, validate_response


class SynovaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for folder in ("reference", "analysis", "logs"):
            (self.root / folder).mkdir()
        (self.root / "reference/original.apk").write_bytes(b"fixture-apk")
        apk_sha = digest(self.root / "reference/original.apk")
        # Minimal SOF frame for the dimension validator; not a runtime screenshot fixture.
        self.jpeg = b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x01\x00\x01\x01\xff\xd9"
        self.bundle = {"schema_version": 1, "apk_sha256": apk_sha,
            "metadata": dict(name="Fixture", author="Test", date="2026-12-01", store_url="https://example.com/app",
                             downloads="Unknown", rating="Unknown", monetization="Not tested"),
            "scope_notes": ["Historical evidence; no fresh runtime verification."],
            "records": {"R1": dict(origin="run/report.md", text="Old observation", sha256=sha(b"Old observation"))},
            "core_functions": [dict(id="CF01", name="Search", priority="Bắt buộc", criteria="Query returns item",
                data_source="Catalog", implementation="Local search", evidence="R1", evidence_ids=["R1"])],
            "screens": [dict(id="O01", name="Search", components="Query and results", captured="2026-11-25",
                origin="run/screen.jpg", quality=80, sha256=sha(self.jpeg), jpeg=base64.b64encode(self.jpeg).decode())]}
        self.value = {"summary": "Search catalog", "flows": [dict(name="Find item", steps=["Home", "Search"],
            status="historical", evidence_ids=["R1"], unknowns=["Offline results"])], "risks": ["Catalog rights"], "questions": ["Which catalog?"]}
        self.kit = self.root / "kit"
        skill = self.kit / "skills/app-analysis"
        (skill / "templates").mkdir(parents=True)
        (skill / "SKILL.md").write_text("Use evidence. Do not invent observations.")
        (skill / "templates/analysis-template.html").write_bytes((Path(__file__).parent / "fixtures/synova-template.html").read_bytes())
        self.input = self.root / "input.json"
        write_json(self.input, self.bundle)
        self.snapshot = prepare(self.kit, self.input, self.root / "snapshot.json")
        self.frozen = json.loads(self.snapshot.read_text(encoding="utf-8"))
        evidence = {"operation": "inspect_android_package", "evidence_id": "ev_fixture",
            "subject": {"digest": {"sha256": apk_sha}}, "normalized_result": {"package_name": "fixture.app"}}
        write_json(self.root / "analysis/rea-report.json", dict(evidence=evidence, scope="static-package-only", apk_sha256=apk_sha, limitations=["Package only"]))

    def test_document_preserves_core_and_publishes_exact_template_with_provenance(self):
        with patch("ach.synova.run_codex", return_value=self.value) as codex:
            document(self.root, "codex", self.snapshot, digest(self.snapshot))
        prompt = codex.call_args.args[2]
        self.assertIn("HISTORICAL", prompt)
        self.assertNotIn(self.bundle["screens"][0]["jpeg"], prompt)
        output = (self.root / "reports/analysis.html").read_text(encoding="utf-8")
        self.assertIn("data:image/jpeg;base64,", output)
        self.assertNotIn("{{", output)
        self.assertIn("1. Tổng quan app mẫu", output)
        self.assertIn("7. Cần leader quyết định", output)
        self.assertIn("Offline results", output)
        self.assertIn("CHỜ DUYỆT", (self.root / "docs/core-functions.md").read_text(encoding="utf-8"))
        self.assertIn("Home → Search", (self.root / "docs/screen-flows.md").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((self.root / "analysis/synova.json").read_text())["bundle_sha256"], digest(self.snapshot))

    def test_current_rea_id_is_a_valid_reference_and_schema_constrains_ids(self):
        self.value["flows"][0]["evidence_ids"] = ["ev_fixture"]
        with patch("ach.synova.run_codex", return_value=self.value) as call:
            document(self.root, "codex", self.snapshot, digest(self.snapshot))
        enum = call.call_args.args[3]["properties"]["flows"]["items"]["properties"]["evidence_ids"]["items"]["enum"]
        self.assertEqual(set(enum), {"R1", "ev_fixture"})
        self.assertNotIn("enum", call.call_args.args[3]["properties"]["flows"]["items"]["properties"]["steps"]["items"])
        self.assertNotIn("enum", call.call_args.args[3]["properties"]["risks"]["items"])
        saved = json.loads((self.root / "analysis/synova-evidence.json").read_text(encoding="utf-8"))
        self.assertIn("ev_fixture", saved["records"])

    def test_tampered_snapshot_and_different_apk_block_before_codex(self):
        expected = digest(self.snapshot)
        self.snapshot.write_text(self.snapshot.read_text(encoding="utf-8") + " ", encoding="utf-8")
        with patch("ach.synova.run_codex") as call, self.assertRaises(HarnessError):
            document(self.root, "codex", self.snapshot, expected)
        call.assert_not_called()
        (self.root / "reference/original.apk").write_bytes(b"other")
        with patch("ach.synova.run_codex") as call, self.assertRaises(HarnessError):
            document(self.root, "codex", self.snapshot, digest(self.snapshot))
        call.assert_not_called()

    def test_record_image_hash_and_duplicate_ids_rejected(self):
        for change in (lambda b: b["records"]["R1"].update(text="altered"),
                       lambda b: b["screens"][0].update(sha256="0" * 64),
                       lambda b: b["core_functions"].append(deepcopy(b["core_functions"][0])),
                       lambda b: b["screens"].append(deepcopy(b["screens"][0]))):
            bundle = deepcopy(self.bundle)
            change(bundle)
            with self.assertRaises(HarnessError):
                validate_bundle(bundle)

    def test_non_jpeg_oversized_and_truncated_frames_rejected(self):
        self.assertEqual(jpeg_dimensions(self.jpeg), (1, 1))
        for image in (b"PNG", self.jpeg[:8], self.jpeg[:7] + b"\x08\x00" + self.jpeg[9:]):
            with self.assertRaises(HarnessError):
                jpeg_dimensions(image)

    def test_unbacked_flow_and_false_runtime_status_rejected(self):
        for field, value in (("evidence_ids", ["invented"]), ("status", "verified_now"), ("steps", ["Home"])):
            result = deepcopy(self.value)
            result["flows"][0][field] = value
            with self.assertRaises(HarnessError):
                validate_response(result, self.bundle)

    def test_active_template_rejected_and_evidence_html_escaped(self):
        self.frozen["core_functions"][0]["name"] = '<script>alert("x")</script>'
        self.value["summary"] = 'Builder.url(...) and @Import are part of the code.'
        output, _, _ = render(self.frozen, self.value)
        self.assertIn("&lt;script&gt;", output)
        for injection in ('<script>bad()</script>', '<img src="https://example.com/track">', '<style>@import "https://example.com";</style>', '<div onclick="bad()">x</div>', '<a href>', '<img src>', '<div style="background:url(test)">'):
            bundle = deepcopy(self.frozen)
            bundle["synova"]["template"]["text"] += injection
            with self.assertRaises(HarnessError):
                render(bundle, self.value)

    def test_trailing_metadata_permitted_only_on_original_manual_jpeg(self):
        from ach.manual_screenshots import image_size
        image=self.root/'original.jpg'
        image.write_bytes(self.jpeg + b'\0trailing data')
        self.assertEqual(image_size(image),(1,1))
        with self.assertRaises(HarnessError):
            jpeg_dimensions(image.read_bytes())
        image.write_bytes(self.jpeg[:-2])
        with self.assertRaises(HarnessError):
            image_size(image)

    def test_approved_scope_survives_runner_archival(self):
        workflow = self.root / "workflow.toml"
        workflow.write_text('[[stages]]\nid="synova"\ncommand=["unused"]\noutputs=["reports/analysis.html", "docs/core-functions.md"]\n')
        project = self.root / "project"
        initialize(project, workflow)
        (project / "docs").mkdir()
        core = project / "docs/core-functions.md"
        core.write_text("Trạng thái: ĐÃ DUYỆT", encoding="utf-8")
        report = project / "reports/analysis.html"
        report.write_text("old report")
        with closing(Project(project)) as state, patch("ach.engine.ProcessTree.start") as start:
            self.assertEqual(state.run(), "FAILED")
            start.assert_not_called()
        self.assertEqual(core.read_text(encoding="utf-8"), "Trạng thái: ĐÃ DUYỆT")
        self.assertEqual(report.read_text(), "old report")
        self.assertFalse(list((project / "logs").glob("*/prev")))

    def test_bad_codex_result_does_not_publish_outputs(self):
        bad = deepcopy(self.value)
        bad["flows"][0]["evidence_ids"] = ["invented"]
        with patch("ach.synova.run_codex", return_value=bad), self.assertRaises(HarnessError):
            document(self.root, "codex", self.snapshot, digest(self.snapshot))
        self.assertFalse((self.root / "reports/analysis.html").exists())


if __name__ == "__main__":
    unittest.main()
