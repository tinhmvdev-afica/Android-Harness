"""Bounded, read-only Retrofit call-site tracing against the same APK as REA."""
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import os
import re
import uuid
import xml.etree.ElementTree as ET

from .rea_session import json_session


MAP = {'Ljava/util/Map;', 'Ljava/util/HashMap;', 'Ljava/util/LinkedHashMap;'}
STRING = 'Ljava/lang/String;'
PAIR = 'Lkotlin/Pair;'
CLASS = 'Ljava/lang/Class;'
SWITCH = {'packed-switch', 'sparse-switch'}


def params(method):
    return re.findall(r'\[*(?:L[^;]+;|[ZBSCIJFD])', method.partition('(')[2].partition(')')[0])


def arg_registers(method, static):
    indexes = []
    offset = 0 if static else 1
    for t in params(method):
        indexes.append(offset)
        offset += 2 if t in ('D', 'J') else 1
    return indexes, offset


def owner(method):
    return method.partition('->')[0]


def classname(descriptor):
    return descriptor[1:-1].replace('/', '.')


def clinit(field):
    return owner(field) + '-><clinit>()V'


class Body:
    def __init__(self, method, raw):
        self.method = method
        self.code = {pc: (op, regs, value, writes) for pc, op, regs, value, writes in raw.get('code', [])}
        self.pred = defaultdict(set)
        self.succ = defaultdict(set)
        self.producer = {}
        self.cases = {}
        offsets = list(self.code)
        self.entry = offsets[0] if offsets else None
        for pc, following in zip(offsets, offsets[1:]):
            op, regs, value, _ = self.code[pc]
            if op.startswith('goto'):
                self.succ[pc].add(value)
            elif op in SWITCH:
                payload = self.code.get(value)
                if payload:
                    self.cases[pc] = {int(k): pc+rel for k, rel in payload[2].items()}
                    self.succ[pc].update(self.cases[pc].values())
                self.succ[pc].add(following)
            elif not op.startswith(('return', 'throw')) and not op.endswith('-payload'):
                self.succ[pc].add(following)
                if op.startswith('if-'):
                    self.succ[pc].add(value)
            for target in self.succ[pc]:
                self.pred[target].add(pc)
            if self.code[following][0].startswith('move-result'):
                self.producer[following] = pc
        offsets, words = arg_registers(method, raw.get('static', False))
        first = raw.get('registers', 0) - words
        self.arguments = {first + offset: i for i, offset in enumerate(offsets)}
        self.receiver = None if raw.get('static', False) else first

    def reachable(self, start):
        todo, seen = [start], set()
        while todo:
            pc = todo.pop()
            if pc not in seen and pc in self.code:
                seen.add(pc)
                todo.extend(self.succ[pc] - seen)
        return seen

    def origins(self, pc, reg):
        """Reaching definitions on normal paths, tracking aliases across move/check-cast."""
        todo, seen, found = [(pc,reg)], set(), set()
        while todo:
            site, register = todo.pop()
            if (site,register) in seen:
                continue
            if len(seen) >= 5000:
                return set()
            seen.add((site,register))
            if site == self.entry:
                found.add((-1,register))
            for before in self.pred[site]:
                op, regs, val, writes = self.code[before]
                if writes and regs[0] == register and op != 'check-cast':
                    if op.startswith('move') and len(regs) == 2:
                        todo.append((before,regs[1]))
                    else:
                        found.add((self.producer.get(before,before),register))
                else:
                    todo.append((before,register))
        return {i if i >= 0 else -2-r for i,r in found}

    def unique(self, pc, reg):
        values = self.origins(pc,reg)
        return next(iter(values)) if len(values)==1 else None

    def uses(self, source, before, predicate):
        # Require both receiver identity and a path from this use to the consumer.
        for pc,(op,regs,val,_) in self.code.items():
            if regs and predicate(op,val) and self.unique(pc,regs[0]) == source and before in self.reachable(pc):
                yield pc, regs, val


