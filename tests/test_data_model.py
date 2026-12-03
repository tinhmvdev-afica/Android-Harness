from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ach.data_model import analyze, candidates_for, clean_url, facts, method_priority, packaged_data, prefixes, projection, read, room_delegate, select_classes
from ach.engine import HarnessError, digest
from ach.integrations import write_json


class DataModelTests(unittest.TestCase):
    def test_declarations_do_not_invent_nullability_units_or_persistent_entities(self):
        record={'id':'E10001','status':'ok','phase':'entities','request':{'operation':'class','class_name':'app.TrainModel'},
            'evidence':{'normalized_result':{'fields':[{'name':'duration','reported_type':'int','dex_static_value':'DO_NOT_COPY'}]}}}
        value=facts([record],['app.'])
        field=value['entities'][0]['fields'][0]
        self.assertEqual(field['type'],'int')
        self.assertEqual(field['unit'],'unknown')
        self.assertEqual(field['nullability'],'unknown')
        self.assertEqual(field['evidence_ids'],['E10001'])
        self.assertNotIn('DO_NOT_COPY',json.dumps(value))

    def method(self,source,name='app.Store',phase='local_storage'):
        return {'id':'E10002','status':'ok','phase':phase,'request':{'operation':'method','class_name':name,'method_name':'save','overload_index':0},
            'evidence':{'normalized_result':{'source':{'text':source},'method':{'reported_signature':'save(): void'}}}}

    def test_storage_keys_need_preferences_type_and_never_export_values(self):
        raw='prefs.putString("weight_unit", "SECRET_VALUE"); prefs.getFloat("weight", 170.5f);'
        self.assertEqual(facts([self.method(raw)],['app.'])['local_storage'],[])
        declared={'id':'E10001','status':'ok','phase':'local_storage','request':{'operation':'class','class_name':'app.Store'},
            'evidence':{'normalized_result':{'fields':[{'name':'prefs','reported_type':'android.content.SharedPreferences'}]}}}
        data=facts([declared,self.method(raw)],['app.'])
        self.assertEqual({k['key'] for k in data['local_storage'][0]['keys']},{'weight_unit','weight'})
        self.assertNotIn('SECRET_VALUE',json.dumps(data))
        self.assertNotIn('170.5',json.dumps(data))

    def test_dynamic_preference_key_is_only_a_prefix(self):
        source='SharedPreferences prefs; prefs.putBoolean("clicked_today_" + day, true); prefs.getInt("version", 1);'
        keys=facts([self.method(source)],['app.'])['local_storage'][0]['keys']
        self.assertEqual([(k['key'],k['key_kind']) for k in keys],[('clicked_today_','expression_prefix'),('version','literal')])

    def test_urls_remove_credentials_queries_fragments_and_long_tokens(self):
        self.assertEqual(clean_url('https://user:pass@example.test/api?key=SECRET#private'),'https://example.test/api')
        data=facts([self.method('builder.baseUrl("https://user:pass@example.test/api?key=SECRET");',phase='remote')],['app.'])
        self.assertEqual(data['remote_endpoints'][0]['runtime'],'not_called')
        self.assertNotIn('SECRET',json.dumps(data))
        self.assertNotIn('pass',json.dumps(data))
        self.assertIsNone(clean_url('https://example.test:invalid/path'))

    def test_abstract_or_unavailable_method_source_is_not_a_successful_contract(self):
        record=self.method('')
        record['evidence']['normalized_result'].update(source=None,body_status='not_available')
        data=facts([record],['app.'])
        self.assertEqual(data['local_storage'],[])
        self.assertEqual(data['remote_endpoints'],[])

    def test_literal_ddl_exports_columns_without_default_values(self):
        record=self.method('db.execSQL("CREATE TABLE IF NOT EXISTS `exercise` (`id` TEXT NOT NULL, `seconds` INTEGER DEFAULT 999)");')
        storage=facts([record],['app.'])['local_storage'][0]
        self.assertEqual(storage['tables'],['exercise'])
        self.assertEqual([c['name'] for c in storage['table_schemas'][0]['columns']],['id','seconds'])
        self.assertNotIn('999',json.dumps(storage))

    def test_packaged_inventory_uses_structure_only_and_keeps_protobuf_unknown(self):
        items=[{'id':'AS1','apk':'base.apk','member':'assets/config.json','kind':'json','status':'extracted','inspection':{'keys':['unit']},'values':'DO_NOT_COPY'},
            {'id':'AS2','apk':'split.apk','member':'res/raw/cache.pb','kind':'other','status':'extracted','inspection':{'status':'raw_only'}},
            {'id':'AS3','apk':'base.apk','member':'res/drawable/icon.png','kind':'image','status':'extracted'}]
        data=packaged_data({'entries':items})
        self.assertEqual(len(data),2)
        self.assertEqual(data[1]['extension'],'.pb')
        self.assertNotIn('DO_NOT_COPY',json.dumps(data))

    def test_projection_retains_column_types_null_constraints_and_citations(self):
        value=facts([self.method('db.execSQL("CREATE TABLE `exercise` (`id` TEXT NOT NULL, `seconds` INTEGER)");')],['app.'])
        value['limits']=[]
        compact=projection(value)
        table=compact['local_storage'][0]
        self.assertEqual(table['table_schemas'],{'exercise':{'id':'TEXT NOT NULL','seconds':'INTEGER'}})
        self.assertEqual(table['evidence_ids'],['E10002'])
        self.assertIn('unknown',compact['field_semantics'])
        self.assertEqual(compact['omitted_items'],{})

    def test_manifest_namespace_can_differ_from_application_id(self):
        value=prefixes({'facts':{'package_name':'different.id'},'components':[{'name':'com.example.product.home.MainActivity','actions':['android.intent.action.MAIN']}]})
        self.assertIn('com.example.product.',value)
        self.assertIn('different.id.',value)

    def test_obfuscated_data_namespaces_and_database_implementations_are_prioritized(self):
        names=['app.network.a','app.repository.api.b','app.databinding.NetworkErrorBinding','app.NotifyService','app.DatabaseEncryptionHelper','app.db.PlanDatabase_Impl']
        remote=candidates_for(names,'remote')
        self.assertEqual(set(remote),{'app.network.a','app.repository.api.b'})
        self.assertEqual(candidates_for(names,'local_storage')[0],'app.db.PlanDatabase_Impl')
        self.assertEqual(set(select_classes(remote,'remote')),set(remote))
        self.assertLess(method_priority({'name':'createOpenDelegate'}),method_priority({'name':'getAutoMigrations'}))

    def test_root_room_delegate_requires_constructor_link_and_keeps_evidence(self):
        factory=self.method('return new ox(this);',name='app.Db_Impl')
        methods=[{'name':'<init>','dex_descriptor':'(Lapp/Db_Impl;)V'},
                 {'name':'a','dex_descriptor':'(Lx;)V','overload_index':0}]
        def query(op, group, class_name, **selector):
            if op=='class':
                return {'id':'E2','status':'ok','evidence':{'normalized_result':{'class_name':'defpackage.ox','methods':methods}}}
            self.assertEqual((class_name,selector['method_name']),('defpackage.ox','a'))
            body=self.method('db.execSQL("CREATE TABLE sample (id INTEGER)");',name=class_name)
            body['id']='E3'
            return body
        records=room_delegate(query,factory,set(),['app.'],2)
        storage=facts([records[-1]],['app.'])['local_storage'][0]
        self.assertEqual(storage['tables'],['sample'])
        self.assertEqual(storage['evidence_ids'],['E3',factory['id'],'E2'])
        self.assertIn('shared library',storage['ownership'])
        methods[0]['dex_descriptor']='(Lother/Db_Impl;)V'
        self.assertEqual(len(room_delegate(query,factory,set(),['app.'],2)),1)

    def test_merged_room_constructor_checks_reference_to_the_factory_overload(self):
        for arguments, descriptor in [('this', '(Ljava/lang/Object;I)V'),
                                      ('this, 1', '(Landroidx/room/RoomDatabase;I)V'),
                                      ('0, this', '(ILapp/BaseDatabase;)V')]:
            with self.subTest(arguments=arguments):
                factory=self.method(f'return new ox({arguments});',name='app.Db_Impl')
                factory['request'].update(method_name='createOpenDelegate',overload_index=1)
                caller={k:factory['request'][k] for k in ('class_name','method_name','overload_index')}
                ref={'source_selector':caller}
                methods=[{'name':'<init>','dex_descriptor':descriptor,'overload_index':2},
                         {'name':'a','dex_descriptor':'(Lx;)V','overload_index':0}]
                def query(op, group, class_name, **selector):
                    if op=='class':
                        return {'id':'E2','status':'ok','evidence':{'normalized_result':{'class_name':'defpackage.ox','methods':methods}}}
                    self.assertEqual(class_name,'defpackage.ox')
                    if op=='references':
                        self.assertEqual(selector,{'method_name':'<init>','overload_index':2})
                        return {'id':'E3','status':'ok','evidence':{'normalized_result':{'references':[ref]}}}
                    self.assertEqual(selector,{'method_name':'a','overload_index':0})
                    return dict(self.method('db.execSQL("CREATE TABLE sample (id INTEGER)");',name=class_name),id='E4')
                records=room_delegate(query,factory,set(),['app.'],3)
                storage=facts([r for r in records if r.get('delegate_evidence')],['app.'])['local_storage']
                self.assertEqual(len(storage),1)
                self.assertEqual(set(storage[0]['evidence_ids']),{'E4',factory['id'],'E2','E3'})
                self.assertIn('shared library',storage[0]['ownership'])
                caller['overload_index']=0
                rejected=room_delegate(query,factory,set(),['app.'],3)
                self.assertFalse(any('delegate_evidence' in r for r in rejected))
                self.assertLessEqual(len(room_delegate(query,factory,set(),['app.'],2)),2)
                ref={'kind':'method','containing_class':'app.Db_Impl','name':'createOpenDelegate'}
                factory['request']['overload_index']=0
                for count, accepted in ((1,True),(2,False)):
                    factory['evidence']['normalized_result']['overload_count']=count
                    found=room_delegate(query,factory,set(),['app.'],3)
                    self.assertEqual(any('delegate_evidence' in r for r in found),accepted)
                factory['evidence']['normalized_result']['method']['dex_descriptor']='()Lox;'
                for signature, accepted in (('()Lox;',True),('(I)Lox;',False)):
                    ref['direct_invokes']=[{'source_raw_method_id':'app.Db_Impl.createOpenDelegate'+signature}]
                    found=room_delegate(query,factory,set(),['app.'],3)
                    self.assertEqual(any('delegate_evidence' in r for r in found),accepted)

    def test_empty_discovery_publishes_limits_but_provider_failure_does_not(self):
        from contextlib import nullcontext
        for offline in (False, True):
            with self.subTest(offline=offline), TemporaryDirectory() as folder:
                root=Path(folder)
                for directory in ('reference','analysis','logs'):
                    (root/directory).mkdir()
                (root/'reference/original.apk').write_bytes(b'APK')
                apk=digest(root/'reference/original.apk')
                for path in ('analysis/rea-report.json','analysis/deep.json','analysis/assets.json'):
                    write_json(root/path,{'apk_sha256':apk})
                def query(root,config,request,number,rpc,**options):
                    path=f'logs/{number}.json'
                    evidence={'subject':{'digest':{'sha256':apk}},'normalized_result':{'matches':[], 'coverage':'complete'}}
                    write_json(root/path,evidence)
                    return {'id':f'E{number}','status':'failed' if offline else 'ok','phase':'discovery','request':request,
                            'path':path,'sha256':digest(root/path),'evidence':evidence}
                tools={'tools':[{'name':'search_android_classes','inputSchema':{'properties':{'offset':{},'limit':{}}}}]}
                package={'facts':{'package_name':'app'},'components':[],'apk_sha256':apk}
                with patch('ach.data_model.rea_session',return_value=nullcontext(lambda *args: tools)), patch('ach.fresh.rea_query',side_effect=query), patch('ach.data_model.validate_catalog',return_value={'entries':[]}), patch('ach.data_model.documentation_input',return_value=package):
                    if offline:
                        with self.assertRaisesRegex(HarnessError,'queries failed'):
                            analyze(root,{'rea':{}})
                        self.assertFalse((root/'analysis/data-model.json').exists())
                    else:
                        value=analyze(root,{'rea':{}})
                        self.assertEqual(value['local_storage'],[])
                        self.assertTrue(any('No data-layer candidate' in s for s in value['limits']))

    def test_balanced_phases_pagination_cache_and_evidence_integrity(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'reference').mkdir();(root/'reference/original.apk').write_bytes(b'APK')
            (root/'analysis').mkdir();(root/'logs').mkdir()
            apk=digest(root/'reference/original.apk')
            write_json(root/'analysis/rea-report.json',{'scope':'static-package-only','apk_sha256':apk,'limitations':[],
                'evidence':{'operation':'inspect_android_package','evidence_id':'package','subject':{'digest':{'sha256':apk}},'normalized_result':{'package_name':'app'}}})
            write_json(root/'analysis/deep.json',{'apk_sha256':apk,'records':[]})
            write_json(root/'analysis/assets.json',{})
            seen=[]
            @contextmanager
            def session(config,path):
                yield lambda *args:{'tools':[{'name':'search_android_classes','inputSchema':{'properties':{'limit':{},'offset':{}}}}]}
            def query(root,config,request,number,rpc,**options):
                seen.append((deepcopy(request),options))
                operation=request['operation'];name=request['class_name']
                if operation=='search':
                    value={'matches':['com.applovin.Model'],'next_offset':512,'coverage':'partial'} if not options['search_offset'] else {'matches':['app.TrainModel','app.Prefs','app.Api'],'next_offset':None,'coverage':'complete'}
                elif operation=='class':
                    value={'class_name':name,'fields':[{'name':'value','reported_type':'int'}],
                        'methods':[{'name':'<init>','overload_index':0,'is_constructor':True}]}
                elif operation=='method':
                    value={'body_status':'available','source':{'text':'android.content.SharedPreferences p; p.getInt("count", 0);'}}
                else:value={'references':[]}
                evidence={'operation':{'search':'search_android_classes','class':'inspect_android_class','method':'inspect_android_method','references':'trace_android_references'}[operation],
                    'evidence_id':'real'+str(number),'subject':{'digest':{'sha256':apk}},'normalized_result':value}
                path=root/f'logs/E{number}.json';write_json(path,evidence)
                return {'id':f'E{number}','status':'ok','request':request,'path':path.relative_to(root).as_posix(),'sha256':digest(path),'evidence':evidence}
            with patch('ach.data_model.validate_catalog',return_value={'entries':[]}),patch('ach.data_model.rea_session',side_effect=session),patch('ach.fresh.rea_query',side_effect=query),patch('ach.data_model.QUOTAS',{'entities':2,'local_storage':2,'remote':2}):
                result=analyze(root,{'rea':{}})
            self.assertEqual(result['entities'][0]['class_name'],'app.TrainModel')
            self.assertTrue(any(x[1]['search_offset']==512 for x in seen))
            self.assertEqual(set(x['phase'] for x in result['evidence']),{'discovery','entities','local_storage','remote'})
            self.assertFalse(any('applovin' in x[0]['class_name'] for x in seen))
            with patch('ach.data_model.rea_session') as again:
                self.assertEqual(analyze(root,{}),result)
                again.assert_not_called()
            (root/result['evidence'][0]['path']).write_text('{}')
            with self.assertRaisesRegex(HarnessError,'evidence changed'):read(root,{})

    def test_cli_refresh_binds_both_stages_without_repeating_device_survey(self):
        from ach.cli import main
        from ach.engine import initialize, Project
        from zipfile import ZipFile
        with TemporaryDirectory() as folder:
            base=Path(folder);root=base/'project'
            apk=base/'app.apk'
            with ZipFile(apk,'w') as archive:archive.writestr('AndroidManifest.xml','manifest')
            config=base/'fresh.json';write_json(config,{})
            outputs={'data-model':['analysis/data-model.json','reports/data-model.md'],
                     'device-survey':['analysis/runtime.json'], 'evidence-agents':['analysis/agents.json','reports/agent-analysis.md'],
                     'synova-compose':['analysis/fresh-analysis.json']}
            workflow=base/'workflow.toml'
            workflow.write_text('name="refresh-test"\n'+''.join('\n[[stages]]\nid='+json.dumps(sid)+'\ncommand='+json.dumps(['{python}','-c','pass','--sha256',digest(config)])+'\ncheckpoint=false\noutputs='+json.dumps(paths)+'\n' for sid,paths in outputs.items()))
            initialize(root,workflow,apk)
            write_json(root/'reference/fresh.json',{})
            project=Project(root)
            with project.db:
                for sid,paths in outputs.items():
                    for name in paths:
                        path=root/name;path.parent.mkdir(exist_ok=True);path.write_text('{}')
                    project.state(sid,'COMPLETED',artifacts={name:digest(root/name) for name in paths})
            project.close()
            def refresh(root,config,**options):
                write_json(root/'analysis/data-model.json',{'new':True})
            for error, code in ((KeyboardInterrupt(),130),(HarnessError('REA MCP response timed out'),1)):
                with patch('ach.data_model.analyze',side_effect=error) as attempt:
                    self.assertEqual(main(['analyze-data',str(root),'--refresh']),code)
                    attempt.assert_called_once()
                project=Project(root)
                try:
                    self.assertEqual([r['state'] for r in project.rows()],['FAILED','COMPLETED','PENDING','PENDING'])
                    project.verify_history(project.workflow())
                finally:project.close()
                with patch('ach.data_model.analyze') as cached:
                    self.assertEqual(main(['analyze-data',str(root)]),1)
                    cached.assert_not_called()
            with patch('ach.data_model.analyze',side_effect=refresh):
                self.assertEqual(main(['analyze-data',str(root),'--refresh']),0)
            project=Project(root)
            try:
                self.assertEqual({r['id']:r['state'] for r in project.rows()},
                    {'data-model':'COMPLETED','device-survey':'COMPLETED','evidence-agents':'PENDING','synova-compose':'PENDING'})
                project.verify_history(project.workflow())
            finally:project.close()
            def agents(root, config, **options):
                for name in outputs['evidence-agents']:
                    (root/name).write_text('{"updated": true}')
            with patch('ach.specialists.run_specialists',side_effect=agents), patch('ach.specialists.inputs_changed',return_value=True):
                self.assertEqual(main(['analyze-evidence',str(root)]),0)
                self.assertEqual(main(['analyze-evidence',str(root)]),0)
            project=Project(root)
            try:
                project.verify_history(project.workflow())
                self.assertEqual([r['state'] for r in project.rows()],['COMPLETED']*3+['PENDING'])
                with patch.object(project,'execute',return_value=False) as execute:
                    project.run()
                    self.assertEqual(execute.call_args.args[0]['id'],'synova-compose')
            finally:project.close()


    def test_legacy_refresh_preserves_approval_and_interrupt_invalidates_pending_review(self):
        from contextlib import closing
        from ach.cli import analysis_refresh
        from ach.engine import initialize, Project
        with TemporaryDirectory() as folder:
            base=Path(folder)
            workflow=base/'workflow.toml'
            workflow.write_text('[[stages]]\nid="synova-export"\noutputs=["reports/out.md"]\ncommand=["unused"]\ncheckpoint=true\n')
            project=base/'project'
            initialize(project,workflow)
            with closing(Project(project)) as p:
                (project/'reports/out.md').write_text('report')
                stages=p.workflow()
                with p.db:
                    p.state('synova-export','COMPLETED',artifacts=p.artifacts(stages[0]))
                def refresh():
                    return analysis_refresh(p,stages,'data-model','analysis/data-model.json',changing=True,action='ANALYZE_DATA')
                with self.assertRaisesRegex(HarnessError,'Approved report'), refresh():
                    self.fail('approved report must block first-time legacy data collection')
                with p.db:
                    p.state('synova-export','WAITING_APPROVAL',artifacts=p.artifacts(stages[0]))
                with self.assertRaises(KeyboardInterrupt), refresh():
                    raise KeyboardInterrupt()
                self.assertEqual(p.rows()[0]['state'],'PENDING')


if __name__=='__main__':unittest.main()
