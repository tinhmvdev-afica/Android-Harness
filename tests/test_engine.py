from contextlib import closing, contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import os
import time
import sqlite3
from ach.process import ProcessTree

from ach.engine import HarnessError, Project, initialize, load_workflow, project_lock


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "project with spaces"

    def make(self, code=None, timeout=5):
        workflow = self.base / "workflow.toml"
        code = code or "from pathlib import Path; Path('analysis/out.txt').write_text('result')"
        workflow.write_text(f'''[[stages]]
id = "analysis"
command = {json.dumps([sys.executable, '-c', code])}
outputs = ["analysis/out.txt"]
timeout = {timeout}
checkpoint = true

[[stages]]
id = "finish"
command = {json.dumps([sys.executable, '-c', "from pathlib import Path; Path('reports/out.txt').write_text('finished')"])}
outputs = ["reports/out.txt"]
checkpoint = false
''', encoding="utf-8")
        initialize(self.root, workflow)
        return workflow

    @contextmanager
    def project(self):
        project = Project(self.root)
        try:
            yield project
        finally:
            project.close()

    def test_checkpoint_persists_and_resume_skips_completed(self):
        self.make()
        with self.project() as p:
            self.assertEqual(p.run(), "WAITING_APPROVAL")
        with self.project() as p:
            self.assertEqual(p.run(), "WAITING_APPROVAL")
            p.decide("analysis", True, "Reviewed")
            self.assertEqual(p.run(), "COMPLETED")
            self.assertEqual(p.run(), "COMPLETED")
            self.assertEqual(len(p.report()["attempts"]), 2)

    def test_changed_artifact_invalidates_downstream(self):
        self.make()
        with self.project() as p:
            p.run()
            p.decide("analysis", True, "Reviewed")
            p.run()
            (self.root / "analysis/out.txt").write_text("changed")
            with self.assertRaises(HarnessError):
                p.run()
            self.assertEqual([r["state"] for r in p.rows()], ["BLOCKED", "PENDING"])

    def test_cannot_approve_changed_artifact(self):
        self.make()
        with self.project() as p:
            p.run()
            (self.root / "analysis/out.txt").unlink()
            with self.assertRaises(HarnessError):
                p.decide("analysis", True, "review")

    def test_failure_reject_and_explicit_retry(self):
        self.make()
        with self.project() as p:
            p.run()
            p.decide("analysis", False, "Revise output")
            self.assertEqual(p.run(), "REJECTED")
            p.retry("analysis", "Checked outputs")
            self.assertEqual(p.run(), "WAITING_APPROVAL")

    def test_nonzero_and_missing_output_fail(self):
        self.make("raise SystemExit(7)")
        with self.project() as p:
            self.assertEqual(p.run(), "FAILED")
            self.assertEqual(p.report()["attempts"][0]["exit_code"], 7)

    def test_zero_exit_without_output_is_failure(self):
        self.make("pass")
        with self.project() as p:
            self.assertEqual(p.run(), "FAILED")
            self.assertIn("Missing", p.rows()[0]["message"])

    def test_timeout_is_failure(self):
        self.make("import time; time.sleep(30)", timeout=0.1)
        with self.project() as p:
            self.assertEqual(p.run(), "FAILED")
            self.assertEqual(p.rows()[0]["state"], "FAILED")
            self.assertIn("timed out", p.rows()[0]["message"])

    def test_interrupted_stage_requires_reconciliation(self):
        self.make()
        with self.project() as p:
            with p.db:
                p.state("analysis", "RUNNING")
            with self.assertRaises(HarnessError):
                p.run()
            self.assertEqual(p.rows()[0]["state"], "BLOCKED")
            p.retry("analysis", "Confirmed no orphan process and inspected outputs")
            self.assertEqual(p.run(), "WAITING_APPROVAL")

    def test_workflow_edit_is_rejected(self):
        self.make()
        with (self.root / "workflow.toml").open("a") as file:
            file.write("\n# edit")
        with self.project() as p:
            with self.assertRaises(HarnessError):
                p.run()

    def test_lock_excludes_second_process(self):
        self.make()
        with project_lock(self.root):
            result = subprocess.run([sys.executable, "-m", "ach", "run", str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Another harness", result.stderr)

    def test_init_never_overwrites_existing_project(self):
        workflow = self.make()
        with self.assertRaises(FileExistsError):
            initialize(self.root, workflow)

    def test_invalid_workflow_and_apk(self):
        workflow = self.base / "bad.toml"
        workflow.write_text('[[stages]]\nid="bad"\noutputs=["../escape"]')
        with self.assertRaises(HarnessError):
            load_workflow(workflow)
        workflow.write_text('[[stages]]\nid="ok"\ncommand=["unused"]\noutputs=["result.txt"]')
        apk = self.base / "bad.apk"
        apk.write_text("not an APK")
        with self.assertRaises(HarnessError):
            initialize(self.root, workflow, apk)
        self.assertFalse(self.root.exists())

    def test_unknown_stage_fields_are_rejected(self):
        workflow = self.base / "bad.toml"
        workflow.write_text('[[stages]]\nid="example"\noutputs=["out.txt"]\ndepends_on=["missing"]')
        with self.assertRaises(HarnessError):
            load_workflow(workflow)

    def test_no_approval_for_pending_stage(self):
        self.make()
        with self.project() as p:
            with self.assertRaises(HarnessError):
                p.decide("analysis", True, "review")

    def test_reserved_output_is_rejected_before_execution(self):
        workflow = self.base / "bad.toml"
        workflow.write_text('[[stages]]\nid="example"\ncommand=["unused"]\noutputs=["reference/original.apk"]')
        with self.assertRaises(HarnessError):
            initialize(self.root, workflow)
        self.assertFalse(self.root.exists())

    def workflow(self, stages):
        path = self.base / "custom.toml"
        path.write_text("\n".join("[[stages]]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in s.items()) for s in stages))
        return path

    def stage(self, sid="example", code="pass", outputs=None, **extra):
        return dict(id=sid, command=[sys.executable, "-c", code], outputs=outputs or [f"reports/{sid}.txt"], **extra)

    def test_duplicate_alias_and_reserved_paths_rejected_at_init(self):
        for outputs in (["reports/a", "reports/../reports/a"], ["LOGS/x"], ["Reference/x"],
                        ["state.sqlite3-wal"], ["STATE.SQLITE3-journal"]):
            with self.subTest(outputs=outputs):
                with self.assertRaises(HarnessError):
                    initialize(self.root, self.workflow([self.stage(outputs=outputs)]))
                self.assertFalse(self.root.exists())
        with self.assertRaises(HarnessError):
            initialize(self.root, self.workflow([self.stage("a", outputs=["reports/a"]), self.stage("b", outputs=["reports/A"])]))

    def test_empty_command_fails_before_workspace_creation(self):
        stage = self.stage()
        stage["command"] = []
        with self.assertRaises(HarnessError):
            initialize(self.root, self.workflow([stage]))
        self.assertFalse(self.root.exists())

    def test_partial_outputs_cannot_reuse_old_file(self):
        workflow = self.workflow([self.stage(code="from pathlib import Path; Path('reports/a').write_text('new')", outputs=["reports/a", "reports/b"])])
        initialize(self.root, workflow)
        for name in ("a", "b"):
            (self.root / "reports" / name).write_text("old")
        with self.project() as p:
            self.assertEqual(p.run(), "FAILED")
            attempt = p.report()["attempts"][0]
            backup = (self.root / attempt["log"]).parent / "prev/reports/b"
            self.assertEqual(backup.read_text(), "old")
            self.assertFalse((self.root / "reports/b").exists())
            self.assertIn("Missing", (self.root / attempt["log"]).read_text())

    def test_init_copy_failure_leaves_no_partial_workspace(self):
        workflow = self.workflow([self.stage()])
        with patch("ach.engine.shutil.copyfile", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                initialize(self.root, workflow)
        self.assertFalse(self.root.exists())
        self.assertFalse(list(self.base.glob(".*-init-*")))
        initialize(self.root, workflow)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "ach", *map(str, args)], capture_output=True, text=True, timeout=20)

    def test_cli_end_to_end_and_concurrent_readers(self):
        workflow = self.workflow([self.stage(code="from pathlib import Path; Path('reports/example.txt').write_text('ok')")])
        for args in (("init", self.root, "--workflow", workflow), ("run", self.root)):
            self.assertEqual(self.cli(*args).returncode, 0)
        with project_lock(self.root):
            self.assertIn("WAITING_APPROVAL", self.cli("status", self.root).stdout)
            result = self.cli("report", self.root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["stages"][0]["state"], "WAITING_APPROVAL")
        self.assertEqual(self.cli("approve", self.root, "example", "--note", "reviewed").returncode, 0)
        self.assertEqual(self.cli("resume", self.root).stdout.strip(), "COMPLETED")
        with self.project() as p:
            decisions = [e for e in p.report()["events"] if e["action"] == "APPROVE"]
            self.assertEqual(len(decisions), 1)
            self.assertTrue(decisions[0]["actor"])

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.root / "source"), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def source_project(self):
        stages = []
        for n in (1, 2):
            code = ("from pathlib import Path; import subprocess; "
                    f"Path('source/shared.txt').write_text('feature {n}'); "
                    "subprocess.run(['git','-C','source','add','shared.txt'],check=True); "
                    f"subprocess.run(['git','-C','source','commit','-m','feature {n}'],check=True); "
                    f"Path('reports/f{n}.txt').write_text('feature {n} report')")
            stages.append(self.stage(f"f{n}", code, [f"reports/f{n}.txt"], source_git="source"))
        initialize(self.root, self.workflow(stages))
        self.git("init")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "ACH Test")

    def test_shared_source_changes_across_features_preserve_approval(self):
        self.source_project()
        with self.project() as p:
            self.assertEqual(p.run(), "WAITING_APPROVAL")
            first = json.loads(p.rows()[0]["source_snapshot"])["commit"]
            p.decide("f1", True, "reviewed source")
            self.assertEqual(p.run(), "WAITING_APPROVAL")
            self.assertNotEqual(first, json.loads(p.rows()[1]["source_snapshot"])["commit"])
            p.decide("f2", True, "reviewed next feature")
            self.assertEqual(p.run(), "COMPLETED")
            self.assertEqual((self.root / "source/shared.txt").read_text(), "feature 2")
            self.git("checkout", "--orphan", "rewritten")
            self.git("commit", "-m", "unrelated history")
            with self.assertRaises(HarnessError):
                p.run()
            self.assertEqual(p.rows()[0]["state"], "BLOCKED")

    def test_dirty_source_cannot_be_approved(self):
        self.source_project()
        with self.project() as p:
            p.run()
            (self.root / "source/shared.txt").write_text("unreviewed")
            with self.assertRaises(HarnessError):
                p.decide("f1", True, "must fail")

    def test_ctrl_c_records_failure_and_reaps_process(self):
        self.make("import time; time.sleep(30)")
        original = subprocess.Popen.wait
        calls = []

        def interrupt_once(process, *args, **kwargs):
            calls.append(process)
            if len(calls) == 1:
                raise KeyboardInterrupt
            return original(process, *args, **kwargs)

        with self.project() as p, patch.object(subprocess.Popen, "wait", interrupt_once):
            with self.assertRaises(KeyboardInterrupt):
                p.run()
            self.assertEqual(p.rows()[0]["state"], "FAILED")
            self.assertIsNotNone(calls[0].poll())
            self.assertIn("Interrupted", p.rows()[0]["message"])

    def test_success_terminates_grandchild_before_hashing(self):
        heartbeat = "import time; from pathlib import Path\nfor n in range(600):\n Path('heartbeat').write_text(str(n)); time.sleep(0.05)"
        child = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{heartbeat!r}]); time.sleep(30)"
        code = (f"import subprocess,sys,time; from pathlib import Path; subprocess.Popen([sys.executable,'-c',{child!r}])\n"
                "deadline=time.monotonic()+10\n"
                "while not Path('heartbeat').exists():\n"
                " assert time.monotonic()<deadline; time.sleep(0.01)\n"
                "Path('analysis/out.txt').write_text('done')")
        self.make(code, timeout=15)
        with self.project() as p:
            self.assertEqual(p.run(), "WAITING_APPROVAL")
            heartbeat_path = self.root / "heartbeat"
            value = heartbeat_path.read_bytes()
            time.sleep(0.2)
            self.assertEqual(heartbeat_path.read_bytes(), value)

    def test_cleanup_failure_preserves_original_error(self):
        self.make("raise SystemExit(9)")
        original = ProcessTree.stop

        def cleanup_with_error(tree):
            original(tree)
            return "simulated cleanup failure"

        with self.project() as p, patch.object(ProcessTree, "stop", cleanup_with_error):
            self.assertEqual(p.run(), "BLOCKED")
            self.assertIn("exited 9", p.rows()[0]["message"])
            self.assertIn("cleanup failure", p.rows()[0]["message"])

    def test_legacy_schema_migrates_without_losing_history(self):
        self.make()
        with closing(sqlite3.connect(self.root / "state.sqlite3")) as db, db:
            db.execute("ALTER TABLE stages DROP COLUMN source_snapshot")
            db.execute("ALTER TABLE events DROP COLUMN source_snapshot")
            db.execute("ALTER TABLE events DROP COLUMN actor")
            db.execute("DELETE FROM metadata WHERE key='schema_version'")
        with self.project() as p:
            self.assertEqual(p.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], "2")
            self.assertEqual(p.run(), "WAITING_APPROVAL")

    def test_cleanup_race_and_wait_timeout_do_not_escape(self):
        tree = ProcessTree()
        tree.process = Mock(pid=123, stdin=None)
        tree.process.poll.return_value = 0
        tree.process.wait.side_effect = subprocess.TimeoutExpired("fake", 10)
        with patch("ach.process.os.killpg", side_effect=ProcessLookupError, create=True), patch("ach.process.signal.SIGKILL", 9, create=True):
            error = tree.stop()
        self.assertIn("process reap", error)
        self.assertNotIn("tree termination", error)

    def test_read_status_while_attempt_is_running(self):
        self.make("import time; from pathlib import Path; time.sleep(2); Path('analysis/out.txt').write_text('ok')")
        runner = subprocess.Popen([sys.executable, "-m", "ach", "run", str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while True:
                with closing(Project(self.root, readonly=True)) as p:
                    state = p.rows()[0]["state"]
                if state == "RUNNING":
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            result = self.cli("status", self.root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("RUNNING", result.stdout)
        finally:
            stdout, stderr = runner.communicate(timeout=15)
        self.assertEqual(runner.returncode, 0, stderr)


    def test_missing_or_malformed_recorded_hashes_block_review(self):
        self.make()
        with self.project() as p:
            (self.root/'analysis/out.txt').write_text('output')
            for bad in (None, '{bad json'):
                with p.db:
                    p.db.execute("UPDATE stages SET state='WAITING_APPROVAL', artifacts=? WHERE id='analysis'",(bad,))
                with self.assertRaisesRegex(HarnessError,'artifacts changed'):
                    p.decide('analysis',True,'review')
                self.assertEqual(p.rows()[0]['state'],'BLOCKED')


if __name__ == "__main__":
    unittest.main()
