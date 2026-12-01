from copy import deepcopy
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import Mock, patch

from ach.engine import HarnessError, digest, load_workflow
from ach.fresh import android_xml, bound_runtime, cached_observation, check, compose, export, decision_from, device_session, foreground_from, fresh_project, launch_entry, load, observation_schema, rea_query, ui_navigation, verify_files, QUERY
from ach.integrations import write_json


class FreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for folder in ("logs", "reference/apks", "analysis"):
            (self.root / folder).mkdir(parents=True)
        self.base = self.root / "reference/original.apk"
        self.base.write_bytes(b"base")
        self.split = self.root / "reference/apks/split.apk"
        self.split.write_bytes(b"split")
        self.config = {"adb": "adb", "aapt2": "aapt2", "serial": None, "max_actions": 3, "max_queries": 4,
            "rea": {"node": "node", "entry": "rea", "java": "jdk", "jadx": "jar"},
            "inputs": [{"path": "reference/original.apk", "sha256": digest(self.base), "base": True},
                       {"path": "reference/apks/split.apk", "sha256": digest(self.split), "base": False}]}
        self.control = {"id": "C0001", "text": "Recipes", "description": "", "labels": ["Recipes"]}
        self.capture = {"id": "SC0001", "controls": [self.control], "content_signature": "state-one"}
        self.observation = {"private": False, "stop_reason": "", "controls": [{"control_id": "C0001", "effect": "navigation"}],
            "next": {"kind": "tap", "control_id": "C0001", "direction": "up", "text": "", "purpose": "Open catalog", "code_evidence": ["E0001"]}}

    def test_agent_cannot_inject_arbitrary_action_selector_or_code_id(self):
        for key, value in (("kind", "shell"), ("control_id", "unseen"), ("code_evidence", ["invented"])):
            observation = deepcopy(self.observation)
            observation["next"][key] = value
            with self.assertRaises(HarnessError):
                decision_from(observation, self.capture, ["E0001"], set())

    def test_sensitive_labels_and_effects_block_even_if_model_calls_them_navigation(self):
        for label in ("Start free trial", "Delete account", "Gửi", "Đăng nhập", "Save workout"):
            capture = deepcopy(self.capture)
            capture["controls"][0]["text"] = label
            selected, reason = decision_from(self.observation, capture, ["E0001"], set())
            self.assertIsNone(selected)
            self.assertTrue(reason)
        observation = deepcopy(self.observation)
        observation["controls"][0]["effect"] = "purchase"
        self.assertIsNone(decision_from(observation, self.capture, ["E0001"], set())[0])

    def test_repeated_intent_and_private_screen_stop_without_input(self):
        selected, reason = decision_from(self.observation, self.capture, ["E0001"], set())
        decision, key = selected
        self.assertEqual(decision["target"], {"control_id": "C0001"})
        self.assertIsNone(decision_from(self.observation, self.capture, ["E0001"], {key})[0])
        self.observation["private"] = True
        self.assertIsNone(decision_from(self.observation, self.capture, ["E0001"], set())[0])

    def test_navigation_can_use_real_ui_without_inventing_code_evidence(self):
        self.observation["next"]["code_evidence"] = []
        selected, _ = decision_from(self.observation, self.capture, ["E0001"], set())
        self.assertEqual(selected[0]["grounding"], "runtime_ui_only")
        self.assertEqual(selected[0]["code_evidence"], [])
        self.assertEqual(selected[0]["ui_evidence"], ["SC0001"])
        self.observation["controls"][0]["effect"] = "unknown"
        self.assertIsNone(decision_from(self.observation, self.capture, ["E0001"], set())[0])

    def test_observation_schema_separates_visual_buttons_from_real_selectors(self):
        schema = observation_schema(self.capture)
        native = schema["properties"]["controls"]
        self.assertEqual(native["required"], ["C0001"])
        self.assertIn("visual_controls", schema["properties"])
        self.assertEqual(schema["properties"]["next"]["properties"]["control_id"]["enum"], ["", "C0001"])
        with self.assertRaises(HarnessError):
            check({"made-up-close-button": {}}, native)

    def test_response_array_minimum_matches_flow_contract(self):
        schema = {"type": "array", "items": {"type": "string"}, "minItems": 2}
        with self.assertRaises(HarnessError):
            check(["Only a screen"], schema)
        self.assertEqual(check(["Home", "Detail"], schema), ["Home", "Detail"])

    def test_ui_navigation_rechecks_selector_and_never_replays_failed_input(self):
        class CaptureError(RuntimeError):
            pass
        control = dict(self.control, fingerprint="same", package="example.app", enabled=True,
                       bounds=[0, 0, 20, 40], clickable=True, scrollable=False)
        source = dict(self.capture, controls=[control], ui_dump_status="ok", layout_signature="layout")
        module = SimpleNamespace(CaptureError=CaptureError, parse_ui=Mock(return_value=([control], "layout")), select_control=Mock(return_value=control))
        runtime = Mock(package="example.app")
        runtime.captures.return_value = [source]
        runtime.record.side_effect = lambda **record: record
        runtime.capture.return_value = {"id": "SC0002", "content_signature": "new", "layout_signature": "new"}
        self.observation["next"]["code_evidence"] = []
        decision = decision_from(self.observation, self.capture, ["E0001"], set())[0][0]
        with patch("ach.fresh.time.sleep"):
            result = ui_navigation(runtime, module, decision)
        self.assertEqual(result["status"], "executed")
        self.assertEqual(result["code_evidence"], [])
        runtime.adb.assert_called_once_with("shell", "input", "tap", "10", "20")
        runtime.adb.reset_mock()
        runtime.adb.side_effect = CaptureError("transport lost")
        result = ui_navigation(runtime, module, decision)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["input_sent"])
        self.assertEqual(runtime.adb.call_count, 1)
        runtime.adb.reset_mock()
        module.parse_ui.return_value = ([control], "changed layout")
        result = ui_navigation(runtime, module, decision)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["input_sent"])
        runtime.adb.assert_not_called()
        runtime.adb.side_effect = None
        module.parse_ui.side_effect = AssertionError("Back must not depend on animated layout")
        decision["kind"] = "back"
        with patch("ach.fresh.time.sleep"):
            result = ui_navigation(runtime, module, decision)
        self.assertEqual(result["status"], "executed")
        runtime.adb.assert_called_once_with("shell", "input", "keyevent", "4")

    def fake_device(self, installed=True, hashes_match=True, devices=b"List of devices attached\nSERIAL device model:test\n"):
        module = Mock()
        module.SAFE_EFFECTS = {"navigation", "scroll", "local_input"}
        module.text_output.side_effect = lambda raw: raw.decode()
        module.apk_identity.return_value = {"package": "example.app", "sha256": digest(self.base), "version_code": "1"}
        def execute(command, **kwargs):
            if command[1] == "devices":
                return devices
            if "list" in command:
                return b"package:example.app\n" if installed else b""
            if "install-multiple" in command:
                self.assertNotIn("-r", command)
                return b"Success\n"
            raise AssertionError(command)
        module.execute.side_effect = execute
        runtime = Mock()
        runtime.marker.return_value = {"paths": ["/base.apk", "/split.apk"], "last_update_time": "today"}
        def adb(*args, **kwargs):
            self.assertEqual(args[0], "pull")
            data = b"base" if args[1] == "/base.apk" else (b"split" if hashes_match else b"other")
            Path(args[2]).write_bytes(data)
        runtime.adb.side_effect = adb
        return module, runtime

    def test_attestation_compares_entire_split_set_without_reinstalling_existing_app(self):
        module, runtime = self.fake_device()
        with patch("ach.fresh.bound_runtime", return_value=runtime):
            device_session(self.root, self.config, module)
        session = load(next((self.root / "logs").glob("runtime-*/session.json")))
        self.assertEqual(session["installed_attestation"]["apk_set_sha256"], sorted([digest(self.base), digest(self.split)]))
        self.assertFalse(any("install-multiple" in c.args[0] for c in module.execute.call_args_list))
        self.assertFalse(list((self.root / "logs").glob("runtime-*/installed-*.apk")))

    def test_wrong_split_blocks_before_launch_and_keeps_failed_attestation(self):
        module, runtime = self.fake_device(hashes_match=False)
        with patch("ach.fresh.bound_runtime", return_value=runtime), self.assertRaises(HarnessError):
            device_session(self.root, self.config, module)
        session = load(next((self.root / "logs").glob("runtime-*/session.json")))
        self.assertTrue(session["installed_attestation"]["failed"])
        self.assertFalse((self.root / "runtime/active.json").exists())
        self.assertTrue(all(c.args[0] == "pull" for c in runtime.adb.call_args_list))

    def test_missing_app_installs_only_supplied_set_and_attests_it(self):
        module, runtime = self.fake_device(installed=False)
        with patch("ach.fresh.bound_runtime", return_value=runtime):
            device_session(self.root, self.config, module)
        call = next(c for c in module.execute.call_args_list if "install-multiple" in c.args[0])
        self.assertEqual(call.args[0][-2:], [str(self.base), str(self.split)])

    def test_multiple_devices_require_selection(self):
        module, runtime = self.fake_device(devices=b"A device\nB device\n")
        with patch("ach.fresh.bound_runtime", return_value=runtime), self.assertRaises(HarnessError):
            device_session(self.root, self.config, module)
        runtime.adb.assert_not_called()

    def test_foreground_requires_actual_focus_and_stays_inside_target(self):
        self.assertEqual(foreground_from('mCurrentFocus=Window{abc u0 example.app/example.Main}', ['example.app']), ('example.app', 'example.Main'))
        for output in ('mCurrentFocus=null', 'mFocusedApp=example.app/example.Main', 'mCurrentFocus=Window{abc u0 other.app/other.Main}'):
            with self.assertRaises(HarnessError):
                foreground_from(output, ['example.app'])

    def test_observation_cache_requires_identical_image_and_ui_and_remaps_current_ids(self):
        old = dict(self.capture, activity='app.Main', png_sha256='image-one')
        current = deepcopy(old)
        current['id'] = 'SC0002'
        current['controls'][0]['id'] = 'C0008'
        observation = dict(self.observation, state_kind='screen', queries=[])
        history = [{'capture_id': old['id'], 'observation': observation}]
        cached = cached_observation(current, {old['id']: old}, history)
        self.assertEqual(cached['controls'][0]['control_id'], 'C0008')
        self.assertEqual(cached['next']['kind'], 'stop')
        for change in ({'png_sha256': 'overlay-image'}, {'content_signature': 'other'}, {'activity': 'app.Other'}):
            self.assertIsNone(cached_observation(current | change, {old['id']: old}, history))
        history[0]['observation']['state_kind'] = 'loading'
        self.assertIsNone(cached_observation(current, {old['id']: old}, history))

    def test_guard_reuses_installation_marker_for_one_minute_but_checks_foreground_each_time(self):
        class CaptureError(RuntimeError): pass
        checks = Mock()
        class Runtime:
            def __init__(self, run): pass
            def check_installation(self): checks()
        runtime = bound_runtime(SimpleNamespace(Runtime=Runtime, CaptureError=CaptureError), self.root)
        runtime.foreground = Mock(return_value=('app', 'Main'))
        with patch('ach.fresh.time.monotonic', side_effect=[0, 0, 10, 61, 61]):
            for _ in range(3): runtime.guard()
        self.assertEqual(checks.call_count, 2)
        self.assertEqual(runtime.foreground.call_count, 3)
        runtime.foreground.side_effect = CaptureError('left_target')
        with self.assertRaises(CaptureError): runtime.guard()
        self.assertEqual(checks.call_count, 4)

    def test_android_cli_flat_layout_keeps_native_controls_and_card_labels(self):
        import xml.etree.ElementTree as ET
        layout = [dict(**{"class": "Card", "resource-id": "app:id/card", "bounds": "[0,0][100,100]"}, interactions=["CLICKABLE"]),
                  dict(**{"class": "TextView", "text": "Exercise", "bounds": "[10,10][90,30]"}),
                  dict(**{"class": "ScrollView", "bounds": "[0,0][100,500]"}, interactions=["SCROLLABLE"])]
        tree = ET.fromstring(android_xml(layout, "app"))
        card = tree.find("node")
        self.assertEqual(card.get("clickable"), "true")
        self.assertEqual(card.get("package"), "app")
        self.assertEqual(card.find("node").get("text"), "Exercise")
        self.assertEqual(tree.findall("node")[2].get("scrollable"), "true")

    def test_android_cli_uses_nonidle_snapshots_and_wraps_transport_timeouts(self):
        class CaptureError(RuntimeError):
            pass
        class Runtime:
            def __init__(self, run):
                self.session={"serial":"SERIAL"}
                self.package="app"
            def guard(self):
                return "app","Main"
            def check_installation(self):
                pass
            def foreground(self):
                return "app", "Main"
            def dump_ui(self):
                return b'<hierarchy source="uiautomator"/>'
        runtime=bound_runtime(SimpleNamespace(Runtime=Runtime,CaptureError=CaptureError),self.root)
        runtime.android_cli="android"
        runtime.foreground=lambda: ("app", "Main")
        with patch('ach.fresh.subprocess.run',return_value=subprocess.CompletedProcess([],0,b'[]',b'')) as run:
            self.assertIn(b'android-cli-flat',runtime.dump_ui())
            self.assertIn('--no-idle',run.call_args.args[0])
        with patch('ach.fresh.subprocess.run',side_effect=subprocess.TimeoutExpired('android',30)):
            self.assertIn(b'uiautomator', runtime.dump_ui())
        self.assertEqual(runtime.last_android_layout['returncode'],-1)

    def test_launch_entry_uses_a_real_launcher_intent_and_records_the_actual_result(self):
        runtime=Mock(package='example.app')
        runtime.adb.side_effect=[b'example.app/example.Main\n',b'Status: ok\n']
        runtime.file.return_value=self.root/'launches.jsonl'
        launch_entry(runtime,SimpleNamespace(text_output=lambda b:b.decode()))
        command=runtime.adb.call_args.args
        self.assertIn('android.intent.action.MAIN',command)
        self.assertIn('android.intent.category.LAUNCHER',command)
        self.assertEqual(command[-1],'example.app/example.Main')
        self.assertIn('Status: ok',(self.root/'launches.jsonl').read_text())

    def test_capture_retries_only_foreground_races_without_replaying_input(self):
        class CaptureError(RuntimeError):
            pass
        calls = Mock(side_effect=[CaptureError("Foreground changed during capture"), {"id": "SC0001"}])
        class Runtime:
            def __init__(self, run):
                pass
            def capture(self, *args):
                return calls(*args)
        module = SimpleNamespace(Runtime=Runtime, CaptureError=CaptureError)
        runtime = bound_runtime(module, self.root)
        with patch("ach.fresh.time.sleep"):
            self.assertEqual(runtime.capture("screen"), {"id": "SC0001"})
            self.assertEqual(calls.call_count, 2)
            calls.reset_mock(side_effect=True)
            calls.side_effect = CaptureError("Foreground changed during capture")
            with self.assertRaises(CaptureError):
                runtime.capture("screen")
            self.assertEqual(calls.call_count, 3)
            calls.reset_mock(side_effect=True)
            calls.side_effect = CaptureError("left_target: system.permission")
            with self.assertRaises(CaptureError):
                runtime.capture("screen")
            self.assertEqual(calls.call_count, 1)

    def test_changed_or_escaping_evidence_is_rejected(self):
        verify_files(self.root, [{"path": "reference/original.apk", "sha256": digest(self.base)}])
        for item in ({"path": "../elsewhere", "sha256": "0" * 64}, {"path": "reference/original.apk", "sha256": "0" * 64}):
            with self.assertRaises(HarnessError):
                verify_files(self.root, [item])

    def test_rea_uses_explicit_argv_and_checks_apk_digest(self):
        request = dict(operation="method", class_name="example.Main", method_name="onCreate", overload_index=0, query="", purpose="Read body")
        evidence = {"operation": "inspect_android_method", "evidence_id": "ev_test", "subject": {"digest": {"sha256": digest(self.base)}}, "normalized_result": {"body_status": "available"}}
        def run(argv, **kwargs):
            self.assertEqual(argv[2:6], ["inspect-android-method", str(self.base), "example.Main", "onCreate"])
            kwargs["stdout"].write(json.dumps(evidence).encode())
            return subprocess.CompletedProcess(argv, 0)
        with patch("ach.fresh.subprocess.run", side_effect=run):
            record = rea_query(self.root, self.config, request, 1)
            self.assertEqual(record["status"], "ok")
            evidence["subject"]["digest"]["sha256"] = "0" * 64
            with self.assertRaises(HarnessError):
                rea_query(self.root, self.config, request, 2)
        request["class_name"] = "example.Main; delete"
        with patch("ach.fresh.subprocess.run") as run, self.assertRaises(HarnessError):
            rea_query(self.root, self.config, request, 3)
        run.assert_not_called()

    def test_fresh_init_freezes_inputs_and_declares_all_report_outputs(self):
        source = self.root / "incoming"
        source.mkdir()
        with zipfile.ZipFile(source / "base.apk", "w") as apk:
            apk.writestr("AndroidManifest.xml", "fixture")
        original_bytes = (source / "base.apk").read_bytes()
        (source / "split.apk").write_bytes(b"split")
        kit, skill = self.root / "kit", self.root / "skill"
        for relative in ("skills/app-analysis/SKILL.md", "skills/app-analysis/templates/analysis-template.html"):
            path = kit / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        (skill / "scripts").mkdir(parents=True)
        for name in ("capture_app.py", "compress_shot.ps1"):
            (skill / "scripts" / name).write_text("fixture")
        adb, aapt2 = self.root / "adb.exe", self.root / "aapt2.exe"
        adb.touch()
        aapt2.touch()
        project = self.root / "fresh-project"
        with patch("ach.fresh.installed_tools", return_value=(self.config["rea"], "codex")):
            fresh_project(project, source, kit, skill, adb=adb, aapt2=aapt2)
        workflow = load_workflow(project / "workflow.toml", project)
        self.assertEqual([s["id"] for s in workflow], ["apk-analysis", "rea-deep", "device-survey", "synova-compose", "synova-export"])
        self.assertTrue(workflow[-1]["checkpoint"])
        self.assertIn("reports/coverage.json", workflow[-1]["outputs"])
        config = load(project / "reference/fresh.json")
        self.assertEqual(len(config["inputs"]), 2)
        (source / "base.apk").write_bytes(b"changed outside workspace")
        self.assertEqual((project / "reference/original.apk").read_bytes(), original_bytes)

    def report_fixture(self):
        apk_sha = digest(self.base)
        (self.root / "reports").mkdir()
        (self.root / "reference/tools").mkdir()
        (self.root / "reference/tools/SKILL.md").write_text("Use evidence; no invented observations.")
        (self.root / "reference/tools/analysis-template.html").write_bytes((Path(__file__).parent / "fixtures/synova-template.html").read_bytes())
        write_json(self.root / "analysis/rea-report.json", {"scope": "static-package-only", "apk_sha256": apk_sha, "limitations": ["Package only"],
            "evidence": {"operation": "inspect_android_package", "evidence_id": "ev_package", "subject": {"digest": {"sha256": apk_sha}},
                         "normalized_result": {"package_name": "example.app"}}})
        record = {"id": "E0001", "status": "ok", "request": {"operation": "method"}, "evidence": {"normalized_result": {"body_status": "available", "source": {"text": "showDetail();"}}}}
        write_json(self.root / "analysis/deep.json", {"apk_sha256": apk_sha, "records": [record], "method_evidence_ids": ["E0001"], "limits": ["Bounded"]})
        runtime = {"apk_sha256": apk_sha, "artifacts": [], "run": "logs", "history": [], "captures": [], "actions": [], "reviews": [],
            "stop_reason": "Permission dialog outside target; user must handle", "session": {"installed_attestation": {"sha256": apk_sha}}}
        write_json(self.root / "analysis/runtime.json", runtime)
        result = {"name": "Fixture", "monetization": "Unknown", "core_functions": [{"id": "CF01", "name": "Read detail", "priority": "Bắt buộc",
            "criteria": "Select item opens its detail", "data_source": "Local catalog", "implementation": "Proposed Room catalog",
            "evidence": "Method routes to detail; not runtime verified", "evidence_ids": ["E0001"], "status": "code_only"}],
            "analysis": {"summary": "Browse a catalog.", "flows": [{"name": "Open detail", "steps": ["Home", "Detail"], "capture_ids": [],
                "evidence_ids": ["E0001"], "status": "code_only", "unknowns": ["Runtime blocked"]}], "risks": ["No live verification"], "questions": ["Which source? Prefer licensed data."]},
            "unexplored": ["All device navigation beyond permission gate"]}
        return runtime, result

    def test_fresh_report_exports_partial_result_without_fabricating_screens(self):
        runtime, result = self.report_fixture()
        with patch("ach.fresh.ask", return_value=result):
            compose(self.root, self.config)
        export(self.root, self.config)
        page = (self.root / "reports/analysis.html").read_text(encoding="utf-8")
        self.assertNotIn("{{", page)
        self.assertIn("Không có ảnh công khai", page)
        self.assertEqual(load(self.root / "reports/coverage.json")["captures"], 0)
        self.assertFalse(load(self.root / "reports/coverage.json")["complete"])
        self.assertTrue((self.root / "reports/interaction-map.md").exists())
        self.assertTrue((self.root / "reports/evidence-index.json").exists())

    def test_observed_flow_cannot_be_invented_from_static_evidence(self):
        runtime, result = self.report_fixture()
        result["analysis"]["flows"][0]["status"] = "observed"
        with patch("ach.fresh.ask", return_value=result), self.assertRaises(HarnessError):
            compose(self.root, self.config)
        self.assertFalse((self.root / "analysis/fresh-analysis.json").exists())

    def test_observed_flow_uses_only_a_recorded_contiguous_path(self):
        runtime, result = self.report_fixture()
        for index, name in enumerate(['Home', 'Catalog', 'Detail'], 1):
            cid = f'SC{index:04}'
            runtime['captures'].append({'id':cid,'private':False,'png':'screen.png','jpeg':None,
                'captured_at':'2026-12-01','png_sha256':'0'*64,'content_signature':cid})
            runtime['history'].append({'capture_id':cid,'observation':{'private':False,'name':name,'screen_id':name,
                'components':'List','observation':'Visible '+name,'controls':[]}})
        for index in [1,2]:
            aid = f'AC{index:04}'
            runtime['actions'].append({'id':aid,'from_capture':f'SC{index:04}','to_capture':f'SC{index+1:04}',
                'kind':'tap','purpose':'Open detail','status':'executed'})
            runtime['reviews'].append({'action_id':aid,'observed_note':'Actually opened','screen_id':'detail'})
        write_json(self.root/'analysis/runtime.json',runtime)
        flow = result['analysis']['flows'][0]
        flow.pop('capture_ids')
        flow.update(observed_path='P0001', status='observed', steps=['Invented', 'Other'])
        with patch('ach.fresh.ask', return_value=result): compose(self.root, self.config)
        output = load(self.root/'analysis/fresh-analysis.json')['analysis']['flows'][0]
        self.assertEqual(output['steps'], ['Home','Catalog','Detail'])
        self.assertTrue({'AC0001','AC0002','SC0001','SC0003'} <= set(output['evidence_ids']))

    def test_report_deduplicates_same_view_and_separates_unreviewed_from_private(self):
        runtime, result = self.report_fixture()
        jpeg = b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x01\x00\x01\x01\xff\xd9"
        (self.root / "logs/screen.jpg").write_bytes(jpeg)
        for index in range(1, 4):
            cid = f"SC{index:04}"
            runtime["captures"].append({"id": cid, "private": False, "png": "screen.png", "jpeg": "screen.jpg",
                "captured_at": "2026-12-01", "png_sha256": "0" * 64, "content_signature": "same-view"})
            if index < 3:
                runtime["history"].append({"capture_id": cid, "observation": {"private": False, "name": "Catalog",
                    "screen_id": f"model-name-{index}", "components": "List", "observation": "Visible catalog", "controls": []}})
        write_json(self.root / "analysis/runtime.json", runtime)
        with patch("ach.fresh.ask", return_value=result):
            compose(self.root, self.config)
        self.assertEqual(len(load(self.root / "analysis/fresh-bundle.json")["screens"]), 1)
        coverage = load(self.root / "analysis/fresh-analysis.json")["coverage"]
        self.assertEqual(coverage["private_captures"], [])
        self.assertEqual(coverage["unreviewed_captures"], ["SC0003"])

    def test_private_observation_is_not_sent_to_report_writer_or_embedded(self):
        runtime, result = self.report_fixture()
        runtime["captures"] = [{"id": "SC0001", "private": True}]
        runtime["history"] = [{"capture_id": "SC0001", "observation": {"private": True, "name": "PRIVATE_SENTINEL", "components": "PRIVATE_SENTINEL"}}]
        write_json(self.root / "analysis/runtime.json", runtime)
        with patch("ach.fresh.ask", return_value=result) as writer:
            compose(self.root, self.config)
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps(writer.call_args.args[3]))
        export(self.root, self.config)
        self.assertNotIn("PRIVATE_SENTINEL", (self.root / "reports/analysis.html").read_text(encoding="utf-8"))
        self.assertEqual(load(self.root / "reports/coverage.json")["private_captures"], ["SC0001"])

    def test_large_survey_keeps_full_evidence_but_sends_a_bounded_document_projection(self):
        runtime,result=self.report_fixture()
        jpeg=b'\xff\xd8\xff\xc0\x00\x08\x08\x00\x01\x00\x01\x01\xff\xd9'
        (self.root/'logs/screen.jpg').write_bytes(jpeg)
        for index in range(1,31):
            cid=f'SC{index:04}'
            runtime['captures'].append({'id':cid,'private':False,'png':'screen.png','jpeg':'screen.jpg',
                'captured_at':'2026-12-01','png_sha256':'0'*64,'content_signature':cid})
            runtime['history'].append({'capture_id':cid,'observation':{'private':False,'name':'Catalog','screen_id':'catalog',
                'components':'List','observation':'Visible catalog','controls':[{'purpose':'Long raw inventory '*100}]*20}})
            if index>1:
                aid=f'AC{index:04}'
                runtime['actions'].append({'id':aid,'from_capture':f'SC{index-1:04}','to_capture':cid,'kind':'tap',
                    'purpose':'Open catalog','status':'executed','tool_note':'RAW_METADATA '*1000})
                runtime['reviews'].append({'action_id':aid,'observed_note':'Observed catalog','screen_id':'catalog'})
        write_json(self.root/'analysis/runtime.json',runtime)
        with patch('ach.fresh.ask',return_value=result) as writer:
            compose(self.root,self.config)
        self.assertLess(len(json.dumps(writer.call_args.args[3]).encode()),250_000)
        self.assertGreater((self.root/'analysis/fresh-bundle.json').stat().st_size,250_000)
        self.assertIn('RAW_METADATA',load(self.root/'analysis/fresh-bundle.json')['records']['AC0002']['text'])


if __name__ == "__main__":
    unittest.main()
