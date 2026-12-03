import argparse
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import uuid

from . import __version__
from .engine import HarnessError, Project, digest, initialize, inside, project_lock


@contextmanager
def analysis_refresh(project, stages, sid, primary, *, changing, action):
    rows = project.rows()
    stage = next((s for s in stages if s["id"] == sid), None)
    if stage:
        row = next(r for r in rows if r["id"] == sid)
        allowed_states = {"COMPLETED", "PENDING"}
        if changing:
            allowed_states.add("FAILED")
        if (primary not in stage["outputs"] or stage.get("checkpoint", True) or stage.get("source_git") or
                row["state"] not in allowed_states or
                any(r["state"] != "COMPLETED" for r in rows[:row["position"]])):
            raise HarnessError(f"Use the workflow runner to complete prerequisites or recover {sid} first")
    consumers = {"synova-compose", "synova-export"}
    if sid == "data-model":
        consumers.add("evidence-agents")
    downstream = next((r["position"] for r in rows if r["id"] in consumers), len(rows))
    if changing and any(s.get("checkpoint", True) and r["state"] == "COMPLETED"
                        for s, r in zip(stages[downstream:], rows[downstream:])):
        raise HarnessError("Approved report uses earlier evidence; use a new workspace to change scope")
    paths = {name: inside(project.root, name) for name in (stage["outputs"] if stage else [primary])}
    previous = {name: digest(path) for name, path in paths.items() if path.is_file()}
    reset_consumers = "UPDATE stages SET state='PENDING',artifacts=NULL,source_snapshot=NULL,message='' WHERE position>=?"
    if changing:
        with project.db:
            # A crash during an out-of-band refresh must also invalidate review of the old report.
            project.db.execute(reset_consumers, (downstream,))
            if stage:
                project.state(sid, "RUNNING", action=action + "_START")
    try:
        yield
        artifacts = project.artifacts(stage) if stage else {primary: digest(project.root / primary)}
        with project.db:
            if changing and previous == artifacts:
                project.db.executemany("UPDATE stages SET state=:state,artifacts=:artifacts,source_snapshot=:source_snapshot,message=:message WHERE id=:id", rows[downstream:])
            if stage:
                project.state(sid, "COMPLETED", artifacts=artifacts, action=action)
            else:
                project.event(sid, action, artifacts=artifacts)
    except BaseException as exc:
        if stage and changing:
            with project.db:
                project.state(sid, "FAILED", str(exc) or "Interrupted during refresh")
        raise


