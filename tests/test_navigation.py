from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from ach.navigation import Navigation, locate, selector, semantic_signature, interaction_signature, state_id, tab_navigation
from ach.fresh import navigation_candidates, route_decision


class NavigationTests(unittest.TestCase):
    def test_live_counters_do_not_hide_changed_actions_or_screen_content(self):
        timer = {'class':'TextView','resource-id':'app:id/tv_total_timer','text':'01:18'}
        later = dict(timer,text='01:19')
        self.assertEqual(interaction_signature([timer]), interaction_signature([later]))
        self.assertNotEqual(semantic_signature([timer]), semantic_signature([later]))
        self.assertNotEqual(interaction_signature([timer,{'text':'Exercise one'}]),
            interaction_signature([later,{'text':'Exercise two'}]))
        timer['interactions'] = ['CLICKABLE']
        later['interactions'] = ['CLICKABLE']
        self.assertNotEqual(interaction_signature([timer]), interaction_signature([later]))
    def test_navigation_state_ignores_geometry_and_focus_but_preserves_content_and_selection(self):
        a=[dict(text='Workout',bounds='[0,0][100,100]',state=['FOCUSED'])]
        b=[dict(text='Workout',bounds='[0,50][100,150]',state=[])]
        self.assertEqual(semantic_signature(a),semantic_signature(b))
        self.assertNotEqual(semantic_signature(a),semantic_signature([dict(text='Other workout')]))
        self.assertNotEqual(semantic_signature(b),semantic_signature([dict(text='Workout',state=['SELECTED'])]))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nav = Navigation(self.root / "navigation.json", "apk")
        self.control = dict(id="C0001", resource_id="app:id/item", text="Detail", description="", labels=["Detail"],
            clickable=True, scrollable=False, enabled=True, **{"class": "Button"})

    def capture(self, signature, cid):
        return {"id": cid, "activity": "Main", "content_signature": signature, "controls": [deepcopy(self.control)]}

    def branch(self, name="Open detail", status="pending"):
        return dict(selector=selector(self.control), kind="tap", direction="up", purpose=name, effect="navigation",
            code_evidence=[], priority=1, status=status, reason="blocked effect" if status == "blocked" else "")

    def observe(self, capture, branches, private=False):
        return self.nav.observe(capture, {"name": capture["content_signature"], "private": private}, branches)

    def travel(self, before, after, branch):
        sid = state_id(before)
        self.nav.begin(sid, branch, before["id"])
        action = {"id": "AC" + before["id"], "intent_id": before["id"], "status": "executed", "to_capture": after["id"]}
        self.nav.result(sid, branch, action)
        self.nav.review(action, before, after, {"name": "Destination", "private": False})

    def test_legacy_static_ad_is_removed_from_verified_routes_and_public_graph(self):
        before, ad = self.capture("home","1"), self.capture("ad","2")
        home = self.observe(before,[self.branch()])
        branch, _ = self.nav.choose(home)
        self.travel(before,ad,branch)
        self.observe(ad,[])
        self.nav.restore_static_ad_privacy([{"capture_id":"2","review_mode":"static_ad_activity"}])
        self.nav.exports(self.root,"pkg","1")
        graph = json.loads((self.root/"graphify-out/graph.json").read_text())
        self.assertEqual([n["id"] for n in graph["nodes"]],[home])
        self.assertFalse(graph["links"])
        self.assertFalse(self.nav.data["edges"][0]["replayable"])
        self.assertEqual(self.nav.summary()["verified_edges"],0)

    def test_backtracking_reuses_only_reviewed_edges_and_reaches_other_frontier(self):
        home, detail = self.capture("home", "1"), self.capture("detail", "2")
        home_id = self.observe(home, [self.branch()])
        branch, replay = self.nav.choose(home_id)
        self.assertFalse(replay)
        self.travel(home, detail, branch)
        detail_id = self.observe(detail, [self.branch("Other branch")])
        branch, replay = self.nav.choose(home_id)
        self.assertTrue(replay)
        self.assertEqual(branch["target"], detail_id)
        self.nav.blocked(home_id, branch, "selector changed")
        self.assertIsNone(self.nav.choose(home_id)[0])
        self.assertEqual(self.nav.summary()["branches"]["pending"], 1)

    def test_blocked_branch_does_not_stop_other_branches_and_state_survives_resume(self):
        home = self.capture("home", "1")
        blocked = self.branch("Purchase", "blocked")
        blocked["selector"] = dict(blocked["selector"], text="Buy")
        sid = self.observe(home, [blocked, self.branch()])
        selected, _ = self.nav.choose(sid)
        self.assertEqual(selected["purpose"], "Open detail")
        self.nav.begin(sid, selected, "interrupted")
        resumed = Navigation(self.nav.path, "apk")
        self.assertIsNone(resumed.choose(sid)[0])
        self.assertEqual(resumed.summary()["branches"], {"blocked": 1, "uncertain": 1})
        with self.assertRaises(ValueError):
            Navigation(self.nav.path, "other-apk")

    def test_other_functional_screens_precede_repeated_collection_scrolling(self):
        home, listing = self.capture('home', '1'), self.capture('list', '2')
        self.observe(home, [self.branch()])
        scroll = dict(self.branch('Scroll'), kind='swipe', effect='scroll', priority=2)
        back = dict(self.branch('Back'), kind='back', priority=9)
        sid = self.observe(listing, [scroll, back])
        chosen, replay = self.nav.choose(sid)
        self.assertEqual(chosen['kind'], 'back')
        self.assertFalse(replay)
        self.assertTrue(all(b['status'] == 'pending' for b in self.nav.data['nodes'][sid]['branches'].values()))
        self.observe(listing, [self.branch('New workflow')])
        self.assertEqual(self.nav.choose(sid)[0]['purpose'], 'New workflow')
        for n in self.nav.data['nodes'].values():
            for b in n['branches'].values():
                if b['kind'] == 'tap': b['status'] = 'blocked'
        self.assertEqual(self.nav.choose(sid)[0]['kind'], 'swipe')

    def test_selector_uses_current_ui_not_saved_coordinates_or_control_ids(self):
        saved = selector(self.control)
        current = dict(self.control, id="C0099", bounds=[100, 100, 200, 200])
        self.assertEqual(locate([current], saved), current)
        self.assertIsNone(locate([current, current], saved))
        self.assertIsNone(locate([dict(current, text="Changed")], saved))

    def test_ui_map_ignores_synthetic_wait_selectors_when_checking_tap_ambiguity(self):
        home,detail=self.capture('home','1'),self.capture('detail','2')
        sid=self.observe(home,[self.branch()])
        branch,_=self.nav.choose(sid)
        self.travel(home,detail,branch)
        for node in self.nav.data['nodes'].values():
            node['branches']['wait']={'id':'wait','kind':'wait','selector':{'class':'screenshot'}}
        self.nav.exports(self.root,'app','1')
        cache=json.loads((self.root/'.codex/android/ui-map.json').read_text())
        self.assertEqual(set(cache['screens']),{sid})
        self.assertEqual(len(cache['screens'][sid]['elements']),1)
        self.assertEqual(next(iter(cache['screens'][sid]['elements'].values()))['evidence'],'AC1')

    def test_private_branch_can_exit_without_exporting_its_content(self):
        capture = self.capture("private", "1")
        observation = {"name": "PRIVATE_SENTINEL", "private": True, "state_kind": "screen", "stop_reason": "private",
            "controls": [{"control_id": "C0001", "effect": "navigation", "purpose": "PRIVATE_SENTINEL", "code_evidence": []}]}
        branches = navigation_candidates(observation, capture, [], [])
        sid = self.nav.observe(capture, observation, branches)
        selected, _ = self.nav.choose(sid)
        self.assertEqual(selected["kind"], "back")
        self.assertIsNotNone(route_decision(selected, capture, observation, [], [])[0])
        self.nav.exports(self.root, "app", "1")
        self.assertNotIn("PRIVATE_SENTINEL", (self.root / "graphify-out/graph.json").read_text())
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps(self.nav.summary()))

    def test_ad_install_is_blocked_even_if_model_calls_it_navigation(self):
        capture = self.capture("ad", "1")
        observation = {"private": False, "state_kind": "advertisement", "stop_reason": "",
            "controls": [{"control_id": "C0001", "effect": "navigation", "purpose": "Install advertised app", "code_evidence": []}]}
        branches = navigation_candidates(observation, capture, [], [])
        self.assertEqual([b["kind"] for b in branches if b["status"] == "pending"], ["back"])

    def test_verified_selector_cache_has_no_coordinates_and_no_unvisited_controls(self):
        home, detail = self.capture("home", "1"), self.capture("detail", "2")
        sid = self.observe(home, [self.branch()])
        self.travel(home, detail, self.nav.choose(sid)[0])
        self.nav.exports(self.root, "app", "1")
        cache = json.loads((self.root / ".codex/android/ui-map.json").read_text())
        self.assertEqual(len(cache["screens"][sid]["elements"]), 1)
        self.assertNotIn('"bounds"', json.dumps(cache))
        self.assertNotIn('"center"', json.dumps(cache))
        self.assertTrue(next(iter(cache["screens"][sid]["elements"].values()))["verified"])
        self.assertTrue(json.loads((self.root / "graphify-out/graph.json").read_text())["directed"])

    def test_layout_failure_still_allows_coordinate_free_back_after_real_screenshot(self):
        capture = dict(self.capture("animated", "1"), controls=[], png="real.png")
        observation = {"name": "Animated", "private": False, "state_kind": "screen", "controls": [], "visual_controls": []}
        branches = navigation_candidates(observation, capture, [], [])
        self.assertEqual(len(branches), 1)
        decision = route_decision(branches[0], capture, observation, [], [])[0][0]
        self.assertEqual(decision["kind"], "back")
        self.assertEqual(decision["target"], {})

    def test_stale_branch_can_retry_once_only_if_no_input_was_sent(self):
        capture = self.capture("home", "1")
        sid = self.observe(capture, [self.branch()])
        b = next(iter(self.nav.data["nodes"][sid]["branches"].values()))
        b.update(status="blocked", reason="Stale UI structure", input_sent=False)
        self.observe(capture, [self.branch()])
        self.assertIsNotNone(self.nav.choose(sid)[0])
        b = next(iter(self.nav.data["nodes"][sid]["branches"].values()))
        b.update(status="blocked", reason="Stale UI structure", input_sent=False)
        self.observe(capture, [self.branch()])
        self.assertIsNone(self.nav.choose(sid)[0])
        b.update(stale_retries=0, input_sent=True)
        self.observe(capture, [self.branch()])
        self.assertIsNone(self.nav.choose(sid)[0])

    def test_same_control_in_another_viewport_is_a_route_hint_not_a_fabricated_edge(self):
        home, detail = self.capture("home", "1"), self.capture("detail", "2")
        sid = self.nav.observe(home, {"name": "Home", "private": False}, [self.branch()])
        resized = self.capture("home with banner", "3")
        resized_id = self.nav.observe(resized, {"name": "Home", "private": False}, [self.branch()])
        self.travel(home, detail, self.nav.choose(sid)[0])
        self.observe(detail, [self.branch("Unvisited child")])
        self.assertEqual(len(self.nav.data["edges"]), 1)
        branch, replay = self.nav.choose(resized_id)
        self.assertTrue(replay)
        self.assertEqual(branch["target"], state_id(detail))
        self.assertEqual(branch["status"], "known_route")

    def test_calendar_value_sampling_does_not_follow_infinite_months(self):
        a,b=self.capture("January", "1"),self.capture("February", "2")
        branch=dict(self.branch("Next month"), repeat_group="calendar-next")
        sid=self.nav.observe(a, {"name":"Calendar", "private":False}, [branch])
        self.travel(a,b,self.nav.choose(sid)[0])
        target=self.nav.observe(b, {"name":"Calendar", "private":False}, [branch])
        status=next(iter(self.nav.data['nodes'][target]['branches'].values()))
        self.assertEqual(status['status'],'sampled_repeat')
        self.assertIn('not tested',status['reason'])
        self.assertIsNone(self.nav.choose(target)[0])

    def test_horizontal_viewpager_has_horizontal_gestures(self):
        capture=self.capture('calendar','1')
        capture['controls'][0].update(scrollable=True,clickable=False,**{'class':'androidx.viewpager.widget.ViewPager'})
        observation={'name':'Calendar','private':False,'state_kind':'screen','stop_reason':'',
            'controls':[{'control_id':'C0001','effect':'scroll','purpose':'Browse calendar','code_evidence':[]}]}
        branches=navigation_candidates(observation,capture,[],[])
        self.assertEqual({b['direction'] for b in branches if b['kind']=='swipe'},{'left','right'})
        self.assertTrue(all(b.get('repeat_group') for b in branches if b['kind']=='swipe'))

    def test_ui_map_does_not_identify_two_screens_by_the_same_generic_back_button(self):
        home,detail=self.capture('home','1'),self.capture('detail','2')
        sid=self.observe(home,[self.branch()])
        self.travel(home,detail,self.nav.choose(sid)[0])
        self.observe(detail,[self.branch()])
        self.nav.exports(self.root,'app','1')
        self.assertEqual(json.loads((self.root/'.codex/android/ui-map.json').read_text())['screens'],{})

    def test_changed_destination_keeps_evidence_but_invalidates_old_route(self):
        before,a,b=self.capture('home','1'),self.capture('detail-a','2'),self.capture('detail-b','4')
        sid=self.observe(before,[self.branch()]);branch=self.nav.choose(sid)[0]
        self.travel(before,a,branch)
        variant=self.capture('home resized','5')
        variant_sid=self.nav.observe(variant,{'name':'home','private':False},[self.branch()])
        self.travel(dict(before,id='3'),b,branch)
        self.assertEqual(len(self.nav.data['edges']),2)
        self.assertFalse(self.nav.data['edges'][0]['replayable'])
        self.assertTrue(self.nav.data['edges'][1]['replayable'])
        self.assertEqual(next(iter(self.nav.data['nodes'][variant_sid]['branches'].values()))['target'],state_id(b))

    def test_unvisited_tab_is_prioritized_without_discarding_deep_frontier(self):
        home,detail=self.capture('home','1'),self.capture('detail','2')
        tab=dict(self.branch('Tab workouts'),priority=-1,selector=dict(selector(self.control),text='Workouts'))
        sid=self.observe(home,[self.branch(),tab])
        detail_branch=next(b for b in self.nav.data['nodes'][sid]['branches'].values() if b['priority']==1)
        self.travel(home,detail,detail_branch)
        back=dict(self.branch('Return'),kind='back',priority=9)
        target=self.observe(detail,[self.branch('Deeper feature'),back])
        selected,replay=self.nav.choose(target)
        self.assertFalse(replay)
        self.assertEqual(selected['kind'],'back')
        self.assertTrue(any(b['purpose']=='Deeper feature' and b['status']=='pending' for b in self.nav.data['nodes'][target]['branches'].values()))

    def test_web_skip_navigation_is_not_an_app_tab_goal(self):
        self.assertFalse(tab_navigation('Chuyển đến thanh điều hướng của trang web.',{'resource_id':''}))
        self.assertTrue(tab_navigation('Mở thẻ Tập',{'resource_id':'app:id/tag_discover'}))
        self.assertFalse(tab_navigation('Mở thẻ bài tập',{'resource_id':''}))

    def test_ad_back_nochange_is_bounded_per_visit_and_does_not_replay_uncertain_input(self):
        observation={'name':'Ad','private':False,'state_kind':'advertisement','ad_visit':'one'}
        branch=dict(self.branch('Exit ad'),kind='back',priority=0,ad_exit=True)
        before=self.capture('opaque-ad','1')
        sid=self.nav.observe(before,observation,[branch])
        for index in range(1,4):
            chosen,_=self.nav.choose(sid)
            self.assertIsNotNone(chosen)
            self.nav.begin(sid,chosen,str(index))
            after=self.capture('opaque-ad',str(index+1))
            action={'id':f'AC{index}','intent_id':str(index),'from_capture':before['id'],'to_capture':after['id'],'status':'no_change','input_sent':True}
            self.nav.result(sid,chosen,action)
            self.nav.review(action,before,after,observation)
            self.nav.observe(after,observation,[branch])
            before=after
        self.assertIsNone(self.nav.choose(sid)[0])
        self.nav.observe(before,dict(observation,ad_visit='two'),[branch])
        self.assertIsNotNone(self.nav.choose(sid)[0])
        stored=next(iter(self.nav.data['nodes'][sid]['branches'].values()))
        stored['status']='uncertain'
        self.nav.observe(before,dict(observation,ad_visit='three'),[branch])
        self.assertIsNone(self.nav.choose(sid)[0])

    def test_ad_canvas_cannot_be_used_as_a_close_button(self):
        capture=self.capture('ad','1');capture['screen_size']=[1000,1600]
        capture['controls'][0].update(bounds=[0,0,1000,1600],text='',resource_id='',labels=[])
        observation={'name':'Ad','private':False,'state_kind':'advertisement','stop_reason':'',
            'controls':[{'control_id':'C0001','effect':'navigation','purpose':'Đóng quảng cáo','code_evidence':[]}]}
        branches=navigation_candidates(observation,capture,[],[])
        self.assertEqual([b['kind'] for b in branches if b['status']=='pending'],['back'])

    def test_loading_overlay_does_not_permanently_block_the_underlying_screen(self):
        capture=self.capture('main-ui-already-in-layout','1')
        blocked=dict(self.branch(),status='blocked',reason='Transient/ad screen: only explicit close/skip or Back is allowed')
        sid=self.nav.observe(capture,{'name':'Loading','private':False,'state_kind':'loading'},[blocked])
        self.assertIsNone(self.nav.choose(sid)[0])
        self.nav.observe(capture,{'name':'Workouts','private':False,'state_kind':'screen'},[self.branch()])
        self.assertIsNotNone(self.nav.choose(sid)[0])
        stored=next(iter(self.nav.data['nodes'][sid]['branches'].values()))
        stored.update(status='blocked',reason=blocked['reason'])
        self.nav.save()
        resumed=Navigation(self.nav.path,'apk')
        self.assertIsNotNone(resumed.choose(sid)[0])

    def test_geometry_guard_upgrade_never_requeues_an_input_that_was_sent(self):
        sid = self.nav.observe(self.capture('same','1'), {'name':'Home','private':False}, [self.branch()])
        branch = next(iter(self.nav.data['nodes'][sid]['branches'].values()))
        branch.update(status='blocked',input_sent=False,reason='Stale UI structure; capture again')
        self.nav.data['selector_guard_version'] = 0
        self.nav.save()
        upgraded = Navigation(self.nav.path, 'apk')
        self.assertIsNotNone(upgraded.choose(sid)[0])
        branch['input_sent'] = True
        self.nav.save()
        upgraded = Navigation(self.nav.path, 'apk')
        self.assertIsNone(upgraded.choose(sid)[0])

    def test_back_can_return_once_when_its_destination_depends_on_the_live_stack(self):
        source = self.capture('detail','1')
        back = dict(self.branch(),kind='back',status='visited',priority=9,action_id='AC0001')
        sid = self.nav.observe(source, {'name':'Detail','private':False}, [back])
        self.nav.observe(self.capture('other','2'), {'name':'Other','private':False}, [self.branch()])
        chosen, replay = self.nav.choose(sid)
        self.assertEqual(chosen['kind'],'back')
        self.assertTrue(replay)
        self.assertIsNone(self.nav.choose(sid)[0])

    def test_unreachable_source_is_listed_and_reopened_only_when_observed_again(self):
        source = self.capture('detail','1')
        sid = self.nav.observe(source, {'name':'Detail','private':False}, [self.branch()])
        self.nav.unreachable('No route to this source')
        self.assertEqual(self.nav.summary()['branches']['unreachable'],1)
        self.assertIsNone(self.nav.choose(sid)[0])
        self.nav.observe(source, {'name':'Detail','private':False}, [self.branch()])
        self.assertIsNotNone(self.nav.choose(sid)[0])

    def test_identical_native_selectors_remain_separate_current_capture_branches(self):
        capture = self.capture('two-icons','1')
        capture['controls'].append(dict(capture['controls'][0],id='C0002'))
        observation = {'name':'Icons','private':False,'state_kind':'screen','stop_reason':'',
            'controls':[{'control_id':c['id'],'effect':'navigation','purpose':'Open '+c['id'],'code_evidence':[]} for c in capture['controls']]}
        sid = self.nav.observe(capture, observation, navigation_candidates(observation,capture,[],[]))
        taps = [b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='tap']
        self.assertEqual(len(taps),2)
        self.assertNotEqual(taps[0]['id'],taps[1]['id'])
        for branch in taps:
            selected, reason = route_decision(branch,capture,observation,[],[])
            self.assertFalse(reason)
            self.assertEqual(selected[0]['target']['control_id'],branch['control_id'])
        later = dict(capture,id='2')
        self.assertIsNone(route_decision(taps[0],later,observation,[],[])[0])
        back = next(b for b in self.nav.data['nodes'][sid]['branches'].values() if b['kind']=='back')
        self.assertEqual(route_decision(back,later,observation,[],[])[0][0]['kind'],'back')

    def test_fast_changing_counter_screens_backtrack_after_two_unsent_stale_attempts(self):
        for index in [1,2]:
            capture = self.capture('tick'+str(index),str(index))
            sid = self.nav.observe(capture,{'name':'Running','private':False},
                [self.branch(),dict(self.branch(),kind='back',priority=9)])
            branch,_ = self.nav.choose(sid)
            intent=str(index)
            self.nav.begin(sid,branch,intent)
            self.nav.result(sid,branch,{'id':f'AC{index:04}','intent_id':intent,'status':'blocked',
                'reason':'Stale UI structure; capture again','input_sent':False})
        fresh = self.capture('tick3','3')
        sid = self.nav.observe(fresh,{'name':'Running','private':False},
            [self.branch(),dict(self.branch(),kind='back',priority=9)])
        self.assertEqual(self.nav.choose(sid)[0]['kind'],'back')
        self.assertTrue(any('Dynamic UI' in b.get('reason','') for b in self.nav.data['nodes'][sid]['branches'].values()))
        self.nav.clear_dynamic_blocks()
        self.assertEqual(self.nav.choose(sid)[0]['kind'],'tap')

    def test_transient_dump_failure_retries_once_and_never_requeues_sent_input(self):
        capture=self.capture('home','1');sid=self.observe(capture,[self.branch()])
        branch=next(iter(self.nav.data['nodes'][sid]['branches'].values()))
        branch.update(status='blocked',input_sent=False,reason='Command failed (137): uiautomator')
        self.observe(capture,[self.branch()])
        self.assertEqual(next(iter(self.nav.data['nodes'][sid]['branches'].values()))['status'],'pending')
        branch=next(iter(self.nav.data['nodes'][sid]['branches'].values()))
        branch.update(status='blocked',input_sent=False,reason='Command failed (137): uiautomator')
        self.observe(capture,[self.branch()])
        self.assertIsNone(self.nav.choose(sid)[0])
        branch['input_sent']=True
        self.nav.clear_dynamic_blocks()
        self.assertEqual(branch['status'],'blocked')

    def test_dynamic_return_cycle_stops_only_after_repeated_edges_with_no_new_branch(self):
        captures=[self.capture('run',str(i)) if i%2 else self.capture('confirm',str(i)) for i in range(1,8)]
        for c in captures:
            c['activity']='Player' if c['content_signature']=='run' else 'Exit'
            sid=self.observe(c,[dict(self.branch(),kind='back',status='blocked')])
        for a,b in zip(captures,captures[1:]):
            self.nav.data['edges'].append({'source':state_id(a),'target':state_id(b),'to_capture':b['id']})
        self.assertFalse(self.nav.trapped_in_dynamic_cycle(captures[-1]))
        self.nav.data['unstable_families']=[self.nav.data['nodes'][state_id(captures[0])]['interaction_family']]
        self.assertTrue(self.nav.trapped_in_dynamic_cycle(captures[-1]))
        self.nav.data['nodes'][state_id(captures[1])]['interaction_family']='different-controls-on-each-rest'
        self.assertTrue(self.nav.trapped_in_dynamic_cycle(captures[-1]))
        self.assertFalse(self.nav.trapped_in_dynamic_cycle(dict(captures[-1],id='fresh-unreviewed')))
        self.nav.data['nodes'][state_id(captures[-1])]['branches']['new']=self.branch()
        self.assertFalse(self.nav.trapped_in_dynamic_cycle(captures[-1]))


if __name__ == "__main__":
    unittest.main()
