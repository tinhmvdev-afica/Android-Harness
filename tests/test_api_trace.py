import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ach.api_trace import Trace, resource_urls


def code(rows, registers=6, static=True):
    return {'registers':registers,'static':static,'code':[
        (pc,op,regs,value,op.startswith(('const','move','new-instance','sget')))
        for pc,(op,regs,value) in enumerate(rows)]}


class ApiTraceTests(unittest.TestCase):
    def test_map_argument_follows_wrapper_without_keys_from_another_map(self):
        send='Ldemo/Weather;->search(Ljava/util/Map;)V'
        wrapper='Ldemo/Load;->forward(Ljava/util/Map;)V'
        caller='Ldemo/Screen;->refresh()V'
        put='Ljava/util/HashMap;->put(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;'
        bodies={
            wrapper:code([('invoke-interface',[0,1],send),('return-void',[],'')],2),
            caller:code([('new-instance',[0],'Ljava/util/HashMap;'),
                         ('new-instance',[1],'Ljava/util/HashMap;'),
                         ('const-string',[2],'telemetry_only'),('const-string',[3],'private-value'),
                         ('invoke-virtual',[1,2,3],put),('const-string',[2],'region'),
                         ('move-object',[4,0],''),('invoke-virtual',[4,2,3],put),
                         ('invoke-static',[0],wrapper),('return-void',[],'')])}
        refs={send:[{'method':wrapper,'pc':0}],wrapper:[{'method':caller,'pc':8}]}
        t=Trace(lambda op,p: refs.get(p['key'],[]) if op=='callers' else bodies.get(p['key'],{}))
        keys,sites=t.parameters(send)
        self.assertEqual(keys,['region'])
        self.assertIn((caller,7),sites)

    def test_builder_identity_and_configuration_getter(self):
        service='Ldemo/Search;'
        factory='Ldemo/Module;->service()Ljava/lang/Object;'
        config='Ldemo/Settings;->origin()Ljava/lang/String;'
        builder='Lretrofit2/Retrofit$Builder;'
        setter=builder+'->baseUrl(Ljava/lang/String;)Lretrofit2/Retrofit$Builder;'
        build=builder+'->build()Lretrofit2/Retrofit;'
        create='Lretrofit2/Retrofit;->create(Ljava/lang/Class;)Ljava/lang/Object;'
        field='Ldemo/BuildConfig;->ORIGIN:Ljava/lang/String;'
        bodies={factory:code([
            ('new-instance',[0],builder),('new-instance',[1],builder),
            ('const-string',[2],'https://ads.example.test'),
            ('invoke-virtual',[1,2],setter),('invoke-static',[],config),('move-result-object',[2],''),
            ('invoke-virtual',[0,2],setter),('invoke-virtual',[0],build),('move-result-object',[0],''),
            ('const-class',[2],service),('invoke-virtual',[0,2],create),('return-void',[],'')]),
            config:code([('sget-object',[0],field),('return-object',[0],'')])}
        def rpc(op,p):
            if op=='factories': return [{'method':factory,'pc':9}]
            if op=='field': return 'https://catalog.example.test/v2/'
            return bodies.get(p['key'],{})
        self.assertEqual(Trace(rpc).hosts(service)[::2],(['https://catalog.example.test/v2/'],False))
        # A known default and a runtime-only alternative must not become one confirmed host.
        bodies[config]=code([('if-eqz',[1],3),('sget-object',[0],field),('return-object',[0],''),
                             ('invoke-static',[],'Ldemo/Runtime;->fromServer()Ljava/lang/String;'),
                             ('move-result-object',[0],''),('return-object',[0],'')])
        self.assertEqual(Trace(rpc).hosts(service)[::2],(['https://catalog.example.test/v2/'],True))

    def test_resource_url_preserves_configuration_variants(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            files={'res/values/public.xml':'<public type="string" name="origin" id="0x7f000123"/>',
                   'res/values/strings.xml':'<string name="origin">https://example.test/api</string>',
                   'res/values-fr/strings.xml':'<string name="origin">https://fr.example.test/api</string>'}
            for name,xml in files.items():
                p=root/name;p.parent.mkdir(exist_ok=True,parents=True)
                p.write_text('<resources>'+xml+'</resources>',encoding='utf-8')
            lookup=resource_urls(root,{'decoded':[{'member':n,'path':n} for n in files]})
            self.assertEqual(lookup(0x7f000123),{'https://example.test/api','https://fr.example.test/api'})
            self.assertFalse(lookup(0x7f000124))
