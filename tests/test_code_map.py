from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from ach.code_map import PLAN_VERSION, grounded_routes, sampling_key, validate_plan
from ach.engine import HarnessError, digest
from ach.fresh import check, load, navigation_candidates, observation_schema, prepare_code_plan
from ach.integrations import write_json
from ach.navigation import Navigation, selector, state_id


class CodeMapTests(TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.nav=Navigation(self.root/'frontier.json','apk')
        self.route={'source_activity':'app.Catalog','target_activity':'app.Detail','trigger':'Open a workout',
            'conditions':[],'shared_template':'workout','behavior_variants':['timed','repetitions'],
            'citations':[{'evidence_id':'E0001','quote':'startActivity(new Intent(this, Detail.class));'}]}
        self.record={'id':'E0001','status':'ok','request':{'operation':'method','class_name':'app.Catalog'},
            'evidence':{'normalized_result':{'body_status':'available','source':{'text':self.route['citations'][0]['quote']}}}}

    def code_plan(self):
        return {'apk_sha256':'apk',**grounded_routes({'routes':[self.route],'limits':[]},[self.record])}

    def scene(self, cid, text, activity='app.Catalog'):
        controls=[{'id':f'C{i:04d}','class':'Card','resource_id':'app:id/workout','text':name,'labels':[name],
            'description':'','clickable':True,'scrollable':False,'enabled':True} for i,name in enumerate(text,1)]
        return {'id':cid,'activity':activity,'content_signature':cid,'controls':controls}

    def candidates(self, capture, variants=None, route_id=''):
        variants=variants or ['timed']*len(capture['controls'])
        obs={'name':'Workouts','private':False,'state_kind':'screen','stop_reason':'','next':{'kind':'tap'},
            'controls':[{'control_id':c['id'],'purpose':'Open workout '+c['text'],'effect':'navigation','code_evidence':[],
                'route_id':route_id,'template_family':'workout','behavior_variant':variant}
                for c,variant in zip(capture['controls'],variants)]}
        return obs,navigation_candidates(obs,capture,[],[],code_routes=self.code_plan()['routes'])

    def observe(self,capture,variants=None,route_id=''):
        obs,branches=self.candidates(capture,variants,route_id)
        return self.nav.observe(capture,obs,branches)

    def travel(self,before,after,branch,number=1,kind='screen',private=False):
        sid=state_id(before);intent=f'intent{number}'
        self.nav.begin(sid,branch,intent)
        action={'id':f'AC{number:04d}','intent_id':intent,'status':'executed','from_capture':before['id'],'to_capture':after['id']}
        self.nav.result(sid,branch,action)
        self.nav.review(action,before,after,{'name':'Destination','private':private,'state_kind':kind})

    def test_routes_require_exact_method_body_quotes_and_known_endpoints(self):
        plan=self.code_plan()
        self.assertEqual(len(plan['routes']),1)
        self.assertEqual(plan['routes'][0]['status'],'code_only')
        self.assertFalse(plan['routes'][0]['replayable'])
        self.assertEqual(grounded_routes(plan,[self.record])['routes'],plan['routes'])
        for mutation in ({'target_activity':'app.Invented'},{'source_activity':'app.Unrelated'},
                {'citations':[{'evidence_id':'E0001','quote':'startActivity(new Intent(this, Missing.class));'}]}):
            with self.subTest(mutation=mutation):
                rejected=grounded_routes({'routes':[dict(self.route,**mutation)],'limits':[]},[self.record])
                self.assertEqual(rejected['routes'],[])
                self.assertTrue(rejected['limits'])

    def test_static_map_does_not_create_observed_routes_or_select_invisible_controls(self):
        self.nav.set_code_plan(self.code_plan())
        home=self.scene('SC0001',['Workout'])
        sid=self.observe(home,route_id=self.code_plan()['routes'][0]['id'])
        branch,replay=self.nav.choose(sid)
        self.assertFalse(replay)
        self.assertEqual(branch['selector'],selector(home['controls'][0]))
        self.assertEqual(self.nav.data['edges'],[])
        self.assertEqual(self.nav.summary()['code_plan']['reviewed_route_actions'],{})
        self.nav.exports(self.root,'app','1')
        self.assertEqual(load(self.root/'.codex/android/ui-map.json')['screens'],{})
        links=load(self.root/'graphify-out/graph.json')['links']
        self.assertEqual(len(links),1)
        self.assertFalse(links[0]['replayable'])
        for b in list(self.nav.data['nodes'][sid]['branches'].values()): self.nav.blocked(sid,b,'Unavailable live UI')
        self.assertIsNone(self.nav.choose(sid)[0])

    def test_paywall_close_precedes_legal_links_and_refreshes_saved_priority(self):
        capture=self.scene('SC0001',['Điều khoản dịch vụ','Tiếp tục','btnIcon'])
        obs={'screen_id':'premium','name':'Premium','state_kind':'screen','private':False,'visual_controls':[],
             'next':{'kind':'inspect'},'controls':[
                 {'control_id':'C0001','purpose':'Mở điều khoản','effect':'navigation','code_evidence':[]},
                 {'control_id':'C0002','purpose':'Đăng ký trả phí','effect':'purchase','code_evidence':[]},
                 {'control_id':'C0003','purpose':'Đóng Premium bằng nút X','effect':'navigation','code_evidence':[]}]}
        branches=navigation_candidates(obs,capture,[],[])
        close=next(b for b in branches if b.get('control_id')=='C0003')
        old=deepcopy(branches);next(b for b in old if b.get('control_id')=='C0003')['priority']=8
        sid=self.nav.observe(capture,obs,old)
        self.nav.observe(capture,obs,branches)
        selected,_=self.nav.choose(sid)
        self.assertEqual(selected['control_id'],'C0003')
        self.assertLess(close['priority'],0)
        self.assertEqual(next(b for b in branches if b.get('control_id')=='C0002')['status'],'blocked')
        obs['name']='Detail';obs['screen_id']='detail'
        self.assertEqual(next(b for b in navigation_candidates(obs,capture,[],[]) if b.get('control_id')=='C0003')['priority'],8)

    def test_one_reviewed_representative_skips_other_items_but_preserves_variants(self):
        before=self.scene('SC0001',['Workout A','Workout B','Workout C'])
        sid=self.observe(before,['timed','timed','repetitions'])
        a=next(b for b in self.nav.data['nodes'][sid]['branches'].values() if b['selector']['text']=='Workout A')
        self.travel(before,self.scene('SC0002',['Start'],'app.Detail'),a)
        branches={b['selector']['text']:b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='tap'}
        self.assertEqual(branches['Workout B']['status'],'sampled_template')
        self.assertEqual(branches['Workout B']['covered_by'],'AC0001')
        self.assertEqual(branches['Workout C']['status'],'pending')
        self.assertEqual(len(self.nav.data['edges']),1)
        resumed=Navigation(self.nav.path,'apk')
        self.assertEqual(resumed.choose(sid)[0]['selector']['text'],'Workout C')
        samples=resumed.summary()['template_samples']
        self.assertEqual(samples[0]['status'],'sampled_not_tested')

    def test_sampling_crosses_titles_viewports_and_counts_not_other_source_activities(self):
        before=self.scene('SC0001',['Workout A'])
        sid=self.observe(before)
        self.travel(before,self.scene('SC0002',['Start'],'app.Detail'),self.nav.choose(sid)[0])
        other=self.scene('SC0003',['Workout B','Workout C','Workout D'])
        other_id=self.observe(other)
        self.assertTrue(all(b['status']=='sampled_template' for b in self.nav.data['nodes'][other_id]['branches'].values() if b['kind']=='tap'))
        unrelated=self.scene('SC0004',['Workout B'],'app.OtherCatalog')
        unrelated_id=self.observe(unrelated)
        self.assertEqual(self.nav.choose(unrelated_id)[0]['kind'],'tap')

    def test_different_observed_destination_reopens_sampled_group(self):
        before=self.scene('SC0001',['A','B','C']);sid=self.observe(before)
        taps=[b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='tap']
        self.travel(before,self.scene('SC0002',['Start'],'app.Detail'),taps[0])
        self.travel(before,self.scene('SC0003',['Video'],'app.VideoDetail'),taps[1],2)
        self.assertEqual(taps[2]['status'],'pending')
        self.assertEqual(self.nav.summary()['template_samples'],[])

    def test_loading_and_private_destination_do_not_establish_representative(self):
        for kind,private in [('loading',False),('advertisement',False),('screen',True)]:
            with self.subTest(kind=kind):
                self.nav=Navigation(self.root/f'{kind}-{private}.json','apk')
                before=self.scene('SC0001',['A','B']);sid=self.observe(before)
                taps=[b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='tap']
                self.travel(before,self.scene('SC0002',['Loading'],'app.Detail'),taps[0],kind=kind,private=private)
                self.assertEqual(taps[1]['status'],'pending')

    def test_unknown_variant_and_sensitive_controls_are_never_sampled(self):
        capture=self.scene('SC0001',['A','Save workout'])
        obs,branches=self.candidates(capture,['unknown','timed'])
        self.assertFalse(branches[0]['sample_key'])
        self.assertEqual(branches[1]['status'],'blocked')
        self.assertNotIn('sample_key',branches[1])
        for kind in ['advertisement','system_gate']:
            obs['state_kind']=kind
            self.assertTrue(all(not b.get('sample_key') for b in navigation_candidates(obs,capture,[],[])))

    def test_code_hint_prioritizes_unreviewed_route_and_retains_runtime_guards(self):
        plan=self.code_plan();self.nav.set_code_plan(plan)
        capture=self.scene('SC0001',['Unmapped','Mapped'])
        obs,branches=self.candidates(capture)
        branches[1]['code_route']=plan['routes'][0]['id']
        sid=self.nav.observe(capture,obs,branches)
        self.assertEqual(self.nav.choose(sid)[0]['selector']['text'],'Mapped')
        self.nav.blocked(sid,branches[1]|{'id':next(b['id'] for b in self.nav.data['nodes'][sid]['branches'].values() if b['selector']['text']=='Mapped')},'Unsafe live control')
        self.assertEqual(self.nav.choose(sid)[0]['selector']['text'],'Unmapped')

    def test_same_activity_code_route_stays_unverified_until_changed_state_is_reviewed(self):
        route=dict(self.code_plan()['routes'][0],target_activity='app.Catalog')
        self.nav.set_code_plan({'apk_sha256':'apk','routes':[route],'limits':[]})
        before=self.scene('SC0001',['A']);sid=self.observe(before,route_id=route['id'])
        branch=self.nav.choose(sid)[0]
        self.assertEqual(self.nav.code_distance(branch),0)
        self.travel(before,self.scene('SC0002',['Dialog']),branch)
        self.assertEqual(self.nav.summary()['code_plan']['reviewed_route_actions'],{route['id']:'AC0001'})

    def test_code_goal_uses_only_a_verified_return_route_to_other_frontier(self):
        home=self.scene('SC0001',['A','B']);sid=self.observe(home,['different-A','different-B'])
        taps=[b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='tap']
        a=self.scene('SC0002',['Unmapped'],'app.A');b=self.scene('SC0003',['New screen'],'app.B')
        self.travel(home,a,taps[0]);self.travel(home,b,taps[1],2)
        self.observe(a)
        route=dict(self.code_plan()['routes'][0],source_activity='app.B',target_activity='app.Unseen')
        self.nav.set_code_plan({'apk_sha256':'apk','routes':[route],'limits':[]})
        obs,branches=self.candidates(b);branches[0]['code_route']=route['id']
        self.nav.observe(b,obs,branches)
        chosen,replay=self.nav.choose(sid)
        self.assertTrue(replay)
        self.assertEqual(chosen['target'],state_id(b))
        self.nav.blocked(sid,chosen,'Route no longer matches')
        self.assertNotEqual(self.nav.choose(sid)[0].get('target'),state_id(b))

    def test_sampling_after_loading_requires_contiguous_capture_evidence(self):
        before=self.scene('SC0001',['A','B']);sid=self.observe(before)
        taps=[b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='tap']
        loading=self.scene('SC0002',['Loading'],'app.Detail')
        self.travel(before,loading,taps[0],kind='loading')
        obs,branches=self.candidates(loading);obs['state_kind']='loading'
        self.nav.observe(loading,obs,branches)
        wait=self.nav.choose(state_id(loading))[0]
        self.travel(loading,self.scene('SC0003',['Start'],'app.Detail'),wait,2)
        self.assertEqual(taps[1]['status'],'sampled_template')
        self.nav.data['edges'][-1]['from_capture']='SC_UNRELATED'
        self.nav.coalesce()
        self.assertEqual(taps[1]['status'],'pending')

    def plan_fixture(self):
        for folder in ['analysis','reference','logs']: (self.root/folder).mkdir()
        apk=self.root/'reference/original.apk';apk.write_bytes(b'apk')
        report=self.root/'analysis/rea-report.json'
        write_json(report,{'scope':'static-package-only','apk_sha256':digest(apk),'limitations':[],
            'evidence':{'operation':'inspect_android_package','evidence_id':'package','subject':{'digest':{'sha256':digest(apk)}},'normalized_result':{'package_name':'app'}}})
        static={'records':[self.record]};write_json(self.root/'analysis/deep.json',static)
        return apk,static

    def test_cached_plan_verifies_apk_source_and_raw_files_without_requerying(self):
        apk,static=self.plan_fixture()
        proposal={'routes':[self.route],'limits':['Bounded']}
        writer=Mock(side_effect=[{'queries':[],'stop_reason':'Enough'},proposal])
        with patch('ach.fresh.ask',writer):
            plan=prepare_code_plan(self.root,{'max_queries':4},static,Mock())
        self.assertEqual(len(plan['routes']),1)
        with patch('ach.fresh.ask',side_effect=AssertionError('No query on resume')):
            self.assertEqual(prepare_code_plan(self.root,{},static,Mock()),plan)
        apk.write_bytes(b'other')
        with self.assertRaises(HarnessError): prepare_code_plan(self.root,{},static,Mock())

    def test_large_unicode_code_context_keeps_ids_and_raw_evidence_within_prompt_budget(self):
        _,static=self.plan_fixture()
        static['records']=[dict(deepcopy(self.record),id=f'E{i:04d}') for i in range(44)]
        for record in static['records']:
            record['evidence']['normalized_result']['source']['text']='Điều hướng màn hình; '*4000
        original=deepcopy(static)
        writer=Mock(side_effect=[{'queries':[],'stop_reason':'Bounded'}, {'routes':[],'limits':['Excerpts only']}])
        with patch('ach.fresh.ask',writer):prepare_code_plan(self.root,{},static,Mock())
        self.assertEqual(static,original)
        for call in writer.call_args_list:
            data=call.args[3]
            self.assertLess(len(json.dumps(data,ensure_ascii=False).encode('utf-8')),200000)
            self.assertEqual([r['id'] for r in data['records']],[r['id'] for r in static['records']])
            self.assertTrue(all(r['omitted_characters']>0 for r in data['records']))

    def test_provider_mismatch_stops_after_first_query_and_retains_failure(self):
        apk,static=self.plan_fixture()
        query={'operation':'class','class_name':'app.Detail','method_name':'','query':'','overload_index':0,'purpose':'Inspect'}
        failure={'id':'E0001','status':'failed','request':query,'provider_blocked':'Expected engine 0.8.0; JAR reported 0.7.1'}
        with patch('ach.fresh.ask',return_value={'queries':[query,dict(query,class_name='app.Other')],'stop_reason':''}), \
                patch('ach.fresh.rea_query',return_value=failure) as query_tool:
            with self.assertRaisesRegex(HarnessError,'provider must be repaired'):
                prepare_code_plan(self.root,{},static,Mock())
        query_tool.assert_called_once()
        self.assertEqual(len(load(self.root/'runtime/code-plan-work.json')['records']),1)
        self.assertFalse((self.root/'runtime/code-plan.json').exists())

    def test_changed_raw_code_evidence_is_not_reused(self):
        apk,static=self.plan_fixture()
        raw=self.root/'logs/raw.json';raw.write_text('original raw evidence')
        plan={**self.code_plan(),'version':PLAN_VERSION,'apk_sha256':digest(apk),
            'static_sha256':digest(self.root/'analysis/deep.json'),'records':[],
            'artifacts':[{'path':'logs/raw.json','sha256':digest(raw)}]}
        (self.root/'runtime').mkdir();write_json(self.root/'runtime/code-plan.json',plan)
        raw.write_text('modified evidence')
        with self.assertRaisesRegex(HarnessError,'Evidence file changed'):
            prepare_code_plan(self.root,{},static,Mock())
