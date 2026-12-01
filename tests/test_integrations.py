import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ach.engine import HarnessError, digest, load_workflow
from ach.integrations import analyze, configure, document, documentation_input, evidence_from_cli, validate_document, run_codex


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("reference", "analysis", "logs"):
            (self.root / name).mkdir()
        (self.root / "reference/original.apk").write_bytes(b"test-only APK bytes")
        self.sha = digest(self.root / "reference/original.apk")
        self.evidence = {"operation": "inspect_android_package", "evidence_id": "ev_test",
                         "subject": {"digest": {"sha256": self.sha}}, "limitations": ["Static only"],
                         "normalized_result": {"package_name": "test.example", "manifest": {"text": "private metadata"},
                            "permissions": [], "components": {"items": [{"name": "test.Main", "meta_data": {"api_key": "private"}}], "limitations": []}}}
        self.report = {"scope": "static-package-only", "apk_sha256": self.sha, "limitations": ["No split coverage"], "evidence": self.evidence}

    def store_report(self):
        (self.root / "analysis/rea-report.json").write_text(json.dumps(self.report), encoding="utf-8")

    def response(self):
        return {"scope": "static-package-only", "apk_sha256": self.sha, "evidence_id": "ev_test",
                "markdown": "# Package analysis\n" + "Observed declarations only. " * 10,
                "unknowns": ["Business behavior is not established."]}

    def test_rea_success_and_provenance(self):
        def run(command, **kwargs):
            self.assertIn("inspect-android-package", command)
            self.assertEqual(kwargs["env"]["REA_JADX_MCP_JAR"], "jar")
            kwargs["stdout"].write(json.dumps(self.evidence).encode())
            return subprocess.CompletedProcess(command, 0)
        with patch("ach.integrations.subprocess.run", side_effect=run):
            analyze(self.root, "node", "entry", "jdk", "jar")
        report = json.loads((self.root / "analysis/rea-report.json").read_text())
        self.assertEqual(report["apk_sha256"], self.sha)
        self.assertEqual(report["evidence"], self.evidence)

    def test_rea_wrong_digest_is_not_success(self):
        self.evidence["subject"]["digest"]["sha256"] = "0" * 64
        def run(command, **kwargs):
            kwargs["stdout"].write(json.dumps(self.evidence).encode())
            return subprocess.CompletedProcess(command, 0)
        with patch("ach.integrations.subprocess.run", side_effect=run), self.assertRaises(HarnessError):
            analyze(self.root, "node", "entry", "jdk", "jar")
        self.assertFalse((self.root / "analysis/rea-report.json").exists())

    def test_error_envelope_and_null_package_rejected(self):
        for value in ({"error": "provider unavailable"}, {"success": False, "data": self.evidence}):
            with self.assertRaises(HarnessError):
                evidence_from_cli(value)
        self.evidence["normalized_result"]["package_name"] = None
        with self.assertRaises(HarnessError):
            evidence_from_cli(self.evidence)

    def test_codex_projection_omits_raw_manifest_and_metadata(self):
        source = documentation_input(self.report)
        serialized = json.dumps(source)
        self.assertNotIn("private", serialized)
        self.assertIn("test.Main", serialized)
        self.assertIn("No split coverage", serialized)

    def test_document_response_requires_matching_evidence_and_unknowns(self):
        source = documentation_input(self.report)
        for key, value in (("evidence_id", "wrong"), ("apk_sha256", "wrong"), ("unknowns", []), ("markdown", "")):
            response = self.response()
            response[key] = value
            with self.subTest(key=key), self.assertRaises(HarnessError):
                validate_document(response, source)

    def test_codex_document_creation_with_readonly_sandbox(self):
        self.store_report()
        def run(command, **kwargs):
            self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)
            self.assertIn(b"untrusted data", kwargs["input"])
            output = Path(command[command.index("--output-last-message") + 1])
            output.write_text(json.dumps(self.response()), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0)
        with patch("ach.integrations.subprocess.run", side_effect=run):
            document(self.root, "codex")
        markdown = (self.root / "analysis/core-functions.md").read_text(encoding="utf-8")
        self.assertIn("CHỜ DUYỆT", markdown)
        self.assertIn(self.sha, markdown)

    def test_codex_failure_preserves_logs_without_publishing_output(self):
        self.store_report()
        with patch("ach.integrations.subprocess.run", return_value=subprocess.CompletedProcess([], 1)), self.assertRaises(HarnessError):
            document(self.root, "codex")
        self.assertFalse((self.root / "analysis/core-functions.md").exists())
        self.assertEqual(len(list((self.root / "logs").glob("codex-*/prompt.txt"))), 1)

    def test_observer_effort_is_an_explicit_cli_override(self):
        def run(command, **kwargs):
            self.assertEqual(command[command.index('-c')+1], 'model_reasoning_effort="medium"')
            Path(command[command.index('--output-last-message')+1]).write_text('{}')
            return subprocess.CompletedProcess(command, 0)
        with patch('ach.integrations.subprocess.run', side_effect=run):
            self.assertEqual(run_codex(self.root, 'codex', 'inspect', {}, effort='medium'), {})

    def test_changed_apk_blocks_codex_call(self):
        self.store_report()
        (self.root / "reference/original.apk").write_bytes(b"changed")
        with patch("ach.integrations.subprocess.run") as run, self.assertRaises(HarnessError):
            document(self.root, "codex")
        run.assert_not_called()

    def test_configure_generates_valid_workflow_without_overwrite(self):
        jdk = self.root / "jdk/bin"
        jdk.mkdir(parents=True)
        for path in (jdk / "java.exe", jdk / "javac.exe", self.root / "node.exe", self.root / "rea.mjs", self.root / "jadx.jar"):
            path.touch()
        config = self.root / "config.toml"
        config.write_text('[mcp_servers.rea]\ncommand=' + json.dumps(str(self.root / "node.exe")) + '\nargs=' + json.dumps([str(self.root / "rea.mjs"), "mcp"]) + '\n[mcp_servers.rea.env]\nJAVA_HOME=' + json.dumps(str(jdk.parent)) + '\nREA_JADX_MCP_JAR=' + json.dumps(str(self.root / "jadx.jar")))
        output = self.root / "workflow.toml"
        with patch("ach.integrations.shutil.which", return_value="codex.exe"):
            configure(output, config)
            with self.assertRaises(FileExistsError):
                configure(output, config)
        stages = load_workflow(output)
        self.assertEqual([s["id"] for s in stages], ["apk-analysis", "documentation"])
        self.assertTrue(stages[-1]["checkpoint"])
        frozen = self.root / "synova.evidence.json"
        frozen.write_text('{}')
        synova_workflow = self.root / "synova.toml"
        with patch("ach.integrations.shutil.which", return_value="codex.exe"), patch("ach.synova.prepare", return_value=frozen):
            configure(synova_workflow, config, synova_root=self.root, evidence_bundle=self.root / "bundle.json")
        stages = load_workflow(synova_workflow)
        self.assertEqual(stages[-1]["id"], "synova-documentation")
        self.assertIn(digest(frozen), stages[-1]["command"])
        self.assertIn("reports/analysis.html", stages[-1]["outputs"])
        self.assertIn("docs/core-functions.md", stages[-1]["outputs"])
        self.assertIn("docs/screen-flows.md", stages[-1]["outputs"])


if __name__ == "__main__":
    unittest.main()
