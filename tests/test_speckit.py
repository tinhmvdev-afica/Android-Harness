from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ach.cli import main
from ach.engine import Project, digest, initialize
from ach.speckit import FOLDER, MODEL, RECEIPT, REPORTS, SKILLS


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        workflow = self.root.parent / "workflow.toml"
        workflow.write_text('[[stages]]\nid="synova-export"\ncommand=["unused"]\noutputs='
                            + json.dumps(REPORTS) + '\ncheckpoint=true\n', encoding="utf-8")
        initialize(self.root, workflow)
        for name in (*REPORTS, MODEL):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        (self.root / REPORTS[-1]).write_text(json.dumps({"inputs": [
            {"path": MODEL, "sha256": digest(self.root / MODEL)}]}), encoding="utf-8")
        with closing(Project(self.root)) as db, db.db:
            db.state("synova-export", "WAITING_APPROVAL", artifacts=db.artifacts(db.workflow()[0]))

    def run_cli(self, command, *args):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return main([command, str(self.root), *args])

    def approve(self):
        self.assertEqual(self.run_cli("approve", "synova-export", "--note", "fixture review"), 0)

    def init_kit(self, argv, *, cwd, timeout):
        self.assertIn("--non-interactive", argv)
        self.assertEqual(argv[argv.index("--integration") + 1], "codex")
        kit = Path(cwd) / "kit"
        for name in [".specify/memory/constitution.md", *(f".agents/skills/speckit-{s}/SKILL.md" for s in SKILLS)]:
            path = kit / name
            path.parent.mkdir(parents=True)
            path.write_text("template", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    def test_handoff_requires_review_and_preserves_user_work(self):
        with patch("ach.speckit.shutil.which", return_value="specify"), patch(
                "ach.speckit.capture_tree", side_effect=self.init_kit) as cli:
            self.assertEqual(self.run_cli("start-speckit"), 1)
            cli.assert_not_called()
            self.approve()
            self.assertEqual(self.run_cli("start-speckit"), 0)
            target = self.root / FOLDER
            self.assertEqual(digest(target / "synova" / MODEL), digest(self.root / MODEL))
            constitution = target / ".specify/memory/constitution.md"
            self.assertEqual(constitution.read_text(), "template")
            constitution.write_text("project principles")
            (target / "AGENTS.md").write_text("user instructions")
            self.assertEqual(self.run_cli("start-speckit"), 0)
            self.assertEqual(cli.call_count, 1)
            self.assertEqual(constitution.read_text(), "project principles")
            self.assertEqual((target / "AGENTS.md").read_text(), "user instructions")
            with closing(Project(self.root, readonly=True)) as project:
                events = project.db.execute("SELECT COUNT(*) FROM events WHERE action='SPECKIT_HANDOFF'").fetchone()[0]
                self.assertEqual(events, 1)
            (target / "synova" / REPORTS[0]).write_text("changed copy")
            self.assertEqual(self.run_cli("start-speckit"), 1)
            self.assertEqual((target / "synova" / REPORTS[0]).read_text(), "changed copy")

    def test_unbound_or_modified_data_and_existing_directory(self):
        self.approve()
        model = self.root / MODEL
        model.write_text("changed")
        self.assertEqual(self.run_cli("start-speckit"), 1)
        model.write_text("fixture")
        target = self.root / FOLDER
        target.mkdir()
        (target / "my-spec.md").write_text("keep")
        self.assertEqual(self.run_cli("start-speckit"), 1)
        self.assertEqual((target / "my-spec.md").read_text(), "keep")
        self.assertFalse((self.root / RECEIPT).exists())

    def test_failed_initialization_can_be_retried(self):
        self.approve()
        with patch("ach.speckit.shutil.which", return_value="specify"), patch("ach.speckit.capture_tree",
                return_value=subprocess.CompletedProcess([], 1, b"", b"failed")):
            self.assertEqual(self.run_cli("start-speckit"), 1)
        self.assertFalse((self.root / FOLDER).exists())
        with patch("ach.speckit.shutil.which", return_value="specify"), patch("ach.speckit.capture_tree", side_effect=self.init_kit):
            self.assertEqual(self.run_cli("start-speckit"), 0)

    def test_reuse_json_lists_without_copying_and_transfers_selected_split_bytes(self):
        raw = self.root / "assets/split-catalog"
        raw.parent.mkdir()
        raw.write_bytes(b'\xef\xbb\xbf[ { "id": 7 } ]\r\n')
        catalog = self.root / "analysis/assets.json"
        selected = dict(id="AS000007", apk="reference/apks/lang.apk", member="assets/catalog.data",
                        path="assets/split-catalog", kind="json", status="extracted", bytes=raw.stat().st_size,
                        sha256=digest(raw), inspection={"status": "structure_only"})
        opaque = dict(selected, id="AS000008", member="assets/archive.json", inspection={"status": "not_parsed"})
        catalog.write_text(json.dumps({"entries": [selected, opaque]}))
        index = self.root / REPORTS[-1]
        index.write_text(json.dumps({"inputs": [{"path": "analysis/assets.json", "sha256": digest(catalog)}]}))
        with closing(Project(self.root)) as project, project.db:
            project.state("synova-export", "WAITING_APPROVAL", artifacts=project.artifacts(project.workflow()[0]))
        self.approve()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["reuse-json", str(self.root)]), 0)
        self.assertEqual([x["id"] for x in json.loads(output.getvalue())], ["AS000007", "AS000008"])
        kit = self.root / FOLDER
        self.assertFalse(kit.exists())
        with patch("ach.speckit.shutil.which", return_value="specify"), patch("ach.speckit.capture_tree", side_effect=self.init_kit):
            self.assertEqual(self.run_cli("start-speckit"), 0)
        self.assertEqual(self.run_cli("reuse-json", opaque["id"]), 1)
        selected_id = selected["id"]
        target = kit / "input-json" / selected_id
        original = raw.read_bytes()
        raw.write_bytes(b"altered")
        self.assertEqual(self.run_cli("reuse-json", selected_id), 1)
        self.assertFalse(target.exists())
        raw.write_bytes(original)
        self.assertEqual(self.run_cli("reuse-json", selected_id), 0)
        self.assertEqual(self.run_cli("reuse-json", selected_id), 0)
        self.assertEqual((target / "data.json").read_bytes(), original)
        self.assertEqual(json.loads((target / "source.json").read_bytes())["apk"], selected["apk"])
        (target / "data.json").write_text("keep my change")
        self.assertEqual(self.run_cli("reuse-json", selected_id), 1)
        self.assertEqual((target / "data.json").read_text(), "keep my change")
        catalog.write_text("{}")
        self.assertEqual(self.run_cli("reuse-json"), 1)
