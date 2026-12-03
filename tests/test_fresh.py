from copy import deepcopy
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import MagicMock, Mock, patch

from ach.engine import HarnessError, digest, load_workflow
from ach.fresh import android_xml, bound_runtime, cached_observation, check, compose, confirm_native_replay, continue_survey, export, decision_from, device_session, foreground_from, fresh_project, known_native_observation, launch_entry, load, make_observed_paths, observation_schema, rea_query, record_wait, survey, ui_navigation, verify_files, QUERY
from ach.integrations import write_json
from ach.navigation import Navigation, semantic_signature, interaction_signature, state_id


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

    def test_navigation_blocks_covered_row_but_allows_revealed_row_and_parent_container(self):
        class CaptureError(RuntimeError): pass
        row=dict(self.control, fingerprint='row', package='example.app', enabled=True,
            bounds=[0,1332,720,1512], clickable=True, scrollable=False)
        overlay=dict(row,id='C0008',fingerprint='start',text='Start',bounds=[45,1361,675,1487])
        source=dict(self.capture,controls=[row,overlay],ui_dump_status='ok',layout_signature='layout')
        module=SimpleNamespace(CaptureError=CaptureError,parse_ui=Mock(),select_control=Mock(return_value=row))
        runtime=Mock(package='example.app')
        runtime.captures.return_value=[source]
        runtime.record.side_effect=lambda **record:record
        runtime.capture.return_value={'id':'SC0002','content_signature':'new','layout_signature':'new'}
        decision={'from_capture':'SC0001','kind':'tap','effect':'navigation','purpose':'Open exercise instructions',
            'code_evidence':['E0001'],'ui_evidence':['SC0001'],'grounding':'code_and_ui','target':{'control_id':'C0001'}}
        module.parse_ui.return_value=([row,overlay],'layout')
        result=ui_navigation(runtime,module,decision)
        self.assertEqual(result['status'],'blocked')
        self.assertIn('overlaps',result['reason'])
        self.assertFalse(result['input_sent'])
        runtime.adb.assert_not_called()
        row['bounds']=[0,946,720,1138]
        container=dict(row,id='C0009',fingerprint='container',bounds=[0,582,720,1512])
        module.parse_ui.return_value=([row,overlay,container],'layout')
        with patch('ach.fresh.time.sleep'):
            self.assertEqual(ui_navigation(runtime,module,decision)['status'],'executed')
        runtime.adb.assert_called_once_with('shell','input','tap','360','1042')

    def test_unrelated_ad_change_allows_exact_target_but_overlay_or_activity_change_blocks(self):
        class CaptureError(RuntimeError):pass
        target=dict(self.control,fingerprint='target',package='example.app',enabled=True,bounds=[0,0,20,40],clickable=True,scrollable=False)
        ad=dict(target,id='C0002',text='Ad',fingerprint='ad-before',bounds=[100,100,200,200])
        source=dict(self.capture,controls=[target,ad],ui_dump_status='ok',layout_signature='before',activity='Main')
        module=SimpleNamespace(CaptureError=CaptureError,parse_ui=Mock(),select_control=Mock(return_value=target))
        runtime=Mock(package='example.app',last_android_layout=None)
        runtime.guard.return_value=('example.app','Main');runtime.captures.return_value=[source]
        runtime.record.side_effect=lambda **record:record
        runtime.capture.return_value={'id':'SC0002','content_signature':'after','layout_signature':'after'}
        observation=deepcopy(self.observation);observation['next']['code_evidence']=[]
        decision=decision_from(observation,self.capture,[],set())[0][0]
        changed=dict(ad,fingerprint='ad-after',text='New ad')
        live=dict(target,id='C0009',fingerprint='renumbered-target')
        module.parse_ui.return_value=([live,changed],'after')
        with patch('ach.fresh.time.sleep'):result=ui_navigation(runtime,module,decision)
        self.assertEqual(result['status'],'executed')
        self.assertEqual(result['control_id'],'C0001')
        self.assertEqual(result['live_control_id'],'C0009')
        runtime.adb.assert_called_once_with('shell','input','tap','10','20')
        runtime.adb.reset_mock();changed['bounds']=[0,0,30,50]
        self.assertEqual(ui_navigation(runtime,module,decision)['status'],'blocked')
        runtime.adb.assert_not_called()
        changed['bounds']=[100,100,200,200];runtime.guard.return_value=('example.app','Other')
        self.assertEqual(ui_navigation(runtime,module,decision)['status'],'blocked')
        runtime.adb.assert_not_called()
        runtime.guard.return_value=('example.app','Main')
        for c in (target,live):c.update(text='',description='btnIcon',labels=[])
        sibling=dict(target,id='C0003',bounds=[40,0,60,40])
        source['controls'].append(sibling)
        module.parse_ui.return_value=([live,sibling,changed],'after')
        with patch('ach.fresh.time.sleep'):self.assertEqual(ui_navigation(runtime,module,decision)['status'],'executed')
        runtime.adb.reset_mock()
        module.parse_ui.return_value=([live,dict(live,id='C0010'),changed],'after')
        self.assertEqual(ui_navigation(runtime,module,decision)['status'],'blocked')
        runtime.adb.assert_not_called()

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

    def test_live_selector_uses_current_bounds_when_only_animation_geometry_changes(self):
        class CaptureError(RuntimeError): pass
        layout = [{'class':'Card','text':'Recipes','bounds':'[0,0][20,40]','interactions':['CLICKABLE']}]
        original = dict(self.control, fingerprint='before', package='example.app', enabled=True,
            bounds=[0,0,20,40], clickable=True, scrollable=False)
        live = dict(original, id='C0009', fingerprint='after', bounds=[100,100,120,140])
        source = dict(self.capture, controls=[original], ui_dump_status='ok', layout_signature='before',
            navigation_signature=semantic_signature(layout))
        layout[0]['bounds'] = '[100,100][120,140]'
        module = SimpleNamespace(CaptureError=CaptureError, parse_ui=Mock(return_value=([live], 'after')),
            select_control=Mock(return_value=original))
        runtime = Mock(package='example.app', last_android_layout={'returncode':0,'stdout':json.dumps(layout)})
        runtime.captures.return_value = [source]
        runtime.record.side_effect = lambda **r:r
        runtime.capture.return_value = {'id':'SC0002','content_signature':'new','layout_signature':'after'}
        self.observation['next']['code_evidence'] = []
        decision = decision_from(self.observation, self.capture, [], set())[0][0]
        with patch('ach.fresh.time.sleep'):
            self.assertEqual(ui_navigation(runtime, module, decision)['status'], 'executed')
        runtime.adb.assert_called_once_with('shell','input','tap','110','120')
        runtime.adb.reset_mock()
        module.parse_ui.return_value = ([live, dict(live,id='C0010')], 'after')
        self.assertEqual(ui_navigation(runtime, module, decision)['status'], 'blocked')
        runtime.adb.assert_not_called()
        layout[0]['text'] = 'Submit'
        runtime.last_android_layout['stdout'] = json.dumps(layout)
        self.assertEqual(ui_navigation(runtime, module, decision)['status'], 'blocked')
        runtime.adb.assert_not_called()
        layout[0]['text'] = 'Recipes'
        layout.append({'class':'TextView','resource-id':'example.app:id/tv_time','text':'00:28'})
        source['interaction_signature'] = interaction_signature(layout)
        layout[-1]['text'] = '00:27'
        runtime.last_android_layout['stdout'] = json.dumps(layout)
        module.parse_ui.return_value = ([live], 'after')
        with patch('ach.fresh.time.sleep'):
            self.assertEqual(ui_navigation(runtime, module, decision)['status'], 'executed')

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
        self.assertEqual([Path(p) for p in call.args[0][-2:]], [self.base, self.split])

    def test_explicit_test_apk_is_attested_separately_from_original_splits(self):
        test_apk=self.root/'reference/test.apk';test_apk.write_bytes(b'noads')
        self.config['runtime_inputs']=[{'path':'reference/test.apk','sha256':digest(test_apk)}]
        module,runtime=self.fake_device(installed=False)
        original=module.apk_identity.return_value
        module.apk_identity.side_effect=[original,dict(original,sha256=digest(test_apk))]
        module.execute.side_effect=lambda command,**kwargs: b'SERIAL device\n' if command[1]=='devices' else b'Success\n' if 'install' in command else b''
        runtime.marker.return_value={'paths':['/base.apk']}
        runtime.adb.side_effect=lambda *args,**kwargs:Path(args[2]).write_bytes(b'noads')
        with patch('ach.fresh.bound_runtime',return_value=runtime):device_session(self.root,self.config,module)
        session=load(next((self.root/'logs').glob('runtime-*/session.json')))
        self.assertEqual(session['original_apk']['sha256'],digest(self.base))
        self.assertEqual(session['runtime_apk']['sha256'],digest(test_apk))
        self.assertEqual(session['installed_attestation']['apk_set_sha256'],[digest(test_apk)])
        self.assertTrue(any(Path(c.args[0][-1])==test_apk and 'install' in c.args[0] for c in module.execute.call_args_list))
        (self.root/'runtime/active.json').unlink()
        module,runtime=self.fake_device()
        module.apk_identity.side_effect=[original,dict(original,package='other.app')]
        with patch('ach.fresh.bound_runtime',return_value=runtime),self.assertRaisesRegex(HarnessError,'package and versionCode'):
            device_session(self.root,self.config,module)
        runtime.adb.assert_not_called()

    def test_multiple_devices_require_selection(self):
        module, runtime = self.fake_device(devices=b"A device\nB device\n")
        with patch("ach.fresh.bound_runtime", return_value=runtime), self.assertRaises(HarnessError):
            device_session(self.root, self.config, module)
        runtime.adb.assert_not_called()

    def test_report_checkpoint_does_not_open_rea_or_touch_device(self):
        (self.root/'runtime').mkdir()
        write_json(self.root/'runtime/active.json',{'run':'logs'})
        write_json(self.root/'logs/agent-history.json',[{'capture_id':'SC0001'}])
        project=MagicMock(root=self.root)
        project.workflow.return_value=[{'id':'apk-analysis','checkpoint':False},{'id':'device-survey','checkpoint':False},{'id':'synova-export','checkpoint':True}]
        project.rows.return_value=[{'state':'COMPLETED'},{'state':'BLOCKED'},{'state':'PENDING'}]
        continue_survey(project,'Exit branch blocked',report_only=True)
        self.assertTrue((self.root/'runtime/report-request.json').exists())
        with patch('ach.fresh.rea_session') as rea,patch('ach.fresh.device_session') as device,patch('ach.fresh.capture_module'),patch('ach.fresh.bound_runtime') as runtime,patch('ach.fresh.finish_survey') as finish:
            survey(self.root,self.config)
            rea.assert_not_called();device.assert_not_called();runtime.return_value.capture.assert_not_called()
            self.assertEqual(finish.call_args.args[2],[{'capture_id':'SC0001'}])
            self.assertIn('coverage incomplete',finish.call_args.args[3])
        continue_survey(project,'Device ready again')
        self.assertFalse((self.root/'runtime/report-request.json').exists())
        project.rows.return_value[-1]['state']='COMPLETED'
        with self.assertRaisesRegex(HarnessError,'already approved'):
            continue_survey(project,'Must not replace approved report',report_only=True)

    def test_report_checkpoint_rejects_a_request_for_another_apk(self):
        (self.root/'runtime').mkdir()
        write_json(self.root/'runtime/report-request.json',{'apk_sha256':'wrong','note':'Blocked'})
        with patch('ach.fresh.capture_module') as module,self.assertRaisesRegex(HarnessError,'does not match'):
            survey(self.root,self.config)
        module.assert_not_called()

    def test_device_switch_requires_selection_before_installing_or_pulling(self):
        module,runtime=self.fake_device()
        (self.root/'runtime').mkdir()
        write_json(self.root/'runtime/active.json',{'run':'logs'})
        runtime.session={'serial':'OLD'}
        with patch('ach.fresh.bound_runtime',return_value=runtime),self.assertRaisesRegex(HarnessError,'continue-survey --serial'):
            device_session(self.root,self.config,module)
        runtime.adb.assert_not_called()

    def test_device_switch_preserves_evidence_and_commits_only_after_full_attestation(self):
        (self.root/'runtime').mkdir()
        write_json(self.root/'runtime/active.json',{'run':'logs'})
        write_json(self.root/'runtime/device.json',{'serial':'SERIAL','note':'Old phone disconnected','apk_sha256':digest(self.base)})
        previous={'serial':'OLD','installed_attestation':{'sha256':digest(self.base)}}
        captures=[{'id':'SC0001'}]
        write_json(self.root/'logs/captures.json',captures)
        for matches in [False,True]:
            with self.subTest(hashes_match=matches):
                write_json(self.root/'logs/session.json',previous)
                module,runtime=self.fake_device(hashes_match=matches)
                runtime.session=deepcopy(previous);runtime.captures.return_value=captures
                with patch('ach.fresh.bound_runtime',return_value=runtime):
                    if matches:device_session(self.root,self.config,module)
                    else:
                        with self.assertRaisesRegex(HarnessError,'hashes differ'):device_session(self.root,self.config,module)
                session=load(self.root/'logs/session.json')
                self.assertEqual(load(self.root/'logs/captures.json'),captures)
                if matches:
                    self.assertEqual(session['serial'],'SERIAL')
                    self.assertEqual(session['previous_devices'],[dict(previous,capture_ids=['SC0001'])])
                    self.assertEqual(session['installed_attestation']['apk_set_sha256'],sorted([digest(self.base),digest(self.split)]))
                else:self.assertEqual(session,previous)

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
        old.update(app_image_sha256='same-app-pixels',app_frame=[0,72,720,1512])
        current.update(app_image_sha256='same-app-pixels',app_frame=[0,72,720,1512],png_sha256='new-status-clock')
        self.assertIsNotNone(cached_observation(current, {old['id']:old}, history))
        self.assertIsNone(cached_observation(current | {'app_image_sha256':'loading-overlay'}, {old['id']:old}, history))
        self.assertIsNone(cached_observation(current | {'app_frame':[0,0,720,1600]}, {old['id']:old}, history))
        history[0]['observation']['state_kind'] = 'loading'
        self.assertIsNone(cached_observation(current, {old['id']: old}, history))

    def test_cached_review_describes_the_actual_before_after_pair(self):
        home = dict(self.capture,activity='Home',png_sha256='home')
        detail = dict(self.capture,id='SC0002',activity='Detail',content_signature='detail',png_sha256='detail')
        current = dict(home,id='SC0003')
        observation = dict(self.observation,name='Home',state_kind='screen',queries=[],observed_transition=False)
        history=[{'capture_id':home['id'],'observation':observation},
            {'capture_id':detail['id'],'observation':dict(observation,name='Detail')}]
        action={'id':'AC0002','from_capture':detail['id'],'to_capture':current['id']}
        cached=cached_observation(current,{home['id']:home,detail['id']:detail},history,detail,action)
        self.assertTrue(cached['observed_transition'])
        self.assertIn('SC0002',cached['observation'])
        self.assertIn('SC0003',cached['observation'])
        self.assertIn('AC0002',cached['observation'])

    def test_native_lookup_accepts_known_ui_but_rejects_opaque_or_changed_screens(self):
        old=dict(self.capture,activity='Home',png_sha256='old',ui_dump_status='ok')
        current=dict(old,id='SC0002',png_sha256='different-animation')
        observation=dict(self.observation,name='Home',state_kind='screen',queries=[])
        history=[{'capture_id':old['id'],'observation':observation}]
        xml=b'<hierarchy><node class="android.widget.LinearLayout"/></hierarchy>'
        self.assertIsNotNone(known_native_observation(current,{old['id']:old},history,xml))
        self.assertIsNone(known_native_observation(current,{old['id']:old},history,b'<hierarchy><node class="android.webkit.WebView"/></hierarchy>'))
        self.assertIsNone(known_native_observation(current|{'content_signature':'changed'},{old['id']:old},history,xml))
        observation['private']=True
        self.assertIsNone(known_native_observation(current,{old['id']:old},history,xml))

    def test_native_replay_records_no_new_visual_edge(self):
        nav=Navigation(self.root/'navigation.json','apk')
        before=dict(self.capture,activity='A');after=dict(self.capture,id='SC0002',activity='B',content_signature='B')
        branch={'selector':{},'kind':'tap','direction':'up','purpose':'Open B','effect':'navigation','priority':1,'status':'pending'}
        sid=nav.observe(before,{'name':'A','private':False},[branch]);branch=nav.choose(sid)[0]
        nav.begin(sid,branch,'old')
        action={'id':'AC0001','intent_id':'old','from_capture':before['id'],'to_capture':after['id'],'status':'executed','input_sent':True}
        nav.result(sid,branch,action);nav.review(action,before,after,{'name':'B','private':False})
        actual_before=dict(before,id='SC0003');actual_after=dict(after,id='SC0004')
        nav.begin(sid,branch,'new');action=dict(action,id='AC0002',intent_id='new',from_capture='SC0003',to_capture='SC0004',replay_evidence='AC0001')
        nav.result(sid,branch,action)
        runtime=Mock();runtime.file.return_value=self.root/'reviews.json'
        self.assertTrue(confirm_native_replay(runtime,nav,action,actual_before,actual_after))
        self.assertEqual(len(nav.data['edges']),1)
        self.assertEqual(load(self.root/'reviews.json')[0]['review_mode'],'native_signature')
        self.assertEqual(nav.data['nodes'][sid]['branches'][branch['id']]['action_id'],'AC0001')
        self.assertFalse(confirm_native_replay(runtime,nav,action,actual_before,actual_after|{'content_signature':'unexpected'}))

    def test_failed_rea_rpc_is_retained_without_ending_the_investigation(self):
        request=dict(operation='class',class_name='example.Main',method_name='',overload_index=0,query='',purpose='Read class')
        rpc=Mock(side_effect=HarnessError('REA MCP error: missing overload'))
        record=rea_query(self.root,self.config,request,1,rpc)
        self.assertEqual(record['status'],'failed')
        self.assertTrue((self.root/record['path']).exists())
        rpc.side_effect=None
        rpc.return_value={'structuredContent':{'operation':'inspect_android_class','evidence_id':'ev_next',
            'subject':{'digest':{'sha256':digest(self.base)}}}}
        self.assertEqual(rea_query(self.root,self.config,request,2,rpc)['status'],'ok')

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

    def test_foreground_retries_transient_null_focus_only(self):
        class CaptureError(RuntimeError): pass
        class Runtime:
            def __init__(self, run):
                self.session={'allowed_ui_packages':['app.target']}
        runtime=bound_runtime(SimpleNamespace(Runtime=Runtime,CaptureError=CaptureError,text_output=lambda x:x),self.root)
        runtime.adb=Mock(side_effect=['mCurrentFocus=null','mCurrentFocus=Window{1 u0 app.target/.Main}'])
        with patch('ach.fresh.time.sleep') as sleep:
            self.assertEqual(runtime.foreground(),('app.target','.Main'))
            self.assertEqual(runtime.adb.call_count,2)
            sleep.assert_called_once_with(0.5)
            runtime.adb=Mock(return_value='mCurrentFocus=null')
            with self.assertRaisesRegex(CaptureError,'Foreground has no app activity'): runtime.foreground()
            self.assertEqual(runtime.adb.call_count,3)
            runtime.adb=Mock(return_value='mCurrentFocus=Window{1 u0 system.permission/.Dialog}')
            with self.assertRaisesRegex(CaptureError,'left_target'): runtime.foreground()
            self.assertEqual(runtime.adb.call_count,1)

    def test_exact_capture_cache_can_preserve_scoped_ids_for_unlabelled_icons(self):
        old = dict(self.capture, activity='Main',png_sha256='same-pixels')
        old['controls'] = [dict(self.control,id='C0001'),dict(self.control,id='C0002')]
        observation = dict(self.observation,state_kind='screen',queries=[],
            controls=[{'control_id':c['id'],'effect':'navigation'} for c in old['controls']])
        current = deepcopy(old);current['id']='SC0002'
        history=[{'capture_id':old['id'],'observation':observation}]
        cached=cached_observation(current,{old['id']:old},history)
        self.assertEqual([c['control_id'] for c in cached['controls']],['C0001','C0002'])
        current['controls'][0]['bounds']=[1,2,3,4]
        self.assertIsNone(cached_observation(current,{old['id']:old},history))

    def test_wait_route_requires_real_images_and_review_without_sending_input(self):
        navigation = Navigation(self.root/'navigation.json','apk')
        before = dict(self.capture,activity='Splash')
        after = dict(self.capture,id='SC0002',activity='Home',content_signature='loaded')
        navigation.observe(before,{'name':'Loading','private':False},[])
        runtime = Mock()
        runtime.record.side_effect=lambda **record:dict(record,id='AC0001')
        action=record_wait(runtime,navigation,before,after,[],self.root/'intents.json')
        self.assertEqual(navigation.data['edges'],[])
        runtime.adb.assert_not_called()
        navigation.review(action,before,after,{'name':'Home','private':False})
        self.assertEqual(navigation.data['edges'][0]['kind'],'wait')
        self.assertFalse(action['input_sent'])
        navigation.observe(after,{'name':'Home','private':False},[{'selector':{},'kind':'tap','direction':'up',
            'purpose':'Open details','effect':'navigation','priority':1,'status':'pending'}])
        branch,replaying=navigation.choose(state_id(before))
        self.assertTrue(replaying)
        self.assertEqual(branch['kind'],'wait')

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
        with patch('ach.fresh.capture_tree',return_value=subprocess.CompletedProcess([],0,b'[]',b'')) as run:
            self.assertIn(b'android-cli-flat',runtime.dump_ui())
            self.assertIn('--no-idle',run.call_args.args[0])
        with patch('ach.fresh.capture_tree',side_effect=subprocess.TimeoutExpired('android',30)), patch('ach.fresh.time.sleep') as sleep:
            self.assertIn(b'uiautomator', runtime.dump_ui())
        sleep.assert_called_once_with(1.5)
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

    def test_restart_recovery_checks_installation_and_only_restarts_the_target_package(self):
        runtime=Mock(package='example.app')
        runtime.adb.side_effect=[b'example.app/example.Main\n',b'',b'Status: ok\n']
        runtime.file.return_value=self.root/'launches.jsonl'
        launch_entry(runtime,SimpleNamespace(text_output=lambda b:b.decode()),restart=True)
        runtime.check_installation.assert_called_once()
        commands=[c.args for c in runtime.adb.call_args_list]
        self.assertEqual(commands[1],('shell','am','force-stop','example.app'))
        self.assertEqual(commands[2][-1],'example.app/example.Main')
        self.assertEqual(len(commands),3)
        self.assertTrue(json.loads((self.root/'launches.jsonl').read_text())['restart'])
        runtime.adb.reset_mock()
        runtime.adb.side_effect=[b'example.app/example.Main\n']
        runtime.check_installation.side_effect=RuntimeError('Installed package changed')
        with self.assertRaisesRegex(RuntimeError,'package changed'):
            launch_entry(runtime,SimpleNamespace(text_output=lambda b:b.decode()),restart=True)
        self.assertEqual(runtime.adb.call_count,1)

    def test_capture_retries_only_foreground_races_without_replaying_input(self):
        class CaptureError(RuntimeError):
            pass
        calls = Mock(side_effect=[CaptureError("Foreground changed during capture"), {"id": "SC0001"}])
        class Runtime:
            def __init__(self, run):
                self.session={'serial':'SERIAL'}
                self.run=run
            def captures(self):
                return [{'id':'SC0001'}]
            def file(self,name):
                return self.run/name
            def capture(self, *args):
                return calls(*args)
        module = SimpleNamespace(Runtime=Runtime, CaptureError=CaptureError)
        runtime = bound_runtime(module, self.root)
        with patch("ach.fresh.time.sleep"):
            self.assertEqual(runtime.capture("screen"), {"id": "SC0001","device_serial":"SERIAL"})
            self.assertEqual(load(self.root/'captures.json')[0]['device_serial'],'SERIAL')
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
        verify_files(self.root, [{"path": r"reference\original.apk", "sha256": digest(self.base)}])
        for item in ({"path": "../elsewhere", "sha256": "0" * 64}, {"path": r"..\elsewhere", "sha256": "0" * 64}, {"path": "reference/original.apk", "sha256": "0" * 64}):
            with self.assertRaises(HarnessError):
                verify_files(self.root, [item])

    def test_rea_uses_explicit_argv_and_checks_apk_digest(self):
        request = dict(operation="method", class_name="example.Main", method_name="onCreate", overload_index=0, query="", purpose="Read body")
        evidence = {"operation": "inspect_android_method", "evidence_id": "ev_test", "subject": {"digest": {"sha256": digest(self.base)}}, "normalized_result": {"body_status": "available"}}
        def run(argv, logs, **kwargs):
            self.assertEqual(argv[2:6], ["inspect-android-method", str(self.base), "example.Main", "onCreate"])
            (logs / "stdout.json").write_text(json.dumps(evidence))
            return 0
        with patch("ach.fresh.run_rea_cli", side_effect=run):
            record = rea_query(self.root, self.config, request, 1)
            self.assertEqual(record["status"], "ok")
            self.assertNotIn("\\", record["path"])
            evidence["subject"]["digest"]["sha256"] = "0" * 64
            with self.assertRaises(HarnessError):
                rea_query(self.root, self.config, request, 2)
        request["class_name"] = "example.Main; delete"
        with patch("ach.fresh.run_rea_cli") as run, self.assertRaises(HarnessError):
            rea_query(self.root, self.config, request, 3)
        run.assert_not_called()

    def test_rea_mcp_reply_preserves_raw_evidence_and_checks_apk_digest(self):
        request = dict(operation='method',class_name='example.Main',method_name='onCreate',overload_index=0,query='',purpose='Read body')
        evidence = {'operation':'inspect_android_method','evidence_id':'ev_mcp','subject':{'digest':{'sha256':digest(self.base)}},
            'normalized_result':{'body_status':'available'}}
        rpc = Mock(return_value={'content':[{'type':'text','text':json.dumps(evidence)}]})
        record = rea_query(self.root, self.config, request, 1, rpc)
        self.assertEqual(record['status'], 'ok')
        self.assertEqual(rpc.call_args.args[1]['arguments']['overload_index'], 0)
        self.assertEqual(rpc.call_args.args[1]['arguments']['detail'], 'complete')
        self.assertTrue((self.root/record['path']).with_name('rpc.json').exists())
        evidence.update(evidence_format=2,subject={'identity':{'kind':'file','format':'apk','sha256':digest(self.base),'selection':None}})
        rpc.return_value={'structuredContent':evidence}
        self.assertEqual(rea_query(self.root,self.config,request,2,rpc)['evidence'],evidence)
        evidence['subject']['identity']['sha256'] = '0'*64
        rpc.return_value = {'structuredContent':evidence}
        with self.assertRaises(HarnessError): rea_query(self.root, self.config, request, 2, rpc)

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
        with patch("ach.fresh.installed_tools", return_value=(self.config["rea"], "codex")), patch("ach.fresh.apktool_settings", return_value={"jar":"apktool.jar", "sha256":"0"*64, "java":"java"}):
            runtime_apk=self.root/'test.apk';runtime_apk.write_bytes(b'noads')
            fresh_project(project, source, kit, skill, adb=adb, aapt2=aapt2,runtime_apk=runtime_apk)
        workflow = load_workflow(project / "workflow.toml", project)
        self.assertEqual([s["id"] for s in workflow], ["apk-analysis", "rea-deep", "data-model", "device-survey", "evidence-agents", "synova-compose", "synova-export"])
        self.assertTrue(workflow[-1]["checkpoint"])
        self.assertIn("reports/coverage.json", workflow[-1]["outputs"])
        self.assertIn("analysis/assets.json", workflow[1]["outputs"])
        self.assertIn("reports/assets.md", workflow[1]["outputs"])
        self.assertIn("analysis/asset-selection.json", workflow[1]["outputs"])
        self.assertIn("reports/asset-selection.md", workflow[1]["outputs"])
        self.assertNotIn("analysis/asset-selection.json", workflow[4]["outputs"])
        config = load(project / "reference/fresh.json")
        self.assertEqual(config['asset_catalog_version'], 2)
        self.assertIn('apktool', config)
        self.assertEqual(len(config["inputs"]), 2)
        self.assertEqual(config['runtime_inputs'],[{'path':'reference/runtime/test.apk','sha256':digest(runtime_apk)}])
        self.assertEqual((project/'reference/runtime/test.apk').read_bytes(),b'noads')
        (source / "base.apk").write_bytes(b"changed outside workspace")
        self.assertEqual((project / "reference/original.apk").read_bytes(), original_bytes)

    def test_skip_specialists_omits_evidence_agents_stage_but_keeps_cpu_asset_selection(self):
        from ach.assets import extract_assets
        for path in (self.base, self.split):
            with zipfile.ZipFile(path, "w") as apk:
                apk.writestr("AndroidManifest.xml", "fixture")
                apk.writestr("assets/items.json", '[{"id":1}]')
        for item, path in zip(self.config["inputs"], (self.base, self.split)):
            item["sha256"] = digest(path)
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
        project = self.root / "skip-specialists"
        with patch("ach.fresh.installed_tools", return_value=(self.config["rea"], "codex")), patch("ach.fresh.apktool_settings", return_value={"jar":"apktool.jar", "sha256":"0"*64, "java":"java"}):
            fresh_project(project, self.base, kit, skill, adb=adb, aapt2=aapt2, skip_specialists=True)
        workflow = load_workflow(project / "workflow.toml", project)
        self.assertEqual([s["id"] for s in workflow], ["apk-analysis", "rea-deep", "data-model", "device-survey", "synova-compose", "synova-export"])
        self.assertEqual(load(project / "reference/fresh.json")["specialist_agents"], 0)
        self.assertIn("analysis/asset-selection.json", workflow[1]["outputs"])
        _, result = self.report_fixture()
        extract_assets(self.root, self.config)
        self.config["specialist_agents"] = 0
        with self.report_writer(result):
            compose(self.root, self.config)
            export(self.root, self.config)
        inputs = [i["path"] for i in load(self.root / "reports/evidence-index.json")["inputs"]]
        self.assertIn("analysis/asset-selection.json", inputs)
        self.assertIn("reports/asset-selection.md", inputs)
        self.assertNotIn("analysis/agents.json", inputs)
        (self.root/"reports/asset-selection.md").write_text("stale derived report",encoding="utf-8")
        with patch("ach.fresh.ask") as model, self.assertRaisesRegex(HarnessError,"Asset selection differs"):
            compose(self.root,self.config)
        model.assert_not_called()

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
            "analysis": {"summary": "Browse a catalog.", "flows": [{"name": "Open detail", "steps": ["Home", "Detail"], "observed_path": "", "path_kind":"business",
                "evidence_ids": ["E0001"], "status": "code_only", "unknowns": ["Runtime blocked"]}], "risks": ["No live verification"], "questions": ["Which source? Prefer licensed data."]},
            "unexplored": ["All device navigation beyond permission gate"]}
        return runtime, result

    def report_writer(self, result):
        return patch('ach.fresh.ask',side_effect=lambda root,config,instruction,data,schema:check(deepcopy(result),schema))

    def test_fresh_report_exports_partial_result_without_fabricating_screens(self):
        runtime, result = self.report_fixture()
        with self.report_writer(result):
            compose(self.root, self.config)
        export(self.root, self.config)
        page = (self.root / "reports/analysis.html").read_text(encoding="utf-8")
        self.assertNotIn("{{", page)
        self.assertIn("Không có ảnh công khai", page)
        self.assertEqual(load(self.root / "reports/coverage.json")["captures"], 0)
        self.assertFalse(load(self.root / "reports/coverage.json")["complete"])
        self.assertTrue((self.root / "reports/interaction-map.md").exists())
        self.assertTrue((self.root / "reports/evidence-index.json").exists())

    def test_asset_catalog_reaches_report_and_export_checks_extracted_bytes(self):
        from ach.assets import extract_assets
        for path in (self.base, self.split):
            with zipfile.ZipFile(path, 'w') as apk:
                apk.writestr('assets/items.json', '[{"title":"DO_NOT_UPLOAD_VALUE"}]')
        for item, path in zip(self.config['inputs'], (self.base, self.split)):
            item['sha256'] = digest(path)
        runtime, result = self.report_fixture()
        catalog = extract_assets(self.root, self.config)
        with self.report_writer(result) as writer:
            compose(self.root, self.config)
        self.assertIn('ASSETS', writer.call_args.args[3]['records'])
        self.assertNotIn('DO_NOT_UPLOAD_VALUE', json.dumps(writer.call_args.args[3]['records']['ASSETS']))
        export(self.root, self.config)
        self.assertIn('analysis/assets.json', [i['path'] for i in load(self.root/'reports/evidence-index.json')['inputs']])
        self.assertIn('reports/assets.md', (self.root/'reports/analysis.html').read_text(encoding='utf-8'))
        target = next(e for e in catalog['entries'] if e['status'] == 'extracted')
        (self.root/target['path']).write_text('tampered')
        with self.assertRaisesRegex(HarnessError, 'Asset evidence changed'):
            export(self.root, self.config)
        with self.report_writer(result) as writer, self.assertRaisesRegex(HarnessError, 'Asset evidence changed'):
            compose(self.root, self.config)
        writer.assert_not_called()

    def test_observed_flow_cannot_be_invented_from_static_evidence(self):
        runtime, result = self.report_fixture()
        result["analysis"]["flows"][0]["status"] = "observed"
        with self.report_writer(result), self.assertRaises(HarnessError):
            compose(self.root, self.config)
        self.assertFalse((self.root / "analysis/fresh-analysis.json").exists())

    def test_data_contract_reaches_compose_and_export_provenance(self):
        _,result=self.report_fixture()
        model={'entities':[{'class_name':'app.TrainModel','fields':[{'name':'duration','type':'int'}],'evidence_ids':['E10001']}],
            'local_storage':[],'remote_endpoints':[],'asset_readers':[],'limits':['Units unknown'],'inputs':[],'artifacts':[]}
        write_json(self.root/'analysis/data-model.json',model)
        with patch('ach.data_model.read',return_value=model),self.report_writer(result) as writer:
            compose(self.root,self.config)
            export(self.root,self.config)
        primary=writer.call_args.args[3]['records']['DATA_MODEL']['evidence']
        self.assertEqual(primary['entities'][0]['fields'],{'duration':'int'})
        self.assertIn('analysis/data-model.json',[i['path'] for i in load(self.root/'reports/evidence-index.json')['inputs']])
        (self.root/'analysis/data-model.json').write_text('{}')
        with self.assertRaisesRegex(HarnessError,'Evidence file changed'):
            export(self.root,self.config)

    def test_specialist_reviews_reach_compose_without_becoming_primary_evidence(self):
        from ach.specialists import ROLES
        _, result = self.report_fixture()
        report = {'schema_version':1, 'apk_sha256':digest(self.base), 'inputs':[], 'artifacts':[], 'roles':{}}
        for role in ROLES:
            folder = self.root/'logs'/('agent-'+role)
            folder.mkdir(parents=True)
            answer = {'role':role, 'findings':[{'statement':'Advisory finding', 'evidence_ids':['ROLE_ONLY']}], 'gaps':['Unverified']}
            write_json(folder/'input.json', {'records':{'ROLE_ONLY':{'text':'Only this reviewer saw this record'}}})
            write_json(folder/'output.json', answer)
            for name in ('input.json','output.json'):
                path = folder/name
                report['artifacts'].append({'path':path.relative_to(self.root).as_posix(), 'sha256':digest(path)})
            report['roles'][role] = {'output':(folder/'output.json').relative_to(self.root).as_posix(), 'result':answer}
        write_json(self.root/'analysis/agents.json', report)
        with self.report_writer(result) as writer:
            compose(self.root, self.config)
        data = writer.call_args.args[3]
        self.assertEqual(set(data['specialists']['roles']), set(ROLES))
        self.assertNotIn('ROLE_ONLY', data['records'])
        self.assertNotIn('ROLE_ONLY', json.dumps(writer.call_args.args[4]))
        export(self.root, self.config)
        self.assertIn('analysis/agents.json', [i['path'] for i in load(self.root/'reports/evidence-index.json')['inputs']])
        (self.root/'logs/agent-code/output.json').write_text('{}')
        with self.assertRaisesRegex(HarnessError,'Specialist evidence changed'):
            export(self.root, self.config)

    def test_reviewed_no_change_supports_partial_but_not_observed_core(self):
        runtime,result=self.report_fixture()
        for cid in ['SC0001','SC0002']:
            runtime['captures'].append({'id':cid,'private':False,'png':'screen.png','jpeg':None,'captured_at':'now',
                'png_sha256':'0'*64,'content_signature':'same'})
            runtime['history'].append({'capture_id':cid,'observation':{'private':False,'name':'Home','screen_id':'home',
                'components':'List','observation':'Same screen','controls':[]}})
        runtime['actions']=[{'id':'AC0001','from_capture':'SC0001','to_capture':'SC0002','status':'no_change','kind':'tap','purpose':'No progress'}]
        runtime['reviews']=[{'action_id':'AC0001','observed_note':'Same screen'}]
        write_json(self.root/'analysis/runtime.json',runtime)
        result['core_functions'][0].update(status='observed',evidence_ids=['AC0001'])
        with self.report_writer(result), self.assertRaisesRegex(HarnessError,'Observed core lacks'):
            compose(self.root,self.config)
        result['core_functions'][0]['status']='partial'
        with self.report_writer(result): compose(self.root,self.config)
        core=load(self.root/'analysis/fresh-bundle.json')['core_functions'][0]
        self.assertEqual(core['evidence_ids'],['AC0001','SC0001','SC0002'])

    def test_partial_core_without_public_capture_still_fails(self):
        runtime,result=self.report_fixture()
        result['core_functions'][0]['status']='partial'
        with self.report_writer(result), self.assertRaisesRegex(HarnessError,'Partial core lacks observed capture'):
            compose(self.root,self.config)

    def test_native_replay_review_is_not_reported_as_new_visual_evidence(self):
        runtime,result=self.report_fixture()
        for cid in ['SC0001','SC0002']:
            runtime['captures'].append({'id':cid,'private':False,'png':'screen.png','jpeg':None,'captured_at':'now',
                'png_sha256':'0'*64,'content_signature':cid})
            runtime['history'].append({'capture_id':cid,'observation':{'private':False,'name':cid,'screen_id':cid,
                'components':'List','observation':'Known screen','controls':[]}})
        runtime['actions']=[{'id':'AC0001','from_capture':'SC0001','to_capture':'SC0002','status':'executed','kind':'tap','purpose':'Replay'}]
        runtime['reviews']=[{'action_id':'AC0001','from_capture':'SC0001','to_capture':'SC0002',
            'review_mode':'native_signature','observed_note':'Native check only'}]
        write_json(self.root/'analysis/runtime.json',runtime)
        with self.report_writer(result) as writer:compose(self.root,self.config)
        self.assertNotIn('AC0001',writer.call_args.args[3]['records'])
        coverage=load(self.root/'analysis/fresh-analysis.json')['coverage']
        self.assertEqual(coverage['reviewed_transitions'],[])
        self.assertEqual(coverage['native_signature_reviews'],['AC0001'])

    def test_paths_include_short_prefixes_and_keep_ad_interruptions_separate(self):
        names={str(i):name for i,name in enumerate(['Home','Ad','Health','Detail','Health'],1)}
        captures={cid:{'content_signature':name} for cid,name in names.items()}
        kinds={cid:('advertisement' if cid=='2' else 'screen') for cid in names}
        edges=[{'id':f'AC{i}','from':str(i),'to':str(i+1)} for i in range(1,5)]
        paths=make_observed_paths(edges,captures,names,kinds)
        business=[p['action_ids'] for p in paths.values() if p['kind']=='business']
        interruptions=[p['action_ids'] for p in paths.values() if p['kind']=='interruption']
        self.assertEqual(business,[['AC3'],['AC3','AC4'],['AC4']])
        self.assertEqual(interruptions,[['AC1'],['AC1','AC2'],['AC2']])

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
        flow.update(observed_path='P0002', status='observed', steps=['Invented', 'Other'])
        partial = dict(flow,status='partial',observed_path='P0001',steps=['Home','Catalog','Unseen checkout'],unknowns=['Checkout not reached'])
        result['analysis']['flows'].append(partial)
        with self.report_writer(result): compose(self.root, self.config)
        flows = load(self.root/'analysis/fresh-analysis.json')['analysis']['flows']
        output = flows[0]
        self.assertEqual(output['steps'], ['Home','Catalog','Detail'])
        self.assertTrue({'AC0001','AC0002','SC0001','SC0003'} <= set(output['evidence_ids']))
        self.assertEqual(flows[1]['steps'],['Home','Catalog','Unseen checkout'])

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
        with self.report_writer(result) as writer:
            compose(self.root, self.config)
        self.assertEqual(len(load(self.root / "analysis/fresh-bundle.json")["screens"]), 1)
        sent = writer.call_args.args[3]['records']
        self.assertEqual(sent['SC0001']['same_ui_state_captures'], ['SC0002'])
        self.assertNotIn('SC0002',sent)
        self.assertIn('SC0002',load(self.root/'analysis/fresh-bundle.json')['records'])
        coverage = load(self.root / "analysis/fresh-analysis.json")["coverage"]
        self.assertEqual(coverage["private_captures"], [])
        self.assertEqual(coverage["unreviewed_captures"], ["SC0003"])

    def test_private_observation_is_not_sent_to_report_writer_or_embedded(self):
        runtime, result = self.report_fixture()
        runtime["captures"] = [{"id": "SC0001", "private": True}]
        runtime["history"] = [{"capture_id": "SC0001", "observation": {"private": True, "name": "PRIVATE_SENTINEL", "components": "PRIVATE_SENTINEL"}}]
        write_json(self.root / "analysis/runtime.json", runtime)
        with self.report_writer(result) as writer:
            compose(self.root, self.config)
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps(writer.call_args.args[3]))
        export(self.root, self.config)
        self.assertNotIn("PRIVATE_SENTINEL", (self.root / "reports/analysis.html").read_text(encoding="utf-8"))
        self.assertEqual(load(self.root / "reports/coverage.json")["private_captures"], ["SC0001"])

    def test_loading_screenshot_does_not_hide_the_loaded_screen_with_the_same_ui_signature(self):
        runtime,result=self.report_fixture()
        jpeg=b'\xff\xd8\xff\xc0\x00\x08\x08\x00\x01\x00\x01\x01\xff\xd9'
        (self.root/'logs/screen.jpg').write_bytes(jpeg)
        for index,kind in enumerate(['loading','screen'],1):
            cid=f'SC{index:04}'
            runtime['captures'].append({'id':cid,'private':False,'png':'screen.png','jpeg':'screen.jpg',
                'captured_at':'now','png_sha256':'0'*64,'content_signature':'same-native-tree'})
            runtime['history'].append({'capture_id':cid,'observation':{'private':False,'name':'Plan','screen_id':'plan',
                'state_kind':kind,'components':'Plan details','observation':kind,'controls':[]}})
        write_json(self.root/'analysis/runtime.json',runtime)
        with self.report_writer(result):compose(self.root,self.config)
        self.assertEqual([s['id'] for s in load(self.root/'analysis/fresh-bundle.json')['screens']],['SC0001','SC0002'])

    def test_large_survey_keeps_full_evidence_but_sends_a_bounded_document_projection(self):
        runtime,result=self.report_fixture()
        report_path=self.root/'analysis/rea-report.json'
        report=load(report_path)
        report['evidence']['normalized_result']['components']={'items':[
            {'name':'app.Launch','actions':['android.intent.action.MAIN']},
            *[{'name':'sdk.Component'+str(i),'actions':[],'categories':['X'*500]} for i in range(500)]]}
        write_json(report_path,report)
        report_hash=digest(report_path)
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
        with self.report_writer(result) as writer:
            compose(self.root,self.config)
        self.assertLess(len(json.dumps(writer.call_args.args[3]).encode()),250_000)
        self.assertGreater((self.root/'analysis/fresh-bundle.json').stat().st_size,250_000)
        self.assertIn('RAW_METADATA',load(self.root/'analysis/fresh-bundle.json')['records']['AC0002']['text'])
        package=writer.call_args.args[3]['package']
        self.assertEqual(package['components'],[{'name':'app.Launch','actions':['android.intent.action.MAIN']}])
        self.assertEqual(package['omitted_components'],500)
        self.assertEqual(digest(report_path),report_hash)

    def test_compose_self_repairs_invalid_status_once_and_rejects_second_failure(self):
        runtime, bad = self.report_fixture()
        bad['core_functions'][0]['status'] = 'observed'
        fixed = deepcopy(bad)
        fixed['core_functions'][0]['status'] = 'code_only'
        with patch('ach.fresh.ask', side_effect=[deepcopy(bad), deepcopy(fixed)]) as ask:
            compose(self.root, self.config)
        self.assertEqual(ask.call_count, 2)
        repair_payload = ask.call_args_list[1].args[3]
        self.assertIn('validation_errors', repair_payload)
        self.assertIn('Observed core lacks reviewed action', repair_payload['validation_errors'])
        self.assertEqual(repair_payload['previous_invalid_draft'], bad)
        self.assertTrue((self.root / 'analysis/fresh-bundle.json').is_file())
        (self.root / 'analysis/fresh-bundle.json').unlink()
        (self.root / 'analysis/fresh-analysis.json').unlink()
        with patch('ach.fresh.ask', side_effect=[deepcopy(bad), deepcopy(bad)]) as ask, self.assertRaisesRegex(HarnessError, 'Observed core lacks'):
            compose(self.root, self.config)
        self.assertEqual(ask.call_count, 2)
        self.assertFalse((self.root / 'analysis/fresh-bundle.json').exists())

    def test_known_ad_sdk_activity_uses_static_classification_then_falls_back_to_vision_if_stuck(self):
        from ach.fresh import navigation_candidates, static_ad_observation
        home = {
            "id": "SC0001", "activity": "com.example.app.MainActivity", "ui_dump_status": "ok",
            "content_signature": "home", "controls": [],
        }
        ad_capture = {
            "id": "SC0002", "activity": "com.google.android.gms.ads.AdActivity", "ui_dump_status": "ok",
            "content_signature": "ad1", "screen_size": [1080, 2400],
            "controls": [
                {"id": "C0001", "class": "android.widget.ImageButton", "resource_id": "com.example:id/button_1",
                 "text": "X", "description": "", "bounds": [960, 80, 1040, 160],
                 "enabled": True, "clickable": True, "long_clickable": False, "scrollable": False, "labels": ["Close"]},
                {"id": "C0002", "class": "android.widget.Button", "resource_id": "com.example:id/cta",
                 "text": "Install Now", "description": "", "bounds": [100, 1800, 980, 2000],
                 "enabled": True, "clickable": True, "long_clickable": False, "scrollable": False, "labels": ["Install Now"]},
            ],
        }
        action = {"id": "AC0001", "from_capture": "SC0001", "to_capture": "SC0002"}
        history = [{"capture_id": "SC0001", "observation": {"name": "Home"}}]
        obs = static_ad_observation(ad_capture, "com.example.app", home, action, history)
        self.assertIsNotNone(obs)
        self.assertEqual(obs["state_kind"], "advertisement")
        self.assertFalse(obs["observed_transition"])
        self.assertIsNone(obs["private"])
        self.assertEqual(obs["controls"][0]["effect"], "navigation")
        self.assertEqual(obs["controls"][1]["effect"], "external_send")
        branches = navigation_candidates(obs, ad_capture, [], [])
        self.assertEqual(next(b for b in branches if b.get("control_id") == "C0001")["status"], "pending")
        self.assertEqual(next(b for b in branches if b.get("control_id") == "C0002")["status"], "blocked")
        # If previous capture was already an Ad SDK activity, fall back to visual inspection.
        self.assertIsNone(static_ad_observation(ad_capture, "com.example.app", ad_capture, action, history))
        # App-owned activities are never misclassified as third-party Ad SDKs.
        app_own = dict(ad_capture, activity="com.example.app.AdPromoActivity")
        self.assertIsNone(static_ad_observation(app_own, "com.example.app", home, action, history))
        ad_capture["controls"][0]["description"] = "Install now"
        self.assertEqual(static_ad_observation(ad_capture, "com.example.app")["controls"][0]["effect"], "external_send")

    def test_static_ad_history_does_not_publish_screenshot_or_observed_edge(self):
        runtime, result = self.report_fixture()
        capture = {"id":"SC0001", "private":False, "png":"ad.png", "jpeg":"ad.jpg", "captured_at":"now",
                   "png_sha256":"0"*64, "content_signature":"ad", "controls":[]}
        (self.root/"logs/ad.jpg").write_bytes(b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x01\x00\x01\x01\xff\xd9")
        observation = {"private":False, "state_kind":"advertisement", "name":"Ad", "screen_id":"ad",
                       "components":"FIXTURE_ONLY", "observation":"SDK", "controls":[]}
        runtime["captures"] = [capture]
        runtime["history"] = [{"capture_id":"SC0001", "review_mode":"codex_visual", "observation":observation}]
        write_json(self.root/"analysis/runtime.json",runtime)
        with self.report_writer(result):
            compose(self.root,self.config)
        self.assertEqual(len(load(self.root/"analysis/fresh-bundle.json")["screens"]),1)
        runtime["history"][0]["review_mode"] = "static_ad_activity"
        write_json(self.root/"analysis/runtime.json",runtime)
        with self.assertRaisesRegex(HarnessError,"privacy review"):
            export(self.root,self.config)
        runtime["reviews"] = [{"action_id":"AC0001","review_mode":"static_ad_activity"}]
        runtime["actions"] = [{"id":"AC0001","from_capture":"SC0001","to_capture":"SC0001","status":"executed"}]
        write_json(self.root/"analysis/runtime.json",runtime)
        with self.report_writer(result) as writer:
            compose(self.root,self.config)
        export(self.root,self.config)
        self.assertNotIn("FIXTURE_ONLY",json.dumps(writer.call_args.args[3]))
        self.assertFalse(load(self.root/"analysis/fresh-bundle.json")["screens"])
        coverage = load(self.root/"reports/coverage.json")
        self.assertEqual(coverage["unreviewed_captures"], ["SC0001"])
        self.assertFalse(coverage["reviewed_transitions"])

    def test_compose_repairs_schema_errors_but_not_provider_errors(self):
        _, result = self.report_fixture()
        bad = deepcopy(result)
        bad["analysis"]["flows"][0]["steps"] = ["One"]
        config = dict(self.config,codex="mock")
        with patch("ach.fresh.run_codex",side_effect=[bad,result]) as provider:
            compose(self.root,config)
        self.assertEqual(provider.call_count,2)
        self.assertIn("too few items",provider.call_args.args[2])
        with patch("ach.fresh.run_codex",side_effect=HarnessError("capacity")) as provider, self.assertRaisesRegex(HarnessError,"capacity"):
            compose(self.root,config)
        self.assertEqual(provider.call_count,1)
        def change_source(*args, **kwargs):
            path = self.root / "analysis/deep.json"
            path.write_text(path.read_text(encoding="utf-8")+" ",encoding="utf-8")
            return bad
        with patch("ach.fresh.run_codex",side_effect=change_source) as provider, self.assertRaisesRegex(HarnessError,"Evidence file changed"):
            compose(self.root,config)
        self.assertEqual(provider.call_count,1)


if __name__ == "__main__":
    unittest.main()