def parser():
    cli = argparse.ArgumentParser(prog="ach", description="Android Cloning Harness — local checkpoint workflow runner")
    cli.add_argument("--version", action="version", version=__version__)
    commands = cli.add_subparsers(dest="action", required=True)
    doctor = commands.add_parser("doctor", help="Inspect local tool availability without installing anything")
    doctor.add_argument("--require", action="append", choices=["git", "codex", "java", "adb", "specify", "rea", "aapt2", "apktool", "capture-skill", "synova"], default=[], help="Treat this tool as required; repeat as needed")
    doctor.add_argument("--synova-root", type=Path)
    doctor.add_argument("--capture-skill", type=Path, default=Path.home() / ".agents/skills/apk-app-analysis")
    doctor.add_argument("--apktool-jar", type=Path)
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
    fresh.add_argument("--runtime-apk", type=Path, help="Explicit standalone test APK; original APKs remain the static evidence source")
    fresh.add_argument('--screenshots', type=Path, help='Use user PNG/JPG screenshots instead of controlling a device; proposed flows require approval')
    fresh.add_argument("--synova-root", type=Path, required=True)
    fresh.add_argument("--capture-skill", type=Path, default=Path.home() / ".agents/skills/apk-app-analysis")
    fresh.add_argument("--serial", help="Omit only when exactly one authorized Android device is connected")
    fresh.add_argument("--adb", type=Path)
    fresh.add_argument("--aapt2", type=Path)
    fresh.add_argument("--apktool-jar", type=Path, help="Apktool JAR for XML decoding; defaults to ACH_APKTOOL_JAR or installed tools beside JADX/on PATH")
    fresh.add_argument("--max-actions", type=int, default=200)
    fresh.add_argument("--android-cli", type=Path, help="Installed Android CLI; auto-detected on PATH")
    fresh.add_argument("--max-rea-queries", type=int, default=12)
    fresh.add_argument("--skip-specialists", action="store_true", help="Skip the 3 advisory specialist LLM reviews; CPU asset-selection still runs")
    fresh.add_argument("--init-only", action="store_true")
    fresh.add_argument("--with-speckit", action="store_true", help="Hand off to a local Spec Kit project on resume after Synova approval")
    speckit = commands.add_parser("start-speckit", help="Initialize Spec Kit from the approved Synova report in an existing project")
    speckit.add_argument("project", type=Path)
    reuse = commands.add_parser("reuse-json", help="List packaged JSON, or copy one chosen asset to the Spec Kit project")
    reuse.add_argument("project", type=Path)
    reuse.add_argument("asset_id", nargs="?", help="AS identifier of the JSON file to reuse")
    continue_ui = commands.add_parser("continue-survey", help="Continue an unapproved survey after manual device unblock; preserve earlier captures")
    continue_ui.add_argument("project", type=Path)
    continue_ui.add_argument("--note", required=True)
    continue_ui.add_argument("--serial", help="Explicitly switch device; attest the full installed APK set again and preserve earlier device evidence")
    finish_ui = commands.add_parser("finish-survey", help="Report the saved survey with explicit gaps; no further device input or approval")
    finish_ui.add_argument("project", type=Path)
    finish_ui.add_argument("--note", required=True, help="Why the remaining branches are blocked or deferred")
    assets = commands.add_parser("extract-assets", help="Extract packaged resources from a frozen APK set without rerunning REA or using the device")
    assets.add_argument("project", type=Path)
    assets.add_argument("--apktool-jar", type=Path, help="Select Apktool when upgrading a legacy resource catalog")
    agents = commands.add_parser("analyze-evidence", help="Run three independent agents over saved code, UI and asset evidence; no device input")
    agents.add_argument("project", type=Path)
    revise = commands.add_parser('revise-flows', help='Replace a waiting flow proposal with user-edited JSON, preserving audit and requiring approval')
    revise.add_argument('project', type=Path)
    revise.add_argument('--file', type=Path, required=True)
    revise.add_argument('--note', required=True)
    data = commands.add_parser('analyze-data', help='Inspect app data contracts with an independent REA budget; no device/network requests')
    data.add_argument('project', type=Path)
    data.add_argument('--refresh',action='store_true',help='Preserve old data report and reselect from cached/new REA evidence')
    for name in ("run", "resume", "status", "report", "approve", "reject", "retry"):
        command = commands.add_parser(name)
        command.add_argument("project", type=Path)
        if name in {"approve", "reject", "retry"}:
            command.add_argument("stage")
            command.add_argument("--note", required=True, help="Review decision or recovery checks performed")
    return cli