def public_key(key):
    return isinstance(key,str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,79}',key) is not None


class Trace:
    def __init__(self, rpc, resource_url=None):
        self.get = lru_cache(maxsize=512)(lambda op,key: rpc(op,{'key':key}))
        self.body = lru_cache(maxsize=128)(lambda m: Body(m,self.get('body',m)))
        self.resource_url = resource_url

    def literal(self, b, pc, reg):
        pos = b.unique(pc,reg)
        if pos is not None and pos >= 0:
            op,_,v,_ = b.code[pos]
            if op.startswith('const-string') or (op.startswith('const') and isinstance(v,int)):
                return v
            if op.startswith('sget') and v.endswith(':'+STRING):
                return self.get('field',v) or None
        return None

    def parameters(self, method):
        keys, sites, visited = set(), set(), set()
        def key(b, pc, reg):
            name = self.literal(b,pc,reg)
            if public_key(name):
                keys.add(name)
                sites.add((b.method,pc))

        def pair(b, pc, reg):
            for origin in b.origins(pc,reg):
                if origin < 0:
                    continue
                op,rr,v,_ = b.code[origin]
                if op.startswith('invoke-static') and v.endswith(')'+PAIR) and len(rr)==2:
                    key(b,origin,rr[0])
                if op=='new-instance' and v==PAIR:
                    for at,args,_ in b.uses(origin,pc,lambda op,v: op.startswith('invoke-direct') and v.startswith(PAIR+'-><init>(')):
                        key(b,at,args[1])

        def collect(b, pc, reg, depth, bindings=None):
            context=(b.method,pc,reg,tuple((i,v[0].method,v[1]) for i,v in (bindings or {}).items()))
            if depth>4 or len(visited)>=100 or context in visited:
                return
            visited.add(context)
            for origin in b.origins(pc,reg):
                for at,rr,_ in b.uses(origin,pc,lambda op,v: op.startswith('invoke-') and '->put(Ljava/lang/Object;Ljava/lang/Object;)' in v and owner(v) in MAP):
                    key(b,at,rr[1])
                if origin<0:
                    arg = b.arguments.get(-2-origin)
                    if bindings is not None and arg in bindings:
                        caller,at,register,parent=bindings[arg]
                        collect(caller,at,register,depth+1,parent)
                    elif arg is not None and bindings is None:
                        from_callers(b.method,arg,depth+1)
                    continue
                op,rr,v,_ = b.code[origin]
                if (op=='iget-object' and owner(v)==owner(b.method) and b.receiver is not None
                        and b.unique(origin,rr[1])==-2-b.receiver):
                    for site in self.get('captures',v)[:8]:
                        ctor=self.body(site['method']); at=site['pc']
                        if at not in ctor.code or ctor.receiver is None: continue
                        args=ctor.code[at][1]
                        if ctor.unique(at,args[1])==-2-ctor.receiver:
                            pos=ctor.unique(at,args[0])
                            idx=ctor.arguments.get(-2-pos) if pos is not None else None
                            if idx is not None and params(ctor.method)[idx] in MAP:
                                sites.add((ctor.method,at))
                                from_callers(ctor.method,idx,depth+1)
                if not op.startswith('invoke-'):
                    continue
                if '[Lkotlin/Pair;)' in v and rr:
                    arr = b.unique(origin,rr[-1])
                    if arr is not None and arr>=0:
                        make,elements,kind,_ = b.code[arr]
                        if make.startswith('filled-new-array') and kind=='[Lkotlin/Pair;':
                            for element in elements: pair(b,arr,element)
                        elif make=='new-array' and kind=='[Lkotlin/Pair;':
                            for at,(operation,args,_,_) in b.code.items():
                                if operation=='aput-object' and b.unique(at,args[1])==arr and origin in b.reachable(at):
                                    pair(b,at,args[0])
                elif params(v)==[PAIR] and v.split(')')[-1] in MAP:
                    pair(b,origin,rr[-1])
                elif v.startswith('Ljava/util/Map;->of('):
                    for arg in rr[::2]:
                        key(b,origin,arg)
                elif depth<4 and v.split(')')[-1] in MAP and not v.startswith(('Ljava/', 'Lkotlin/')):
                    callee=self.body(v)
                    words,_=arg_registers(v,op.startswith('invoke-static'))
                    args_from={i:(b,origin,rr[w],bindings) for i,w in enumerate(words)}
                    for at,(operation,args,_,_) in callee.code.items():
                        if operation=='return-object':
                            collect(callee,at,args[0],depth+1,args_from)

        def from_callers(target, arg, depth):
            if depth>4: return
            for site in self.get('callers',target)[:32]:
                b=self.body(site['method']); pc=site['pc']
                if pc not in b.code: continue
                op,rr,_,_=b.code[pc]
                idx=arg_registers(target,op.startswith('invoke-static'))[0][arg]
                if idx<len(rr):
                    sites.add((b.method,pc))
                    collect(b,pc,rr[idx],depth)
        for i,t in enumerate(params(method)):
            if t in MAP: from_callers(method,i,0)
        return sorted(keys),sites

    def switch_entry(self, b, enum, discriminator, sites):
        """Resolve Kotlin enum switch tables and R8 constructor discriminators by field identity."""
        for pc,cases in b.cases.items():
            if pc not in b.reachable(b.entry): continue
            src=b.unique(pc,b.code[pc][1][0])
            if src is None or src<0: continue
            op,rr,field,_=b.code[src]
            if op=='iget' and discriminator and b.receiver is not None and field==discriminator[0] and b.unique(src,rr[1])==-2-b.receiver:
                return cases.get(discriminator[1],next((n for n in sorted(b.succ[pc]) if n not in cases.values()),None))
            if op!='aget' or not enum: continue
            table=b.unique(src,rr[1]); ordinal=b.unique(src,rr[2])
            if table is None or ordinal is None or min(table,ordinal)<0: continue
            read,_,array,_=b.code[table]
            call,regs,target,_=b.code[ordinal]
            if read!='sget-object' or not call.startswith('invoke-') or '->ordinal()I' not in target: continue
            arg=b.unique(ordinal,regs[0])
            if arg is None or b.arguments.get(-2-arg)!=enum[0]: continue
            init=self.body(clinit(array))
            stores=[(at,rs) for at,(o,rs,f,_) in init.code.items() if o=='sput-object' and f==array]
            keys=set()
            for at,rs in stores:
                alloc=init.unique(at,rs[0])
                for w,(o,registers,_,_) in init.code.items():
                    if o!='aput' or alloc is None or init.unique(w,registers[1])!=alloc: continue
                    pos=init.unique(w,registers[2])
                    if pos is None or pos<0: continue
                    call,rs2,f,_=init.code[pos]
                    if not call.startswith('invoke-') or '->ordinal()I' not in f: continue
                    origin=init.unique(pos,rs2[0])
                    if origin is not None and origin>=0 and init.code[origin][2]==enum[1]:
                        keys.add(self.literal(init,w,registers[0]));sites.add((init.method,w))
            if len(keys)==1: return cases.get(keys.pop())
        return None

    def hosts(self, service):
        from .data_model import clean_url
        sites=set()
        def string(b, pc, reg, env, depth):
            if depth>7: return {None}
            pos=b.unique(pc,reg)
            if pos is None: return {None}
            if pos<0:
                binding=env.get(b.arguments.get(-2-pos))
                return string(*binding,depth+1) if binding else {None}
            op,rr,v,_=b.code[pos]
            literal=self.literal(b,pc,reg)
            if isinstance(literal,str) and clean_url(literal):
                sites.add((b.method,pos))
                return {clean_url(literal)}
            if op=='sget-object':
                init=self.body(clinit(v))
                return set().union(*(string(init,at,args[0],{},depth+1) for at,(k,args,f,_) in init.code.items() if k=='sput-object' and f==v)) or {None}
            if not op.startswith('invoke-') or not v.endswith(')'+STRING): return {None}
            if self.resource_url and v.startswith('Landroid/') and '->getString(I)' in v:
                rid=self.literal(b,pos,rr[-1])
                sites.add((b.method,pos))
                return self.resource_url(rid) or {None}
            words,_=arg_registers(v,op.startswith('invoke-static'))
            bind={i:(b,pos,rr[word],env) for i,word in enumerate(words)}
            enum=None
            for i,word in enumerate(words):
                src=b.unique(pos,rr[word])
                if src is not None and src>=0 and b.code[src][0]=='sget-object':
                    enum=(i,b.code[src][2])
            targets=[v]
            if not self.body(v).code:
                receiver=b.unique(pos,rr[0]) if rr else None
                casts={typ for at,(k,r,typ,_) in b.code.items() if k=='check-cast' and receiver is not None
                       and b.unique(at,r[0])==receiver and pos in b.reachable(at)}
                selector=(next(iter(casts))+v[len(owner(v)):] if len(casts)==1 else v)
                targets=self.get('impl',selector)
            if len(targets)!=1: return {None}
            target=self.body(targets[0])
            start=self.switch_entry(target,enum,None,sites) if enum else None
            if enum and target.cases and start is None: return {None}
            outputs=set()
            for at in target.reachable(start if start is not None else target.entry):
                k,r,_,_=target.code[at]
                if k=='return-object':
                    outputs.update(string(target,at,r[0],bind,depth+1))
            if outputs: sites.add((b.method,pos))
            return outputs or {None}

        def base_setter(target):
            if not target.startswith('Lretrofit2/') or params(target)!=[STRING]: return False
            return '->baseUrl(' in target or any(op.startswith('const-string') and isinstance(v,str) and 'baseurl' in v.lower()
                                                for op,_,v,_ in self.body(target).code.values())

        def client(b, pc, reg, env, depth):
            if depth>8: return {None}
            pos=b.unique(pc,reg)
            if pos is None: return {None}
            if pos<0:
                arg=env.get(b.arguments.get(-2-pos))
                return client(*arg,depth+1) if arg else {None}
            op,rr,v,_=b.code[pos]
            sites.add((b.method,pos))
            if op=='sget-object':
                init=self.body(clinit(v))
                return set().union(*(client(init,at,r[0],{},depth+1) for at,(k,r,f,_) in init.code.items() if k=='sput-object' and f==v)) or {None}
            if not op.startswith('invoke-'): return {None}
            if '->getValue()Ljava/lang/Object;' in v:
                return client(b,pos,rr[0],env,depth+1)
            if params(v)==['Lkotlin/jvm/functions/Function0;']:
                alloc=b.unique(pos,rr[-1])
                if alloc is None or alloc<0 or b.code[alloc][0]!='new-instance': return {None}
                typ=b.code[alloc][2]
                factory=self.body(typ+'->invoke()Ljava/lang/Object;')
                begin=factory.entry
                if factory.cases:
                    begin=None
                    for ct,args,ctor in b.uses(alloc,pos,lambda o,f:o.startswith('invoke-direct') and '-><init>(' in f):
                        init=self.body(ctor)
                        for at,(k,rs,field,_) in init.code.items():
                            if k!='iput' or init.unique(at,rs[1])!=-2-init.receiver: continue
                            arg=init.unique(at,rs[0])
                            idx=init.arguments.get(-2-arg) if arg is not None else None
                            if idx is not None and params(ctor)[idx]=='I':
                                val=self.literal(b,ct,args[arg_registers(ctor,False)[0][idx]])
                                if val is not None:
                                    sites.add((init.method,at))
                                    begin=self.switch_entry(factory,None,(field,val),sites)
                return result_clients(factory,begin,{},depth+1)
            if v.startswith('Lretrofit2/') and not params(v) and rr:
                builder=b.unique(pos,rr[0])
                if builder is None: return {None}
                if builder>=0 and base_setter(str(b.code[builder][2])):
                    return string(b,builder,b.code[builder][1][1],env,0)
                urls=set()
                for at,args,f in b.uses(builder,pos,lambda o,f:o.startswith('invoke-') and base_setter(f)):
                    sites.add((b.method,at)); urls.update(string(b,at,args[1],env,0))
                return urls or {None}
            target=self.body(v)
            words,_=arg_registers(v,op.startswith('invoke-static'))
            bindings={i:(b,pos,rr[w],env) for i,w in enumerate(words)}
            return result_clients(target,target.entry,bindings,depth+1)

        def result_clients(b, start, env, depth):
            return set().union(*(client(b,pc,b.code[pc][1][0],env,depth) for pc in b.reachable(start) if b.code[pc][0]=='return-object')) or {None}

        urls=set()
        factories=self.get('factories',service)
        if len(factories)>16: urls.add(None)
        for site in factories[:16]:
            b=self.body(site['method']); literal=site['pc']
            for pc,(op,rr,v,_) in b.code.items():
                if not op.startswith('invoke-') or CLASS not in params(v): continue
                words,_=arg_registers(v,op.startswith('invoke-static'))
                ix=params(v).index(CLASS)
                if b.unique(pc,rr[words[ix]])!=literal: continue
                if v.startswith('Lretrofit2/') and params(v)==[CLASS] and not op.startswith('invoke-static'):
                    sites.add((b.method,pc));urls.update(client(b,pc,rr[0],{},0))
                elif STRING in params(v):
                    wrap=self.body(v)
                    bindings={i:(b,pc,rr[w],{}) for i,w in enumerate(words)}
                    # Verify the wrapper creates this particular service on the configured builder.
                    matched=False
                    for at,(k,args,f,_) in wrap.code.items():
                        if not k.startswith('invoke-') or not f.startswith('Lretrofit2/') or params(f)!=[CLASS]: continue
                        which=wrap.unique(at,args[-1])
                        if which is not None and wrap.arguments.get(-2-which)==ix:
                            sites.update({(wrap.method,at),(b.method,pc)})
                            urls.update(client(wrap,at,args[0],bindings,0))
                            matched=True
                    if not matched: urls.add(None)
        return sorted(urls-{None}),sites,None in urls


