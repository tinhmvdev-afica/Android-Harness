import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

from . import __version__
from .engine import HarnessError, Project, initialize, project_lock


def parser():
    cli = argparse.ArgumentParser(prog="ach", description="Android Cloning Harness — local checkpoint workflow runner")
    cli.add_argument("--version", action="version", version=__version__)
    commands = cli.add_subparsers(dest="action", required=True)
    doctor = commands.add_parser("doctor", help="Inspect local tool availability without installing anything")
    doctor.add_argument("--require", action="append", choices=["git", "codex", "java", "adb", "specify"], default=[], help="Treat this tool as required; repeat as needed")
    init = commands.add_parser("init", help="Create a new isolated project")
    init.add_argument("project", type=Path)
    init.add_argument("--workflow", type=Path, required=True)
    init.add_argument("--apk", type=Path)
    configure = commands.add_parser("configure-analysis", help="Generate REA + Codex workflow from existing Windows tool installations")
    configure.add_argument("--output", type=Path, default=Path("workflows/rea-codex.local.toml"))
    configure.add_argument("--synova-root", type=Path, help="Synova kit containing skills/app-analysis")
    configure.add_argument("--evidence-bundle", type=Path, help="Curated, self-contained historical evidence JSON; see README")
    fresh = commands.add_parser("analyze-apk", help="Create and run a fresh REA + connected-device + Synova workflow")
    fresh.add_argument("project", type=Path)
    fresh.add_argument("--apk", type=Path, required=True, help="Standalone APK or directory with base.apk and splits")
    fresh.add_argument("--synova-root", type=Path, required=True)
    fresh.add_argument("--capture-skill", type=Path, default=Path.home() / ".agents/skills/apk-app-analysis")
    fresh.add_argument("--serial", help="Omit only when exactly one authorized Android device is connected")
    fresh.add_argument("--adb", type=Path)
    fresh.add_argument("--aapt2", type=Path)
    fresh.add_argument("--max-actions", type=int, default=200)
    fresh.add_argument("--android-cli", type=Path, help="Installed Android CLI; auto-detected on PATH")
    fresh.add_argument("--max-rea-queries", type=int, default=12)
    fresh.add_argument("--init-only", action="store_true")
    continue_ui = commands.add_parser("continue-survey", help="Continue an unapproved survey after manual device unblock; preserve earlier captures")
    continue_ui.add_argument("project", type=Path)
    continue_ui.add_argument("--note", required=True)
    for name in ("run", "resume", "status", "report", "approve", "reject", "retry"):
        command = commands.add_parser(name)
        command.add_argument("project", type=Path)
        if name in {"approve", "reject", "retry"}:
            command.add_argument("stage")
            command.add_argument("--note", required=True, help="Review decision or recovery checks performed")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.action == "configure-analysis":
            from .integrations import configure
            print(configure(args.output.resolve(), synova_root=args.synova_root, evidence_bundle=args.evidence_bundle))
            return 0
        if args.action == "doctor":
            tools = {name: shutil.which(name) for name in ("git", "codex", "java", "adb", "specify")}
            print(json.dumps({"python": sys.executable, "version": sys.version.split()[0], "tools": tools,
                              "required_tools": args.require,
                              "android_sdk": os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"),
                              "note": "Availability only; REA is configured per workflow. Tool versions and authentication are not verified."}, indent=2))
            return 0 if all(tools[name] for name in args.require) else 1
        root = args.project.resolve()
        if args.action == "analyze-apk":
            from .fresh import fresh_project
            fresh_project(root, args.apk.resolve(), args.synova_root.resolve(), args.capture_skill.resolve(),
                          args.serial, args.adb, args.aapt2, args.max_actions, args.max_rea_queries, args.android_cli)
            print(f"Created {root}")
            if args.init_only:
                return 0
        if args.action == "init":
            initialize(root, args.workflow.resolve(), args.apk.resolve() if args.apk else None)
            print(f"Created {root}")
            return 0
        if not (root / "state.sqlite3").is_file():
            raise HarnessError(f"Not an ACH project: {root}")
        readonly = args.action in {"status", "report"}
        with nullcontext() if readonly else project_lock(root):
            project = Project(root, readonly=readonly)
            try:
                if args.action == "continue-survey":
                    from .fresh import continue_survey
                    continue_survey(project, args.note)
                    args.action = "resume"
                if args.action in {"run", "resume", "analyze-apk"}:
                    state = project.run()
                    print(state)
                    if state in {"FAILED", "BLOCKED", "REJECTED"}:
                        for row in project.rows():
                            if row["message"] and row["state"] in {"FAILED", "BLOCKED", "REJECTED"}:
                                print(f"{row['id']}: {row['message']}")
                        return 1
                    return 0
                if args.action == "status":
                    for row in project.rows():
                        print(f"{row['id']:24} {row['state']:20} {row['message']}")
                elif args.action == "report":
                    print(json.dumps(project.report(), indent=2, ensure_ascii=False))
                elif args.action in {"approve", "reject"}:
                    project.decide(args.stage, args.action == "approve", args.note)
                    print(f"{args.action}: {args.stage}")
                elif args.action == "retry":
                    project.retry(args.stage, args.note)
                    print(f"Reset {args.stage}; use resume to execute.")
            finally:
                project.close()
        return 0
    except KeyboardInterrupt:
        print("Interrupted. Inspect status before resuming.", file=sys.stderr)
        return 130
    except (HarnessError, OSError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
