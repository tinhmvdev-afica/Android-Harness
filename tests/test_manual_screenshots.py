from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

from ach.cli import main, parser
from ach.engine import HarnessError, Project, digest, initialize, load_workflow
from ach.fresh import check, compose, export, fresh_project
from ach.integrations import InvalidDraft, write_json
from ach.manual_screenshots import (OUTPUTS, approved, collect, inputs, propose,
                                    screen_projection, validate_proposal)
from ach.synova import validate_response


def png(path, color=0, width=2, height=3):
    def chunk(kind, payload):
        return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))
    rows = (b'\x00' + bytes([color, 100, 200, 255]) * width) * height
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
                     + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


class ManualScreenshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.incoming = self.parent / 'images'
        self.incoming.mkdir()
        png(self.incoming / '01.png')
        png(self.incoming / '02.png', 150)
        self.apk = self.parent / 'base.apk'
        with zipfile.ZipFile(self.apk, 'w') as archive:
            archive.writestr('AndroidManifest.xml', 'test')
        self.root = self.parent / 'project'
        workflow = self.parent / 'workflow.toml'
        workflow.write_text('[[stages]]\nid="flow-proposal"\ncommand=["unused"]\noutputs=' + json.dumps(list(OUTPUTS))
                            + '\ncheckpoint=true\n[[stages]]\nid="report"\ncommand=["unused"]\noutputs=["reports/analysis.html"]\n')
        initialize(self.root, workflow, self.apk)
        (self.root / 'reference/tools').mkdir()
        self.helper = self.root / 'reference/tools/compress_shot.ps1'
        self.helper.write_text('fixture compressor')
        (self.root / 'reference/tools/SKILL.md').write_text('Use supplied evidence; never invent execution.')
        (self.root / 'reference/tools/analysis-template.html').write_bytes((Path(__file__).parent / 'fixtures/synova-template.html').read_bytes())
        (self.root / 'reference/screenshots').mkdir()
        incoming = inputs(self.incoming)
        for item in incoming:
            (self.root / item['path']).write_bytes(item['source'].read_bytes())
        self.config = {'codex': 'unused', 'screenshots': [{k:v for k,v in x.items() if k != 'source'} for x in incoming],
                       'resources': {'compress_shot.ps1': digest(self.helper)}}
        apk_hash = digest(self.root / 'reference/original.apk')
        write_json(self.root / 'analysis/rea-report.json', {'scope': 'static-package-only', 'apk_sha256': apk_hash, 'limitations': ['Fixture static scope'],
            'evidence': {'evidence_id': 'ev_package', 'operation': 'inspect_android_package',
                         'normalized_result': {'package_name': 'test.example'}, 'subject': {'digest': {'sha256': apk_hash}}}})
        write_json(self.root / 'analysis/deep.json', {'apk_sha256': apk_hash, 'records': [], 'method_evidence_ids': [], 'limits': ['Static contract unknown']})
        self.jpeg = b'\xff\xd8\xff\xc0\x00\x08\x08\x00\x01\x00\x01\x01\xff\xd9'
        self.proposal = {'flows': [{'id': 'F001', 'from': 'SC0001', 'to': 'SC0002', 'action': 'Bấm tìm kiếm',
                                  'confidence': 'medium', 'reason': 'Có biểu tượng tìm kiếm và ảnh đích có trường nhập.',
                                  'unknowns': ['Chưa thử thao tác.']}], 'gaps': ['Chưa biết Back và kết quả tìm kiếm.']}

    def normalize(self, argv, **kwargs):
        self.assertNotIn('adb', argv)
        self.assertIn('APK_ANALYSIS_COMPRESS_HELPER', kwargs['env'])
        Path(kwargs['env']['APK_ANALYSIS_SHOT_OUTPUT']).write_bytes(self.jpeg)
        return subprocess.CompletedProcess(argv, 0, b'', b'')

    def observation(self, root, config, instruction, data, schema, images, **kwargs):
        self.assertEqual(len(images), 1)
        return check({'name': 'Home' if data['capture_id'] == 'SC0001' else 'Search', 'components': 'Nút và vùng nội dung.',
            'private': False, 'state_kind': 'screen', 'observation': 'Chỉ thấy giao diện, chưa thao tác.',
            'visual_controls': [{'name': 'Tìm kiếm', 'purpose': 'Mở tìm kiếm theo suy đoán.', 'effect': 'navigation'}]}, schema)

    def collect(self):
        with patch('ach.manual_screenshots.capture_tree', side_effect=self.normalize), patch('ach.manual_screenshots.ask', side_effect=self.observation):
            collect(self.root, self.config)

    def waiting_proposal(self):
        self.collect()
        with patch('ach.manual_screenshots.ask', return_value=deepcopy(self.proposal)):
            propose(self.root, self.config)
        with closing(Project(self.root)) as project, project.db:
            project.state('flow-proposal', 'WAITING_APPROVAL', artifacts={p: digest(self.root / p) for p in OUTPUTS})

    def result(self):
        return {'name': 'Fixture', 'monetization': 'Chưa biết', 'core_functions': [
            {'id': 'CF01', 'name': 'Tìm kiếm', 'priority': 'Bắt buộc', 'criteria': 'Nhập từ khóa trả kết quả.',
             'data_source': 'Chưa xác minh', 'implementation': 'Đề xuất bộ tìm local sau khi chốt data.',
             'evidence': 'Chỉ thấy trường nhập.', 'evidence_ids': ['SC0002'], 'status': 'partial'}],
            'analysis': {'summary': 'Tìm nội dung.', 'flows': [], 'risks': ['Ảnh không chứng minh nguồn dữ liệu.'],
                         'questions': ['Nguồn local hay remote? Khuyến nghị xác minh trước.']}, 'unexplored': ['Kết quả tìm kiếm.']}

    def test_snapshot_collect_and_cache_do_not_attest_or_execute_device_actions(self):
        self.collect()
        runtime = json.loads((self.root / 'analysis/runtime.json').read_text(encoding='utf-8'))
        self.assertEqual(runtime['scope'], 'manual-screenshots')
        self.assertNotIn('installed_attestation', runtime['session'])
        self.assertEqual(runtime['actions'], [])
        self.assertEqual(runtime['reviews'], [])
        self.assertEqual(len(runtime['history']), 2)
        with patch('ach.manual_screenshots.ask') as ask, patch('ach.manual_screenshots.capture_tree') as normalizer:
            collect(self.root, self.config)
        ask.assert_not_called()
        normalizer.assert_not_called()
        (self.root / self.config['screenshots'][0]['path']).write_bytes(b'changed')
        with patch('ach.manual_screenshots.ask') as ask, self.assertRaises(HarnessError):
            collect(self.root, self.config)
        ask.assert_not_called()

    def test_private_images_are_not_normalized_sent_or_embedded(self):
        for item in self.config['screenshots']: item['private'] = True
        with patch('ach.manual_screenshots.ask') as ask, patch('ach.manual_screenshots.capture_tree') as normalizer:
            collect(self.root, self.config)
            propose(self.root, self.config)
        ask.assert_not_called()
        normalizer.assert_not_called()
        self.assertNotIn('data:image/jpeg', (self.root / OUTPUTS[2]).read_text(encoding='utf-8'))
        self.assertIn('Chưa đủ bằng chứng nối luồng', (self.root / OUTPUTS[2]).read_text(encoding='utf-8'))

    def test_normalizer_failure_is_logged_before_any_model_call(self):
        with patch('ach.manual_screenshots.capture_tree',return_value=subprocess.CompletedProcess([],1,b'',b'bad image')),patch('ach.manual_screenshots.ask') as ask,self.assertRaises(HarnessError):
            collect(self.root,self.config)
        ask.assert_not_called()
        log=next((self.root/'logs').glob('*.normalize.json'))
        self.assertEqual(json.loads(log.read_text(encoding='utf-8'))['stderr'],'bad image')

    def test_approval_is_required_then_only_approved_flows_reach_report(self):
        self.waiting_proposal()
        with closing(Project(self.root)) as project:
            self.assertEqual(project.run(), 'WAITING_APPROVAL')
        with patch('ach.fresh.ask') as ask, self.assertRaises(HarnessError):
            compose(self.root, {})
        ask.assert_not_called()
        edited = json.loads((self.root/OUTPUTS[0]).read_text(encoding='utf-8'))
        edited['flows'][0].update(action='Quay lại Home', **{'from': 'SC0002', 'to': 'SC0001'})
        replacement = self.root / 'reviews/edited.json'
        write_json(replacement, edited)
        self.assertEqual(main(['revise-flows', str(self.root), '--file', str(replacement), '--note', 'Sửa chiều mũi tên']), 0)
        with self.assertRaises(HarnessError): approved(self.root)
        self.assertEqual(main(['approve', str(self.root), 'flow-proposal', '--note', 'Đã đối chiếu ảnh và duyệt suy đoán']), 0)
        with patch('ach.fresh.ask', side_effect=lambda r,c,i,d,s: check(self.result(), s)):
            compose(self.root, {})
        export(self.root, {})
        result = json.loads((self.root / 'analysis/fresh-analysis.json').read_text(encoding='utf-8'))
        flow = result['analysis']['flows'][0]
        self.assertEqual(flow['status'], 'user_approved')
        self.assertIn('Quay lại Home', flow['name'])
        self.assertEqual(result['coverage']['reviewed_transitions'], [])
        index = json.loads((self.root / 'reports/evidence-index.json').read_text(encoding='utf-8'))
        self.assertIsNone(index['installed_attestation'])
        text = (self.root / 'docs/screen-flows.md').read_text(encoding='utf-8')
        self.assertIn('Luồng suy đoán đã được người dùng duyệt', text)
        self.assertIn('chưa chạy thử', text)
        invalid = deepcopy(result['analysis'])
        invalid['flows'][0]['status'] = 'observed'
        with self.assertRaises(HarnessError):
            validate_response(invalid, json.loads((self.root / 'analysis/fresh-bundle.json').read_text(encoding='utf-8')))
        self.assertTrue(list((self.root / 'logs').glob('flow-revision-*')))
        self.assertEqual(main(['revise-flows', str(self.root), '--file', str(replacement), '--note', 'Không được sửa bản đã duyệt']), 1)

    def test_tamper_after_approval_blocks_composition_before_model(self):
        self.waiting_proposal()
        self.assertEqual(main(['approve', str(self.root), 'flow-proposal', '--note', 'Duyệt']), 0)
        (self.root / OUTPUTS[0]).write_text('{}')
        with patch('ach.fresh.ask') as ask, self.assertRaises(HarnessError): compose(self.root, {})
        ask.assert_not_called()

    def test_reject_retry_feedback_and_removing_all_inferred_edges(self):
        self.waiting_proposal()
        self.assertEqual(main(['reject',str(self.root),'flow-proposal','--note','Sai chiều mũi tên']),0)
        self.assertEqual(main(['retry',str(self.root),'flow-proposal','--note','Bỏ các cạnh chưa có căn cứ']),0)
        with patch('ach.manual_screenshots.ask',return_value={'flows':[],'gaps':['Chưa đủ ảnh.']}) as ask:
            propose(self.root,self.config)
        self.assertIn('Bỏ các cạnh chưa có căn cứ',ask.call_args.args[3]['review_feedback'])
        self.assertIn('Sai chiều mũi tên',ask.call_args.args[3]['review_feedback'])
        self.assertEqual(ask.call_args.args[3]['previous_proposal']['flows'][0]['id'],'F001')
        self.assertEqual(json.loads((self.root/OUTPUTS[0]).read_text(encoding='utf-8'))['flows'],[])

    def test_model_private_result_is_excluded_from_proposal_and_report_inputs(self):
        def observe(*args,**kwargs):
            value=self.observation(*args,**kwargs)
            if args[3]['capture_id']=='SC0001':value['private']=True
            return value
        with patch('ach.manual_screenshots.capture_tree',side_effect=self.normalize),patch('ach.manual_screenshots.ask',side_effect=observe):
            collect(self.root,self.config)
        runtime=json.loads((self.root/'analysis/runtime.json').read_text(encoding='utf-8'))
        self.assertEqual([h['capture_id'] for h in runtime['history']],['SC0002'])
        self.assertTrue(runtime['captures'][0]['private'])
        with patch('ach.manual_screenshots.ask',return_value={'flows':[],'gaps':['Chỉ có một ảnh công khai.']}) as ask:
            propose(self.root,self.config)
        self.assertEqual(set(ask.call_args.args[3]['screens']),{'SC0002'})

    def test_report_model_cannot_insert_unapproved_flows_or_observed_status(self):
        self.waiting_proposal()
        main(['approve', str(self.root), 'flow-proposal', '--note', 'Duyệt'])
        for change in ('flows', 'status'):
            value = self.result()
            if change == 'flows': value['analysis']['flows'] = [{}]
            else: value['core_functions'][0]['status'] = 'observed'
            with patch('ach.fresh.ask', side_effect=lambda r,c,i,d,s: check(value,s)), self.assertRaises(HarnessError): compose(self.root,{})

    def test_revision_rejects_foreign_image_set_and_does_not_overwrite_proposal(self):
        self.waiting_proposal()
        before={p:digest(self.root/p) for p in OUTPUTS}
        wrong=json.loads((self.root/OUTPUTS[0]).read_text(encoding='utf-8'))
        wrong['source_sha256']='0'*64
        source=self.root/'reviews/wrong-images.json';write_json(source,wrong)
        self.assertEqual(main(['revise-flows',str(self.root),'--file',str(source),'--note','Wrong source']),1)
        self.assertEqual(before,{p:digest(self.root/p) for p in OUTPUTS})
        with patch('ach.manual_screenshots.ask') as ask,self.assertRaises(HarnessError):propose(self.root,self.config)
        ask.assert_not_called()

    def test_bad_proposal_private_or_unknown_target_and_duplicate_id_rejected(self):
        self.collect()
        runtime = json.loads((self.root / 'analysis/runtime.json').read_text(encoding='utf-8'))
        for field, value in [('to', 'SC9999'), ('to', []), ('confidence', []), ('id', 'A-->B')]:
            bad = deepcopy(self.proposal);bad['flows'][0][field] = value
            with self.assertRaises(HarnessError): validate_proposal(bad,runtime)
        bad = deepcopy(self.proposal);bad['flows'].append(deepcopy(bad['flows'][0]))
        with self.assertRaises(HarnessError):validate_proposal(bad,runtime)
        runtime['history'][1]['observation']['private'] = True
        with self.assertRaises(HarnessError):validate_proposal(self.proposal,runtime)

    def test_manifest_rejects_paths_and_private_flag_types_and_duplicate_names(self):
        for screens in [[{'file':'../01.png'}], [{'file':'01.png','private':'true'}], [{'file':'01.png'},{'file':'01.png'}]]:
            write_json(self.incoming/'screenshots.json', {'screens':screens})
            with self.assertRaises(HarnessError):inputs(self.incoming)

    def test_screen_projection_keeps_all_ids_with_explicit_omissions(self):
        obs = {'name':'Màn hình'*30,'components':'Nội dung'*2000,'observation':'Chưa rõ'*1000,
               'visual_controls':[{'name':'Nút'*100,'purpose':'Mở màn'*500,'effect':'navigation'} for _ in range(100)]}
        source = {f'SC{i:04d}':deepcopy(obs) for i in range(200)}
        projection = screen_projection(source)
        self.assertEqual(set(projection),set(source))
        self.assertLess(len(json.dumps(projection,ensure_ascii=False).encode()),170_000)
        self.assertTrue(all(x['omitted_controls'] for x in projection.values()))

    def test_manual_init_needs_no_adb_capture_script_and_has_flow_checkpoint(self):
        kit = self.parent/'kit';skill=self.parent/'skill'
        (skill/'scripts').mkdir(parents=True)
        (skill/'scripts/compress_shot.ps1').write_text('compress')
        template=kit/'skills/app-analysis/templates';template.mkdir(parents=True)
        (template.parent/'SKILL.md').write_text('test')
        (template/'analysis-template.html').write_text('test')
        project=self.parent/'manual-new'
        with patch('ach.fresh.installed_tools',return_value=({'node':'node','entry':'rea','java':'jdk','jadx':'jar'},'codex')),patch('ach.fresh.apktool_settings',return_value={'jar':'jar'}):
            fresh_project(project,self.apk,kit,skill,screenshots=self.incoming,with_speckit=True)
        stages=load_workflow(project/'workflow.toml',project)
        self.assertIn('manual-survey',[x['id'] for x in stages])
        self.assertNotIn('device-survey',[x['id'] for x in stages])
        self.assertTrue(next(x for x in stages if x['id']=='flow-proposal')['checkpoint'])
        self.assertFalse(next(x for x in stages if x['id']=='manual-survey')['checkpoint'])
        self.assertEqual([s['id'] for s in stages[-2:]], ['synova-export', 'speckit-handoff'])
        self.assertEqual(stages[-1]['command'][-1], 'speckit')
        config=json.loads((project/'reference/fresh.json').read_text(encoding='utf-8'))
        self.assertEqual(len(config['screenshots']),2)
        self.assertNotIn('capture_app.py',config['resources'])
        self.assertIsNone(config['aapt2'])
        self.assertTrue((project/config['screenshots'][0]['path']).is_file())
        args=parser().parse_args(['analyze-apk','new','--apk','base.apk','--synova-root','kit','--screenshots','photos'])
        self.assertEqual(args.screenshots,Path('photos'))

    def test_cross_batch_return_is_evidenced_and_still_requires_approval(self):
        for n in range(3, 18):
            png(self.incoming / f'{n:02}.png', n)
        self.config['screenshots'] = []
        for item in inputs(self.incoming):
            (self.root / item['path']).write_bytes(item['source'].read_bytes())
            self.config['screenshots'].append({k: v for k, v in item.items() if k != 'source'})
        self.collect()
        runtime_path = self.root / 'analysis/runtime.json'
        runtime = json.loads(runtime_path.read_text(encoding='utf-8'))
        parent = runtime['history'][0]['observation']
        child = runtime['history'][-1]['observation']
        parent['name'], child['name'] = 'Thư viện', 'Chi tiết Atlas địa lý'
        parent['visual_controls'][0]['name'] = 'Atlas địa lý'
        child['visual_controls'][0]['name'] = 'Quay lại'
        write_json(runtime_path, runtime)
        draft = deepcopy(self.proposal)
        draft['flows'][0].update(to='SC0017', action='Chọn Atlas địa lý')
        responses = [draft, {'flows': [], 'gaps': []}, InvalidDraft('Wrong keys', {}), {'P1': 'Atlas địa lý'}]
        with patch('ach.manual_screenshots.ask', side_effect=responses) as provider:
            propose(self.root, self.config)
        first, second, review, repair = provider.call_args_list
        self.assertNotIn('SC0017', first.args[3]['screens'])
        self.assertIn('SC0017', first.args[3]['destination_vocabulary'])
        self.assertEqual(list(second.args[3]['screens']), ['SC0017'])
        self.assertEqual(set(review.args[3]['views']), {'SC0001', 'SC0017'})
        self.assertEqual(repair.args[3], review.args[3])
        self.assertTrue(all(c.kwargs['effort'] == 'medium' for c in provider.call_args_list))
        new_flow = json.loads((self.root / OUTPUTS[0]).read_text(encoding='utf-8'))['flows'][1]
        self.assertEqual((new_flow['id'], new_flow['from'], new_flow['to'], new_flow['action'], new_flow['confidence']),
                         ('F002', 'SC0017', 'SC0001', 'Quay lại', 'medium'))
        self.assertIn('Atlas địa lý', new_flow['reason'])
        self.assertEqual(runtime['actions'], [])
        with self.assertRaises(HarnessError):
            approved(self.root)

    def test_propose_self_repairs_invalid_flow_once(self):
        self.collect()
        bad = deepcopy(self.proposal)
        bad['flows'][0]['to'] = 'SC0001'
        with patch('ach.manual_screenshots.ask', side_effect=[deepcopy(bad), deepcopy(self.proposal)]) as ask:
            propose(self.root, self.config)
        self.assertEqual(ask.call_count, 2)
        repair_payload = ask.call_args_list[1].args[3]
        self.assertIn('validation_error', repair_payload)
        self.assertEqual(repair_payload['previous_invalid_draft'], bad)
        self.assertEqual(json.loads((self.root / OUTPUTS[0]).read_text(encoding='utf-8'))['flows'][0]['to'], 'SC0002')

    def test_invalid_schema_repaired_once_at_provider_boundary(self):
        self.collect()
        bad = deepcopy(self.proposal)
        bad['flows'][0]['to'] = 'SC9999'
        with patch('ach.fresh.run_codex',side_effect=[bad,self.proposal]) as provider:
            propose(self.root,self.config)
        self.assertEqual(provider.call_count,2)
        self.assertIn('SC9999',provider.call_args.args[2])
        with patch('ach.fresh.run_codex',side_effect=[bad,bad]) as provider, self.assertRaisesRegex(HarnessError,'Invalid agent response choice'):
            propose(self.root,self.config)
        self.assertEqual(provider.call_count,2)

    def test_configured_model_invalidates_cached_images(self):
        with patch.dict(os.environ,{'CODEX_HOME':str(self.parent),'ACH_CODEX_MODEL':'','ACH_DESKTOP_BRIDGE':'0'}):
            path = self.parent/'config.toml'
            path.write_text('model="gpt-6.1-sol"')
            self.collect()
            path.write_text('model="gpt-6.2-sol"')
            with patch('ach.manual_screenshots.capture_tree',side_effect=self.normalize), patch('ach.manual_screenshots.ask',side_effect=self.observation) as model:
                collect(self.root,self.config)
                collect(self.root,self.config)
            self.assertEqual([call.kwargs['model'] for call in model.call_args_list],['gpt-6.2-sol']*2)


if __name__ == '__main__':
    unittest.main()
