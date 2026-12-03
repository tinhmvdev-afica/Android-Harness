"""Sequential workflows with persistent, artifact-bound approvals."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import getpass
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import uuid
import zipfile

from .process import ProcessTree


class HarnessError(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inside(root, relative):
    if not isinstance(relative, str) or not relative or PureWindowsPath(relative).anchor:
        raise HarnessError(f"Expected relative workspace path: {relative!r}")
    path = (root / relative.replace("\\", "/")).resolve()
    if not path.is_relative_to(root.resolve()):
        raise HarnessError(f"Path escapes workspace: {relative}")
    return path


def load_workflow(path, root=None):
    root = (root or path.parent).resolve()
    data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    if set(data) - {"name", "stages"}:
        raise HarnessError("Unknown workflow fields; only name and stages are supported.")
    stages = data.get("stages", [])
    if not isinstance(stages, list) or not stages:
        raise HarnessError("Workflow must contain [[stages]].")
    seen = set()
    output_paths = set()
    source_paths = []
    for stage in stages:
        if not isinstance(stage, dict) or set(stage) - {"id", "command", "outputs", "cwd", "checkpoint", "timeout", "source_git"}:
            raise HarnessError("Invalid stage fields. Execution follows array order; dependencies are not supported.")
        sid = stage.get("id", "")
        if not isinstance(sid, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", sid) or sid in seen:
            raise HarnessError(f"Invalid or duplicate stage id: {sid!r}")
        seen.add(sid)
        command = stage.get("command", [])
        if not isinstance(command, list) or not command or any(not isinstance(a, str) or not a.strip() for a in command):
            raise HarnessError(f"{sid}: command must be an array of nonempty strings.")
        timeout = stage.get("timeout", 1800)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise HarnessError(f"{sid}: timeout must be positive and finite.")
        if type(stage.get("checkpoint", True)) is not bool:
            raise HarnessError(f"{sid}: checkpoint must be a boolean.")
        outputs = stage.get("outputs", [])
        if not isinstance(outputs, list) or not outputs:
            raise HarnessError(f"{sid}: declare at least one output file for verification.")
        for output in outputs:
            resolved = inside(root, output)
            parts = resolved.relative_to(root).parts
            first = parts[0].casefold() if parts else ""
            if not first or first in {"reference", "logs", "workflow.toml", ".ach.lock"} or first.startswith("state.sqlite3"):
                raise HarnessError(f"Reserved output path: {output}")
            key = str(resolved).casefold()
            if any(key == other or key.startswith(other + os.sep) or other.startswith(key + os.sep) for other in output_paths):
                raise HarnessError(f"Duplicate or overlapping output path: {output}")
            output_paths.add(key)
        inside(root, stage.get("cwd", "."))
        if "source_git" in stage:
            source = inside(root, stage["source_git"])
            if source == root or source.relative_to(root).parts[0].casefold() != "source":
                raise HarnessError("source_git must be a repository within source/.")
            source_paths.append(str(source).casefold())
    if any(output == source or output.startswith(source + os.sep) for source in source_paths for output in output_paths):
        raise HarnessError("Mutable Git source cannot also be an immutable output.")
    return stages


@contextmanager
def project_lock(root):
    with (root / ".ach.lock").open("r+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise HarnessError("Another harness process owns this project.") from error
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def initialize(root, workflow, apk=None):
    root = root.absolute()
    stages = load_workflow(workflow, root)
    if root.exists():
        raise FileExistsError(f"Project already exists: {root}")
    if apk:
        if not zipfile.is_zipfile(apk):
            raise HarnessError("APK must be a ZIP archive containing AndroidManifest.xml.")
        with zipfile.ZipFile(apk) as archive:
            if "AndroidManifest.xml" not in archive.namelist():
                raise HarnessError("APK is missing AndroidManifest.xml.")
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{root.name}-init-", dir=root.parent) as temporary:
        staged = Path(temporary) / "project"
        staged.mkdir()
        _initialize(staged, workflow, stages, apk)
        if root.exists():
            raise FileExistsError(f"Project already exists: {root}")
        staged.rename(root)


def _initialize(root, workflow, stages, apk):
    (root / ".ach.lock").write_bytes(b"0")
    shutil.copyfile(workflow, root / "workflow.toml")
    stages = load_workflow(root / "workflow.toml", root)
    for directory in ("logs", "reports", "reference", "source", "analysis", "specification", "reviews", "verification"):
        (root / directory).mkdir()
    if apk:
        shutil.copyfile(apk, root / "reference/original.apk")
    with closing(sqlite3.connect(root / "state.sqlite3")) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE stages(id TEXT PRIMARY KEY, position INTEGER, state TEXT NOT NULL,
                artifacts TEXT, message TEXT NOT NULL DEFAULT '', source_snapshot TEXT);
            CREATE TABLE attempts(id TEXT PRIMARY KEY, stage_id TEXT, started TEXT,
                finished TEXT, state TEXT, exit_code INTEGER, log TEXT);
            CREATE TABLE events(id INTEGER PRIMARY KEY, at TEXT, stage_id TEXT,
                action TEXT, note TEXT, artifacts TEXT, actor TEXT, source_snapshot TEXT);
        """)
        db.execute("INSERT INTO metadata VALUES('workflow_hash', ?)", (digest(root / "workflow.toml"),))
        db.execute("INSERT INTO metadata VALUES('schema_version', '2')")
        db.executemany("INSERT INTO stages(id, position, state) VALUES(?, ?, 'PENDING')",
                       [(s["id"], i) for i, s in enumerate(stages)])