def diagnose(args):
    from .apktool import settings
    from .integrations import analysis_resources, android_sdk_tools, codex_tool, rea_tools
    sdk, adb, aapt2 = android_sdk_tools()
    tools = {name: shutil.which(name) for name in ("git", "java", "adb", "specify")}
    tools.update(adb=str(adb) if adb.is_file() else tools["adb"], aapt2=str(aapt2) if aapt2 else None)
    resources = analysis_resources(args.synova_root or Path("."), args.capture_skill)
    tools["capture-skill"] = str(args.capture_skill) if all(resources[k].is_file() for k in ("capture_app.py","compress_shot.ps1")) else None
    tools["synova"] = str(args.synova_root) if args.synova_root and all(resources[k].is_file() for k in ("SKILL.md","analysis-template.html")) else None
    errors = {}
    try:
        tools["codex"] = codex_tool()
    except HarnessError as exc:
        tools["codex"] = None
        errors["codex_windows_adapter"] = str(exc)
    try:
        tools["rea"] = rea_tools()
    except (HarnessError, ValueError, OSError) as exc:
        tools["rea"] = None
        errors["rea"] = str(exc)
    try:
        tools["apktool"] = settings(tools["rea"] or {}, args.apktool_jar)
    except (HarnessError, OSError) as exc:
        tools["apktool"] = None
        errors["apktool"] = str(exc)
    print(json.dumps({"python": sys.executable, "version": sys.version.split()[0], "tools": tools,
                      "android_sdk": str(sdk), "required_tools": args.require, "errors": errors,
                      "note": "Local availability only. No device, authentication or MCP connection tested."}, indent=2))
    return 0 if all(tools[name] for name in args.require) else 1


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.action == "configure-analysis":
            from .integrations import configure
            print(configure(args.output.resolve(), synova_root=args.synova_root, evidence_bundle=args.evidence_bundle))
            return 0
        if args.action == "doctor":
            return diagnose(args)
        root = args.project.resolve()
        if args.action == "analyze-apk":
            from .fresh import fresh_project
            fresh_project(root, args.apk.resolve(), args.synova_root.resolve(), args.capture_skill.resolve(),
                          args.serial, args.adb, args.aapt2, args.max_actions, args.max_rea_queries, args.android_cli, args.apktool_jar,
                          args.runtime_apk.resolve() if args.runtime_apk else None,
                          args.screenshots.resolve() if args.screenshots else None,
                          skip_specialists=args.skip_specialists, with_speckit=args.with_speckit)
            print(f"Created {root}")
            if args.init_only:
                return 0
        if args.action == "init":
            initialize(root, args.workflow.resolve(), args.apk.resolve() if args.apk else None)
            print(f"Created {root}")
            return 0
        if not (root / "state.sqlite3").is_file():
            raise HarnessError(f"Not an ACH project: {root}")
        readonly = args.action in {"status", "report"} or (args.action == "reuse-json" and args.asset_id is None)
        with nullcontext() if readonly else project_lock(root):
            project = Project(root, readonly=readonly)
            try:
                if args.action == "reuse-json":
                    from .speckit import reuse_json
                    result = reuse_json(project, args.asset_id)
                    print(json.dumps(result, indent=2, ensure_ascii=False) if args.asset_id is None else result)
                    return 0
                if args.action == "start-speckit":
                    from .speckit import FOLDER, RECEIPT, handoff
                    stages = project.workflow()
                    project.verify_history(stages)
                    rows = project.rows()
                    stage = next((s for s in stages if s["id"] == "speckit-handoff"), None)
                    if stage:
                        row = next(r for r in rows if r["id"] == stage["id"])
                        if any(r["state"] != "COMPLETED" for r in rows[:row["position"]]):
                            raise HarnessError("Complete and approve the Synova report before the Spec Kit handoff.")
                        if row["state"] == "PENDING":
                            if not project.execute(stage):
                                raise HarnessError("Spec Kit handoff failed. See ach status and the attempt log.")
                        elif row["state"] != "COMPLETED":
                            raise HarnessError("Recover the speckit-handoff stage with retry/resume.")
                    handoff(project)
                    if not stage:
                        with project.db:
                            if not project.db.execute("SELECT 1 FROM events WHERE action='SPECKIT_HANDOFF'").fetchone():
                                project.event(None, "SPECKIT_HANDOFF", FOLDER, {RECEIPT: digest(root / RECEIPT)})
                    print(root / FOLDER / "HANDOFF.md")
                    return 0
                if args.action == 'revise-flows':
                    from .manual_screenshots import revise
                    project.verify_history(project.workflow())
                    revise(project, args.file.resolve(), args.note)
                    print('Flow proposal updated; review and approve flow-proposal before resume.')
                    return 0
                if args.action in {"extract-assets", "analyze-evidence", "analyze-data"}:
                    from .assets import extract_assets, CATALOG
                    stages = project.workflow()
                    project.verify_history(stages)
                    if any(row["state"] == "RUNNING" for row in project.rows()):
                        raise HarnessError("Recover interrupted run before extracting assets")
                    config_path = root / "reference/fresh.json"
                    config_hash = digest(config_path)
                    if not any("--sha256" in s["command"] and s["command"][s["command"].index("--sha256") + 1] == config_hash for s in stages):
                        raise HarnessError("Frozen fresh-analysis configuration changed or unavailable")
                    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
                    if args.action == 'analyze-data':
                        from .data_model import analyze, OUTPUT as DATA_OUTPUT
                        existing=root/DATA_OUTPUT
                        with analysis_refresh(project, stages, 'data-model', DATA_OUTPUT,
                                              changing=args.refresh or not existing.exists(), action='ANALYZE_DATA'):
                            analyze(root, config, refresh=args.refresh)
                        print(existing)
                        print(root/'reports/data-model.md')
                        print('Refresh existing agent contexts with analyze-evidence, then resume to regenerate reports.')
                        return 0
                    if args.action == "analyze-evidence":
                        from .specialists import run_specialists, inputs_changed, OUTPUT
                        existing = root/OUTPUT
                        changed = not existing.is_file() or inputs_changed(root, json.loads(existing.read_text(encoding="utf-8")), check_model=True)
                        with analysis_refresh(project, stages, "evidence-agents", OUTPUT, changing=changed, action="ANALYZE_EVIDENCE"):
                            run_specialists(root, config, refresh=True)
                        print(root/"reports/asset-selection.md")
                        print(root/"reports/agent-analysis.md")
                        return 0
                    from .apktool import settings
                    selected = settings(config["rea"], args.apktool_jar) if args.apktool_jar or not config.get("apktool") else config["apktool"]
                    if config.get("apktool") and config["apktool"] != selected:
                        raise HarnessError("Cannot override the frozen Apktool configuration")
                    catalog_path = root / CATALOG
                    if catalog_path.exists() and not json.loads(catalog_path.read_text(encoding="utf-8")).get("xml_decoding"):
                        for stage, row in zip(stages, project.rows()):
                            if row["state"] not in {"COMPLETED", "WAITING_APPROVAL"}:
                                continue
                            bound = CATALOG in stage["outputs"]
                            for output in stage["outputs"]:
                                if output in {"analysis/deep.json", "analysis/fresh-analysis.json"}:
                                    evidence = json.loads((root / output).read_text(encoding="utf-8"))
                                    bound |= bool(evidence.get("assets")) or any(i["path"] == CATALOG for i in evidence.get("inputs", []))
                            if bound:
                                raise HarnessError("Asset catalog is bound to completed analysis; retry its producing stage before changing the catalog")
                        backup = root / "logs" / ("assets-before-xml-" + uuid.uuid4().hex)
                        backup.mkdir()
                        shutil.copyfile(catalog_path, backup / "assets.json")
                        shutil.copyfile(root / "reports/assets.md", backup / "assets.md")
                    config["apktool"] = selected
                    extract_assets(root, config)
                    with project.db:
                        project.event("rea-deep", "EXTRACT_ASSETS", "Packaged resources and Apktool XML; existing Synova analysis/report unchanged", {CATALOG: digest(root / CATALOG)})
                    print(root / CATALOG)
                    return 0
                if args.action in {"continue-survey", "finish-survey"}:
                    from .fresh import continue_survey
                    continue_survey(project, args.note, getattr(args,"serial",None), report_only=args.action == "finish-survey")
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
