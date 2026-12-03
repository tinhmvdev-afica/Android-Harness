from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from ach.engine import HarnessError, digest
from ach.specialists import OUTPUT, ROLES, prepare, projection, read_results, review, run_specialists, validate


class SpecialistTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        (self.root/'reference').mkdir()
        (self.root/'reference/original.apk').write_bytes(b'APK')
        (self.root/'analysis').mkdir()
        self.source=self.root/'analysis/source.json'
        self.source.write_text('{}')
        self.bindings=[{'path':'analysis/source.json','sha256':digest(self.source)}]
        self.ids={'code':'E0001','ui':'SC0001','assets':'R0001'}
        self.payloads={role:{'role':role,'apk_sha256':digest(self.root/'reference/original.apk'),
            'records':{self.ids[role]:{'text':role.upper()+'_ONLY'}}} for role in ROLES}
        self.config={'codex':'codex'}

    def prepared(self):
        return patch('ach.specialists.prepare',return_value=(self.payloads,self.bindings,{'summary':{},'candidate_layouts':[]}))

    def answer(self,role):
        return {'role':role,'findings':[{'statement':'Evidence-based finding','evidence_ids':[self.ids[role]]}],'gaps':['Not fully verified']}

    def test_three_workers_overlap_with_distinct_context_and_cached_outputs(self):
        barrier=Barrier(3,timeout=5)
        folders=[]
        def prepared_review(root,*args):
            self.assertTrue((root/'logs').is_dir())
            self.assertTrue((root/'analysis/agent-cache').is_dir())
            return review(root,*args)
        def model(folder,codex,prompt,schema,**options):
            payload=json.loads(prompt.split('\nEVIDENCE:\n',1)[1])
            role=payload['role']
            self.assertTrue(options['isolated_context'])
            self.assertIn(role.upper()+'_ONLY',prompt)
            for other in set(ROLES)-{role}:
                self.assertNotIn(other.upper()+'_ONLY',prompt)
            folders.append(folder)
            barrier.wait()
            return self.answer(role)
        with self.prepared(),patch('ach.specialists.validate_catalog'),patch('ach.specialists.render_selection',return_value='Guide'),patch('ach.specialists.run_codex',side_effect=model),patch('ach.specialists.review',side_effect=prepared_review):
            report=run_specialists(self.root,self.config)
        self.assertEqual(len(set(folders)),3)
        self.assertEqual(set(report['roles']),set(ROLES))
        self.assertEqual(read_results(self.root,self.config),report)
        before=(self.root/OUTPUT).read_bytes()
        with patch('ach.specialists.run_codex') as model:
            self.assertEqual(run_specialists(self.root,self.config),report)
        model.assert_not_called()
        self.assertEqual((self.root/OUTPUT).read_bytes(),before)

    def test_failed_role_keeps_successful_roles_for_retry_without_partial_aggregate(self):
        def model(folder,codex,prompt,schema,**options):
            role=json.loads(prompt.split('\nEVIDENCE:\n',1)[1])['role']
            if role=='ui': raise HarnessError('capacity')
            return self.answer(role)
        with self.prepared(),patch('ach.specialists.validate_catalog'),patch('ach.specialists.render_selection',return_value='Guide'):
            with patch('ach.specialists.run_codex',side_effect=model),self.assertRaisesRegex(HarnessError,'ui: capacity'):
                run_specialists(self.root,self.config)
            self.assertFalse((self.root/OUTPUT).exists())
            with patch('ach.specialists.run_codex',return_value=self.answer('ui')) as retry:
                result=run_specialists(self.root,self.config)
            self.assertEqual(retry.call_count,1)
            self.assertTrue(result['roles']['code']['cached'])
            self.assertTrue(result['roles']['assets']['cached'])

    def test_foreign_citation_and_changed_artifacts_are_rejected(self):
        with self.assertRaisesRegex(HarnessError,'outside its context'):
            validate(self.answer('code'),'code',{'SC0001':{}})
        def model(folder,codex,prompt,schema,**options):
            return self.answer(json.loads(prompt.split('\nEVIDENCE:\n',1)[1])['role'])
        with self.prepared(),patch('ach.specialists.validate_catalog'),patch('ach.specialists.render_selection',return_value='Guide'),patch('ach.specialists.run_codex',side_effect=model):
            report=run_specialists(self.root,self.config)
        (self.root/report['roles']['ui']['output']).write_text('{}')
        with self.assertRaisesRegex(HarnessError,'evidence changed'):
            read_results(self.root,self.config)

    def test_config_model_change_rebuilds_aggregate_and_all_role_caches(self):
        def answer(folder,codex,prompt,schema,**options):
            role = json.loads(prompt.split('\nEVIDENCE:\n',1)[1])['role']
            return self.answer(role)
        with patch.dict(os.environ,{'CODEX_HOME':str(self.root),'ACH_CODEX_MODEL':'','ACH_DESKTOP_BRIDGE':'0'}), self.prepared(), patch('ach.specialists.validate_catalog'), patch('ach.specialists.render_selection',return_value='Guide'), patch('ach.specialists.run_codex',side_effect=answer) as provider:
            cfg = self.root/'config.toml'
            cfg.write_text('model="gpt-6.1-sol"')
            first = run_specialists(self.root,self.config)
            cfg.write_text('model="gpt-6.2-sol"')
            self.assertEqual(read_results(self.root,self.config),first)
            refreshed = run_specialists(self.root,self.config,refresh=True)
            self.assertEqual(refreshed['model'],'gpt-6.2-sol')
            self.assertEqual(run_specialists(self.root,self.config),refreshed)
            self.assertEqual([call.kwargs['model'] for call in provider.call_args_list],['gpt-6.1-sol']*3+['gpt-6.2-sol']*3)

    def test_compose_receives_every_specialist_finding_and_gap(self):
        roles={role:{'output':role+'.json','result':{'findings':[{'statement':'x'*600,'evidence_ids':[self.ids[role]]} for _ in range(10)],
            'gaps':['y'*600 for _ in range(8)]}} for role in ROLES}
        data=projection({'roles':roles})
        for role,record in roles.items():
            self.assertEqual(data['roles'][role]['findings'],record['result']['findings'])
            self.assertEqual(data['roles'][role]['gaps'],record['result']['gaps'])

    def test_new_data_model_invalidates_existing_agent_context(self):
        from ach.specialists import inputs_changed
        report={'inputs':self.bindings}
        self.assertFalse(inputs_changed(self.root,report))
        (self.root/'analysis/data-model.json').write_text('{}')
        self.assertTrue(inputs_changed(self.root,report))
        report['inputs']=self.bindings+[{'path':'analysis/data-model.json','sha256':digest(self.root/'analysis/data-model.json')}]
        self.assertFalse(inputs_changed(self.root,report))

    def test_prepare_excludes_private_ui_and_separates_domain_evidence(self):
        apk=digest(self.root/'reference/original.apk')
        def save(relative,value):
            path=self.root/relative
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(json.dumps(value))
        save('analysis/rea-report.json',{'scope':'static-package-only','apk_sha256':apk,'limitations':[],
            'evidence':{'operation':'inspect_android_package','evidence_id':'ev','subject':{'digest':{'sha256':apk}},'normalized_result':{'package_name':'example'}}})
        save('analysis/deep.json',{'apk_sha256':apk,'records':[{'id':'E0001','status':'ok','request':{'operation':'method'},'evidence':{'normalized_result':{'source':'CODE_ONLY'}}}],'limits':[]})
        save('analysis/assets.json',{})
        save('analysis/runtime.json',{'apk_sha256':apk,'artifacts':[],'run':'logs','stop_reason':'bounded',
            'captures':[{'id':'SC0001','private':False},{'id':'SC0002','private':True},{'id':'SC0003','private':False}],
            'history':[{'capture_id':'SC0001','observation':{'private':False,'name':'Public','components':'UI_ONLY'}},
                       {'capture_id':'SC0002','observation':{'private':True,'name':'SECRET_PRIVATE'}},
                       {'capture_id':'SC0003','review_mode':'static_ad_activity','observation':{'private':False,'name':'UNCHECKED_AD'}}],
            'actions':[],'reviews':[]})
        selection={'candidate_layouts':[{'id':'R0001','member':'res/layout/activity_main.xml','dependencies':[]}],'summary':{},'limits':[]}
        save('runtime/code-plan.json',{'version':1,'apk_sha256':apk,'static_sha256':digest(self.root/'analysis/deep.json'),'artifacts':[],
            'records':[{'id':'N0001','status':'ok','request':{'operation':'method'},'evidence':{'subject':{'digest':{'sha256':apk}},'normalized_result':{'source':'NAVIGATION_CODE'}}}]})
        with patch('ach.specialists.validate_catalog',return_value={'entries':[]}),patch('ach.specialists.build_selection',return_value=selection):
            payloads,bindings,_=prepare(self.root,{})
        self.assertNotIn('SECRET_PRIVATE',json.dumps(payloads))
        self.assertNotIn('UNCHECKED_AD',json.dumps(payloads))
        self.assertNotIn('CODE_ONLY',json.dumps(payloads['ui']))
        self.assertNotIn('UI_ONLY',json.dumps(payloads['code']))
        self.assertEqual(set(payloads['assets']['records']),{'R0001'})
        self.assertNotIn('N0001',payloads['code']['records'])
        runtime=json.loads((self.root/'analysis/runtime.json').read_text())
        runtime['artifacts'].append({'path':'runtime/code-plan.json','sha256':digest(self.root/'runtime/code-plan.json')})
        save('analysis/runtime.json',runtime)
        with patch('ach.specialists.validate_catalog',return_value={'entries':[]}),patch('ach.specialists.build_selection',return_value=selection):
            payloads,bindings,_=prepare(self.root,{})
        self.assertIn('NAVIGATION_CODE',payloads['code']['records']['N0001']['result'])
        self.assertNotIn('NAVIGATION_CODE',json.dumps(payloads['ui']))
        self.assertIn('runtime/code-plan.json',[i['path'] for i in bindings])
        static=json.loads((self.root/'analysis/deep.json').read_text())
        static['records']=[dict(static['records'][0],id=f'E{i:04d}',evidence={'normalized_result':{'source':'x'*4000}}) for i in range(30)]
        save('analysis/deep.json',static)
        runtime['artifacts']=[]
        save('analysis/runtime.json',runtime)
        save('analysis/data-model.json',{})
        model={'entities':[],'local_storage':[],'remote_endpoints':[],'limits':[],'artifacts':[]}
        with patch('ach.specialists.validate_catalog',return_value={'entries':[]}),patch('ach.specialists.build_selection',return_value=selection),patch('ach.data_model.read',return_value=model):
            payloads,bindings,_=prepare(self.root,{})
        self.assertGreater(payloads['code']['omitted_records'],0)
        self.assertIn('DATA_MODEL',payloads['code']['records'])
        self.assertNotIn('DATA_MODEL',payloads['ui']['records'])
        self.assertIn('analysis/data-model.json',[i['path'] for i in bindings])

    def test_changed_inputs_require_explicit_refresh_and_old_outputs_are_preserved(self):
        def model(folder,codex,prompt,schema,**options):
            return self.answer(json.loads(prompt.split('\nEVIDENCE:\n',1)[1])['role'])
        with self.prepared(),patch('ach.specialists.validate_catalog'),patch('ach.specialists.render_selection',return_value='Guide'),patch('ach.specialists.run_codex',side_effect=model):
            run_specialists(self.root,self.config)
        old=(self.root/OUTPUT).read_bytes()
        self.source.write_text('{"new":true}')
        with self.assertRaisesRegex(HarnessError,'inputs changed'):
            run_specialists(self.root,self.config)
        self.bindings[0]['sha256']=digest(self.source)
        self.payloads['ui']['records']['SC0001']['text']='NEW_UI_ONLY'
        with self.prepared(),patch('ach.specialists.validate_catalog'),patch('ach.specialists.render_selection',return_value='Guide'),patch('ach.specialists.run_codex',side_effect=model) as rerun:
            report=run_specialists(self.root,self.config,refresh=True)
        self.assertEqual(rerun.call_count,1)
        archived=list((self.root/'logs').glob('agents-before-refresh-*/agents.json'))
        self.assertEqual(len(archived),1)
        self.assertEqual(archived[0].read_bytes(),old)
        self.assertEqual(report['inputs'],self.bindings)


if __name__=='__main__':unittest.main()