class Project:
    def __init__(self, root, readonly=False):
        self.root = root.resolve()
        if not (self.root / "state.sqlite3").is_file():
            raise HarnessError(f"Not an ACH project: {root}")
        self.db = sqlite3.connect((self.root / "state.sqlite3").as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True)
        self.db.row_factory = sqlite3.Row
        try:
            if not readonly:
                self.db.execute("PRAGMA journal_mode=WAL")
                with self.db:
                    version = self.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
                    if version is None:
                        self.db.execute("ALTER TABLE stages ADD COLUMN source_snapshot TEXT")
                        self.db.execute("ALTER TABLE events ADD COLUMN actor TEXT")
                        self.db.execute("ALTER TABLE events ADD COLUMN source_snapshot TEXT")
                        self.db.execute("INSERT INTO metadata VALUES('schema_version', '2')")
                    elif version[0] != "2":
                        raise HarnessError("Unsupported database schema version")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def rows(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM stages ORDER BY position")]

    def event(self, sid, action, note="", artifacts=None, snapshot=None):
        self.db.execute("INSERT INTO events(at,stage_id,action,note,artifacts,actor,source_snapshot) VALUES(?,?,?,?,?,?,?)",
                        (now(), sid, action, note, json.dumps(artifacts) if artifacts is not None else None,
                         getpass.getuser(), json.dumps(snapshot) if snapshot else None))

    def state(self, sid, state, message="", artifacts=None, snapshot=None, action=None):
        self.db.execute("UPDATE stages SET state=?,message=?,artifacts=?,source_snapshot=? WHERE id=?",
                        (state, message, json.dumps(artifacts) if artifacts is not None else None,
                         json.dumps(snapshot) if snapshot else None, sid))
        self.event(sid, action or state, message, artifacts, snapshot)

    def workflow(self):
        path = self.root / "workflow.toml"
        expected = self.db.execute("SELECT value FROM metadata WHERE key='workflow_hash'").fetchone()[0]
        if digest(path) != expected:
            raise HarnessError("Workflow changed after init. Create a new project from the edited template.")
        return load_workflow(path, self.root)

    def git(self, relative, *args):
        path = inside(self.root, relative)
        result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise HarnessError(f"Git {args[0]} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def snapshot(self, stage):
        relative = stage.get("source_git")
        if not relative:
            return None
        path = inside(self.root, relative)
        if Path(self.git(relative, "rev-parse", "--show-toplevel")).resolve() != path:
            raise HarnessError("source_git must identify the repository root")
        if self.git(relative, "status", "--porcelain", "--untracked-files=all"):
            raise HarnessError("Source repository is dirty; commit intended changes before approval.")
        return {"repository": relative, "commit": self.git(relative, "rev-parse", "HEAD")}

    def verify_snapshot(self, stage, row):
        if not stage.get("source_git"):
            return
        saved = json.loads(row["source_snapshot"] or "null")
        if not saved or saved["repository"] != stage["source_git"]:
            raise HarnessError("Source snapshot missing")
        self.git(saved["repository"], "merge-base", "--is-ancestor", saved["commit"], "HEAD")
        if row["state"] == "WAITING_APPROVAL" and self.snapshot(stage) != saved:
            raise HarnessError("Source changed since stage finished")

    def artifacts(self, stage):
        result = {}
        for relative in stage["outputs"]:
            path = inside(self.root, relative)
            if not path.is_file() or path.stat().st_size == 0:
                raise HarnessError(f"Missing or empty output: {relative}")
            result[relative] = digest(path)
        return result

    def verify_history(self, stages):
        for stage, row in zip(stages, self.rows()):
            if row["state"] in {"COMPLETED", "WAITING_APPROVAL"}:
                try:
                    valid = self.artifacts(stage) == json.loads(row["artifacts"])
                    self.verify_snapshot(stage, row)
                except (HarnessError, OSError, subprocess.SubprocessError, TypeError, ValueError, KeyError):
                    valid = False
                if not valid:
                    with self.db:
                        self.db.execute("UPDATE stages SET state='PENDING',artifacts=NULL,source_snapshot=NULL,message='' WHERE position>?", (row["position"],))
                        self.state(stage["id"], "BLOCKED", "Artifacts or source ancestry changed; approval invalidated. Inspect then retry.")
                    raise HarnessError(f"{stage['id']}: artifacts changed; downstream stages invalidated.")

    def run(self):
        stages = self.workflow()
        self.verify_history(stages)
        for stage, row in zip(stages, self.rows()):
            state = row["state"]
            if state == "COMPLETED":
                continue
            if state == "RUNNING":
                with self.db:
                    self.state(stage["id"], "BLOCKED", "Interrupted run. Check orphan processes and outputs before retry.")
                    self.db.execute("UPDATE attempts SET state='INTERRUPTED',finished=? WHERE stage_id=? AND state='RUNNING'", (now(), stage["id"]))
                raise HarnessError("Interrupted run detected. Inspect processes and outputs, then explicitly retry.")
            if state != "PENDING":
                return state
            if not stage.get("command"):
                raise HarnessError(f"{stage['id']}: no command configured. Configure template before init.")
            if not self.execute(stage):
                return self.db.execute("SELECT state FROM stages WHERE id=?", (stage["id"],)).fetchone()[0]
            if stage.get("checkpoint", True):
                return "WAITING_APPROVAL"
        return "COMPLETED"

    def execute(self, stage):
        sid = stage["id"]
        attempt = uuid.uuid4().hex
        relative_log = f"logs/{attempt}/attempt.log"
        log_path = self.root / relative_log
        log_path.parent.mkdir()
        command = [arg.replace("{python}", sys.executable).replace("{workspace}", str(self.root)) for arg in stage["command"]]
        with self.db:
            self.state(sid, "RUNNING")
            self.db.execute("INSERT INTO attempts(id,stage_id,started,state,log) VALUES(?,?,?,'RUNNING',?)", (attempt, sid, now(), relative_log))
        tree = ProcessTree()
        code = None
        artifacts = snapshot = None
        error = cleanup_error = ""
        interrupted = False
        try:
            with log_path.open("wb") as log:
                try:
                    cwd = inside(self.root, stage.get("cwd", "."))
                    if not cwd.is_dir():
                        raise HarnessError(f"Working directory does not exist: {cwd}")
                    # Synova's approved scope must survive attempt archival as well as direct rendering.
                    for relative in stage["outputs"]:
                        output = inside(self.root, relative)
                        if output.relative_to(self.root).as_posix().casefold() == "docs/core-functions.md" and output.is_file():
                            if "ĐÃ DUYỆT" in output.read_text(encoding="utf-8-sig"):
                                raise HarnessError("Cannot replace approved Synova core functions; leader must revise scope first")
                    for relative in stage["outputs"]:
                        output = inside(self.root, relative)
                        if output.exists():
                            if not output.is_file():
                                raise HarnessError(f"Output is not a file: {relative}")
                            backup = log_path.parent / "prev" / output.relative_to(self.root)
                            backup.parent.mkdir(parents=True, exist_ok=True)
                            output.rename(backup)
                    process = tree.start(command, cwd, log)
                    code = process.wait(timeout=stage.get("timeout", 1800))
                    if code:
                        raise HarnessError(f"Command exited {code}; see {relative_log}")
                finally:
                    cleanup_error = tree.stop()
                if cleanup_error:
                    raise HarnessError(f"Process cleanup unconfirmed: {cleanup_error}")
            artifacts = self.artifacts(stage)
            snapshot = self.snapshot(stage)
            # A later feature may advance HEAD, but may not discard approved history.
            for previous, row in zip(self.workflow(), self.rows()):
                if row["state"] == "COMPLETED":
                    self.verify_snapshot(previous, row)
        except (OSError, HarnessError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
            interrupted = isinstance(exc, KeyboardInterrupt)
            error = str(exc) or "Interrupted by user"
        if cleanup_error and cleanup_error not in error:
            error += f"; process cleanup unconfirmed: {cleanup_error}"
        state = "BLOCKED" if cleanup_error else ("FAILED" if error else ("WAITING_APPROVAL" if stage.get("checkpoint", True) else "COMPLETED"))
        if error:
            try:
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(f"\n[ACH] {error}\n")
            except OSError as log_error:
                error += f"; could not append harness error to log: {log_error}"
        with self.db:
            self.state(sid, state, error, artifacts if not error else None, snapshot if not error else None)
            self.db.execute("UPDATE attempts SET finished=?,state=?,exit_code=? WHERE id=?", (now(), state, code, attempt))
        if interrupted:
            raise KeyboardInterrupt
        return not error

    def decide(self, sid, approve, note):
        if not note.strip():
            raise HarnessError("A review note is required.")
        stages = self.workflow()
        self.verify_history(stages)
        row = next((r for r in self.rows() if r["id"] == sid), None)
        if not row or row["state"] != "WAITING_APPROVAL":
            raise HarnessError("Only a WAITING_APPROVAL stage can be approved or rejected.")
        with self.db:
            self.state(sid, "COMPLETED" if approve else "REJECTED", note, json.loads(row["artifacts"]),
                       json.loads(row["source_snapshot"] or "null"), action="APPROVE" if approve else "REJECT")

    def retry(self, sid, note):
        if not note.strip():
            raise HarnessError("A recovery note is required.")
        self.workflow()
        rows = self.rows()
        row = next((r for r in rows if r["id"] == sid), None)
        if not row or row["state"] not in {"FAILED", "REJECTED", "BLOCKED"}:
            raise HarnessError("Retry requires a FAILED, REJECTED or BLOCKED stage.")
        if any(r["state"] != "COMPLETED" for r in rows[:row["position"]]):
            raise HarnessError("Complete earlier stages before retrying.")
        with self.db:
            self.db.execute("UPDATE stages SET state='PENDING',artifacts=NULL,source_snapshot=NULL,message='' WHERE position>=?", (row["position"],))
            self.event(sid, "RETRY", note)

    def report(self):
        return {"project": str(self.root), "generated": now(), "stages": self.rows(),
                "attempts": [dict(r) for r in self.db.execute("SELECT * FROM attempts ORDER BY started")],
                "events": [dict(r) for r in self.db.execute("SELECT * FROM events ORDER BY id")]}
