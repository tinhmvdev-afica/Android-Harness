import json
from pathlib import Path
import subprocess
import os
import sys
import time
import tempfile
import unittest
from unittest.mock import patch

from ach.engine import HarnessError, digest, load_workflow
from ach.integrations import analyze, configure, document, documentation_input, evidence_from_cli, validate_document, run_codex, codex_process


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

    def test_doctor_requires_resolvable_codex_binary(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from ach.cli import main
        shim = str(self.root / "codex.cmd")
        binaries = {"codex": shim, "codex.cmd": shim}
        with patch("shutil.which", side_effect=binaries.get), patch("ach.integrations.rea_tools",return_value={}), patch("ach.apktool.settings",return_value={}):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main(["doctor","--require","codex"]),1)
            report = json.loads(output.getvalue())
            self.assertIsNone(report["tools"]["codex"])
            self.assertIn("codex_windows_adapter",report["errors"])
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["doctor"]),0)
                binaries["codex.exe"] = str(self.root / "codex.exe")
                self.assertEqual(main(["doctor","--require","codex"]),0)

    def test_interrupted_checkpoint_write_can_resume_from_previous_json(self):
        from ach.integrations import write_json_atomic
        path = self.root / "analysis/data-model-work.json"
        write_json_atomic(path, {"records":[1]})
        def interrupted(temp, value):
            temp.write_text('{"records":[')
            raise KeyboardInterrupt()
        with patch("ach.integrations.write_json",side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            write_json_atomic(path, {"records":[1,2]})
        self.assertEqual(json.loads(path.read_text()), {"records":[1]})
        write_json_atomic(path, {"records":[1,2]})
        self.assertEqual(json.loads(path.read_text()), {"records":[1,2]})

    def response(self):
        return {"scope": "static-package-only", "apk_sha256": self.sha, "evidence_id": "ev_test",
                "markdown": "# Package analysis\n" + "Observed declarations only. " * 10,
                "unknowns": ["Business behavior is not established."]}

    def test_rea_success_and_provenance(self):
        def run(command, logs, **kwargs):
            self.assertIn("inspect-android-package", command)
            self.assertEqual(kwargs["env"]["REA_JADX_MCP_JAR"], "jar")
            (logs / "stdout.json").write_text(json.dumps(self.evidence))
            return 0
        with patch("ach.integrations.run_rea_cli", side_effect=run):
            analyze(self.root, "node", "entry", "jdk", "jar")
        report = json.loads((self.root / "analysis/rea-report.json").read_text())
        self.assertEqual(report["apk_sha256"], self.sha)
        self.assertEqual(report["evidence"], self.evidence)

    def test_rea_wrong_digest_is_not_success(self):
        self.evidence["subject"]["digest"]["sha256"] = "0" * 64
        def run(command, logs, **kwargs):
            (logs / "stdout.json").write_text(json.dumps(self.evidence))
            return 0
        with patch("ach.integrations.run_rea_cli", side_effect=run), self.assertRaises(HarnessError):
            analyze(self.root, "node", "entry", "jdk", "jar")
        self.assertFalse((self.root / "analysis/rea-report.json").exists())

    def test_rea_v2_provenance_preserves_raw_evidence_and_rejects_ambiguous_identity(self):
        from ach.integrations import evidence_apk_sha
        self.evidence.update(evidence_format=2,subject={'identity':{'kind':'file','format':'apk','sha256':self.sha,'selection':None}})
        self.assertEqual(documentation_input(self.report)['apk_sha256'],self.sha)
        for field,value in [('sha256','wrong'),('kind','process'),('format','dex'),('selection',{'member':'classes.dex'})]:
            with self.subTest(field=field):
                bad=json.loads(json.dumps(self.evidence));bad['subject']['identity'][field]=value
                with self.assertRaises(HarnessError): evidence_apk_sha(bad)
        self.evidence['subject']['digest']={'sha256':'0'*64}
        with self.assertRaisesRegex(HarnessError,'conflicting'): evidence_apk_sha(self.evidence)
        self.evidence['evidence_format']=99
        with self.assertRaisesRegex(HarnessError,'Unsupported'): evidence_apk_sha(self.evidence)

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
        with patch("ach.integrations.codex_process", side_effect=run):
            document(self.root, "codex")
        markdown = (self.root / "analysis/core-functions.md").read_text(encoding="utf-8")
        self.assertIn("CHỜ DUYỆT", markdown)
        self.assertIn(self.sha, markdown)

    def test_codex_failure_preserves_logs_without_publishing_output(self):
        self.store_report()
        with patch("ach.integrations.codex_process", return_value=subprocess.CompletedProcess([], 1)), self.assertRaises(HarnessError):
            document(self.root, "codex")
        self.assertFalse((self.root / "analysis/core-functions.md").exists())
        self.assertEqual(len(list((self.root / "logs").glob("codex-*/prompt.txt"))), 1)

    def test_observer_effort_is_an_explicit_cli_override(self):
        def run(command, **kwargs):
            self.assertIn('model_reasoning_effort="medium"', command)
            Path(command[command.index('--output-last-message')+1]).write_text('{}')
            return subprocess.CompletedProcess(command, 0)
        with patch('ach.integrations.codex_process', side_effect=run):
            self.assertEqual(run_codex(self.root, 'codex', 'inspect', {}, effort='medium'), {})

    def test_only_malformed_response_file_is_a_repairable_draft(self):
        from ach.integrations import InvalidDraft
        def malformed(command, **kwargs):
            Path(command[command.index('--output-last-message')+1]).write_text('{')
            return subprocess.CompletedProcess(command,0)
        with patch('ach.integrations.codex_process',side_effect=malformed), self.assertRaises(InvalidDraft):
            run_codex(self.root,'codex','inspect',{})
        with patch('ach.integrations.codex_process',return_value=subprocess.CompletedProcess([],0)), self.assertRaises(FileNotFoundError):
            run_codex(self.root,'codex','inspect',{})

    def test_model_override_is_local_to_the_harness_command(self):
        def run(command, **kwargs):
            self.assertEqual(command[command.index('--model')+1], 'gpt-6.2-sol')
            self.assertIn('--ignore-user-config',command)
            self.assertNotIn('--ignore-rules',command)
            Path(command[command.index('--output-last-message')+1]).write_text('{}')
            return subprocess.CompletedProcess(command,0)
        with patch.dict(os.environ,{'ACH_CODEX_MODEL':'gpt-6.2-sol'}), patch('ach.integrations.codex_process',side_effect=run):
            run_codex(self.root, 'codex', 'inspect', {}, effort='medium')
        timing = json.loads(next((self.root/'logs').glob('codex-*/timing.json')).read_text())
        self.assertEqual(timing['model'], 'gpt-6.2-sol')

    def test_capacity_retry_stops_promptly_without_replaying_the_request(self):
        script = "import sys,time;sys.stderr.write('2026-12-01T08:20:44Z WARN codex_core::responses_retry: sampling_error=Selected model is at capacity\\n');sys.stderr.flush();time.sleep(30)"
        started=time.monotonic()
        with (self.root/'stdout.log').open('wb') as out, (self.root/'stderr.log').open('wb') as err:
            with self.assertRaisesRegex(HarnessError, 'capacity'):
                codex_process([sys.executable,'-c',script],input=b'one request',stdout=out,stderr=err,timeout=10)
        self.assertLess(time.monotonic()-started,5)

    def test_json_calls_use_fresh_cwd_without_parent_session_or_tools(self):
        contexts=[]
        def run(command, **kwargs):
            context=Path(command[command.index('--cd')+1])
            self.assertEqual(command[0], 'codex' if not contexts else os.path.abspath('tools/codex'))
            contexts.append(context)
            self.assertEqual(str(context),kwargs['cwd'])
            self.assertTrue(context.is_dir())
            self.assertFalse(context.is_relative_to(self.root))
            self.assertIn('--ephemeral',command)
            self.assertIn('--ignore-user-config',command)
            self.assertNotIn('--ignore-rules',command)
            self.assertIn('shell_tool',command)
            for key in ('CODEX_APP_TOOLS_PIPE_PATH','CODEX_SESSION_ID','CODEX_THREAD_ID'):
                self.assertNotIn(key,kwargs['env'])
            Path(command[command.index('--output-last-message')+1]).write_text('{}')
            return subprocess.CompletedProcess(command,0)
        with patch('ach.integrations.codex_process',side_effect=run):
            run_codex(self.root,'codex','ordinary JSON call',{})
            run_codex(self.root,'tools/codex','role two',{},isolated_context=True)
        self.assertNotEqual(contexts[0],contexts[1])
        self.assertTrue(all(not p.exists() for p in contexts))

    def test_isolated_context_inherits_model_from_codex_config_unless_overridden(self):
        codex_home = self.root / "codex_home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text('model = "gpt-6.1-sol"\n[mcp_servers.rea]\ncommand = "node"\n', encoding="utf-8")
        commands = []
        def run(command, **kwargs):
            commands.append(list(command))
            Path(command[command.index('--output-last-message')+1]).write_text('{}')
            return subprocess.CompletedProcess(command, 0)
        env = dict(os.environ, CODEX_HOME=str(codex_home))
        env.pop("ACH_CODEX_MODEL", None)
        with patch.dict(os.environ, env, clear=True), patch('ach.integrations.codex_process', side_effect=run):
            run_codex(self.root, 'codex', 'inherit configured model', {})
        self.assertIn('--ignore-user-config', commands[0])
        self.assertEqual(commands[0][commands[0].index('--model')+1], 'gpt-6.1-sol')
        timing = json.loads(next((self.root/'logs').glob('codex-*/timing.json')).read_text())
        self.assertEqual(timing['model'], 'gpt-6.1-sol')
        with patch.dict(os.environ, dict(env, ACH_CODEX_MODEL='gpt-6.2-sol'), clear=True), patch('ach.integrations.codex_process', side_effect=run):
            run_codex(self.root, 'codex', 'override configured model', {})
        self.assertEqual(commands[1][commands[1].index('--model')+1], 'gpt-6.2-sol')
        missing_home = self.root / "missing_home"
        with patch.dict(os.environ, dict(env, CODEX_HOME=str(missing_home)), clear=True), patch('ach.integrations.codex_process', side_effect=run):
            run_codex(self.root, 'codex', 'fallback inherited', {})
        self.assertNotIn('--model', commands[2])
        timings = sorted((self.root/'logs').glob('codex-*/timing.json'), key=lambda p: p.stat().st_mtime)
        self.assertEqual(json.loads(timings[-1].read_text())['model'], 'inherited')

    def test_codex_process_passes_prompt_stdin_through_owned_process_tree(self):
        with (self.root/'stdout.log').open('wb') as out,(self.root/'stderr.log').open('wb') as err:
            result=codex_process([sys.executable,'-c','import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())'],input=b'exact prompt',stdout=out,stderr=err,timeout=10)
        self.assertEqual(result.returncode,0)
        self.assertEqual((self.root/'stdout.log').read_bytes(),b'exact prompt')

    def test_changed_apk_blocks_codex_call(self):
        self.store_report()
        (self.root / "reference/original.apk").write_bytes(b"changed")
        with patch("ach.integrations.codex_process") as run, self.assertRaises(HarnessError):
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