def resource_urls(root, catalog):
    from .data_model import clean_url
    from .engine import inside
    @lru_cache(maxsize=1)
    def index():
        names,values={},defaultdict(set)
        for entry in catalog.get('decoded',[]):
            member=entry['member']
            if not re.fullmatch(r'res/values(?:-[\w-]+)?/(public|strings)\.xml',member): continue
            if entry.get('bytes',0)>8*1024*1024: continue
            try:
                elements=ET.parse(inside(root,entry['path'])).getroot()
            except ET.ParseError:
                continue
            for element in elements:
                name=element.get('name')
                if element.tag=='public' and element.get('type')=='string':
                    rid=element.get('id','')
                    if re.fullmatch(r'0x[0-9a-fA-F]{1,8}',rid): names[int(rid,16)]=name
                elif element.tag=='string' and name:
                    values[name].add(clean_url((element.text or '').strip()))
        return names,values
    def lookup(rid):
        names,values=index()
        return values.get(names.get(rid),set())
    return lookup


def analyze_apis(root, config, roots, query, limits, catalog):
    from .data_model import clean_url, owned
    rea=config['rea']
    java=Path(rea['java'])/'bin'/('java.exe' if os.name=='nt' else 'java')
    cmd=[str(java),'-Xmx1536m','-cp',rea['jadx'],str(Path(__file__).with_name('ApiDex.java')),
         str(root/'reference/original.apk')]
    with json_session(cmd,root/'logs'/('api-dex-'+uuid.uuid4().hex)) as rpc:
        trace=Trace(rpc,resource_urls(root,catalog))
        routes=rpc('routes',{})
        def app(m): return owned(classname(owner(m)),roots)
        selected=[r for r in routes if app(r['method']) or any(app(x['method']) for x in trace.get('callers',r['method']))]
        selected.sort(key=lambda r:(not app(r['method']),r['method']))
        hosts={}
        result=[]
        remaining=160
        def inspect(op, **args):
            nonlocal remaining
            if remaining<=0: return {}
            remaining-=1
            return query(op,'api_trace',**args)
        @lru_cache(maxsize=None)
        def declaration(name):
            return inspect('class',class_name=name)
        @lru_cache(maxsize=None)
        def witness(method):
            name=classname(owner(method))
            short,_,desc=method.split('->')[1].partition('(')
            if not re.fullmatch(r'[A-Za-z_$][\w.$]*',name,re.ASCII) or not re.fullmatch(r'[A-Za-z_$][\w$]*|<init>|<clinit>',short,re.ASCII):
                return None
            c=declaration(name)
            if c.get('status')!='ok': return None
            methods=c['evidence']['normalized_result'].get('methods',[])
            m=next((m for m in methods if m['name']==short and m.get('dex_descriptor')=='('+desc),None)
            if not m: return None
            record=inspect('method',class_name=name,method_name=short,overload_index=m['overload_index'])
            if record.get('status')=='ok' and (record['evidence']['normalized_result'].get('source') or {}).get('text'):
                return record['id']
            return None
        for r in selected[:64]:
            method=r['method']; service=owner(method); name=classname(service)
            if not re.fullmatch(r'[A-Za-z_$][\w.$]*',name,re.ASCII): continue
            path=r['path'].split('?',1)[0].split('#',1)[0]
            absolute=path.startswith(('https://','http://'))
            if absolute:
                path=clean_url(path)
            elif not re.fullmatch(r'[\w{}./%~-]{1,300}',path) or path.startswith('//'):
                continue
            else:
                path='/'.join('{redacted}' if re.fullmatch(r'[A-Za-z0-9_-]{32,}',p) else p for p in path.split('/'))
            if not path: continue
            if absolute:
                from urllib.parse import urlsplit
                url=urlsplit(path)
                origins,host_sites,unresolved=[url.scheme+'://'+url.netloc],set(),False
            else:
                if service not in hosts: hosts[service]=trace.hosts(service)
                origins,host_sites,unresolved=hosts[service]
            keys,map_sites=trace.parameters(method)
            keys=sorted(set(keys)|{k for k in r['named'].values() if public_key(k)})
            rec=declaration(name)
            ids={rec['id']} if rec.get('status')=='ok' else set()
            proof=[]
            for group,sites in [('base_url',host_sites),('parameters',map_sites)]:
                for site,pc in sorted(sites)[:40]:
                    eid=witness(site)
                    proof.append({'for':group,'dex_method':site,'code_unit':pc,**({'evidence_id':eid} if eid else {})})
                    if eid: ids.add(eid)
            result.append({'class_name':name,'method':method.split('->')[1].split('(')[0],
                           'dex_descriptor':'('+method.split('(',1)[1], 'kind':'traced_api','http_method':r['verb'],
                           'url':path,'base_url':origins[0] if len(origins)==1 and not unresolved else None,'base_url_candidates':origins,
                           'parameter_keys':keys,'evidence_ids':sorted(ids),'dex_sites':proof,'runtime':'not_called'})
        limits.append(f'API tracing: {len(result)}/{len(selected)} selected Retrofit declarations in base APK. '
                      'Keys are statically observed names, not a complete server schema. Missing or ambiguous hosts, '
                      'dynamic Map keys, reflection, and runtime-only configuration remain unresolved.')
        if not remaining: limits.append('API trace REA citation budget reached. DEX-only sites are labeled by method and code offset.')
        return result
