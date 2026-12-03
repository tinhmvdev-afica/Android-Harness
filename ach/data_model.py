"""Read-only data contracts from REA declarations/bodies; no app or endpoint execution."""
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit, urlunsplit
import uuid

from .assets import CATALOG, validate_catalog
from .engine import HarnessError, digest, inside
from .integrations import documentation_input, evidence_apk_sha, write_json_atomic
from .rea_session import rea_session

OUTPUT = 'analysis/data-model.json'
REPORT = 'reports/data-model.md'
WORK = 'analysis/data-model-work.json'
VERSION = 1
QUOTAS = {'entities':18, 'local_storage':24, 'remote':32}
PATTERNS = {'entities':r'Model|Entity|DTO|Dto|Bean|Request|Response|Resp|Profile',
            'local_storage':r'Database|Dao|DAO|Room|SQLite|Preferences|Prefs|DataStore|Repository|Storage|\.db\.|\.database\.',
            'remote':r'Retrofit|OkHttp|Api|API|Client|Remote|Network|\.network\.|\.remote\.|\.api\.'}
SDK = ('android.', 'androidx.', 'java.', 'javax.', 'kotlin.', 'kotlinx.', 'com.google.',
       'com.facebook.', 'com.applovin.', 'com.adjust.', 'com.ironsource.', 'com.unity3d.',
       'com.bytedance.', 'com.mbridge.', 'com.inmobi.', 'com.vungle.', 'com.fyber.')


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def verify(root, items):
    for item in items:
        if digest(inside(root,item['path'])) != item['sha256']:
            raise HarnessError('Data model evidence changed: '+item['path'])


def prefixes(package):
    result={package['facts']['package_name']+'.'}
    for item in package['components']:
        if 'android.intent.action.MAIN' not in item.get('actions',[]):
            continue
        name=item.get('name','')
        if not name.startswith(SDK):
            parts=name.split('.')
            if len(parts)>2:
                result.add('.'.join(parts[:min(3,len(parts)-1)])+'.')
    return sorted(result)


def owned(name, roots):
    return not name.startswith(SDK) and any(name.startswith(p) for p in roots)


def root_class(name):
    return bool(re.fullmatch(r'(?:defpackage\.)?[A-Za-z_$][\w$]*', name))


def candidates_for(names, group):
    names=[n for n in names if re.search(PATTERNS[group],n if group!='entities' else n.rsplit('.',1)[-1])
        and not re.search(r'ViewModel|Activity|Fragment|Adapter|Binding',n.rsplit('.',1)[-1])]
    return sorted(names,key=lambda n:(bool(re.search(r'AdReq|AdRequest|AdUnit|Analytics|Advertising',n)),
        not bool(re.search(r'(Database|Db)_Impl$',n)) if group=='local_storage' else False,n))


def select_classes(names, group):
    if group=='entities':return names[:14]
    if group=='local_storage':return names[:6]
    # Include both API declarations and their client/network implementation namespaces.
    buckets={}
    for name in names:
        if re.search(r'Model|Response|Resp|Entity',name.rsplit('.',1)[-1]):continue
        buckets.setdefault(name.rsplit('.',1)[0],[]).append(name)
    result=[]
    while len(result)<16 and any(buckets.values()):
        for values in buckets.values():
            if values and len(result)<16:result.append(values.pop(0))
    return result


def method_priority(method):
    name=method['name']
    if re.search(r'createOpen|createAllTables|onCreate|onUpgrade',name):return (0,name)
    if re.search(r'AutoMigration|TypeConverter|InvalidationTracker|handleException|^create$|^invoke2?$',name):return (4,name)
    if name in {'<init>','<clinit>'}:return (3,name)
    return (1,name)


def references_factory(ref, factory):
    caller = factory['request']
    selector = ref.get('source_selector')
    if selector is not None:
        return all(selector.get(k) == caller[k] for k in ('class_name', 'method_name', 'overload_index'))
    if (ref.get('kind'), ref.get('containing_class'), ref.get('name')) != ('method', caller['class_name'], caller['method_name']):
        return False
    # Internal REA xrefs can omit the selector but still identify the caller in the DEX invoke site.
    info = factory['evidence']['normalized_result']
    descriptor = info.get('method', {}).get('dex_descriptor')
    if descriptor and ref.get('direct_invokes'):
        method_id = caller['class_name'] + '.' + caller['method_name'] + descriptor
        return any(site.get('source_raw_method_id') == method_id for site in ref['direct_invokes'])
    return info.get('overload_count') == 1 and caller['overload_index'] == 0


def room_delegate(query, factory, names, roots, remaining):
    factory_info = factory['evidence']['normalized_result']
    source = (factory_info.get('source') or {}).get('text', '')
    integer = r'-?(?:0[xX][\da-fA-F]+|\d+)'
    match = re.search(rf'\breturn\s+new\s+([\w.$]+)\s*\(\s*(this|this\s*,\s*{integer}|{integer}\s*,\s*this)\s*\)\s*;', source)
    if not match or remaining < 2:
        return []
    owner = factory['request']['class_name']
    token = match[1]
    sibling = owner.rpartition('.')[0] + '.' + token
    name = sibling if '.' not in token and sibling in names else token
    if not (owned(name, roots) or root_class(name)):
        return []
    records = [query('class', 'local_storage', class_name=name)]
    if records[0]['status'] != 'ok' and '.' not in name and remaining >= 3:
        records.append(query('class', 'local_storage', class_name='defpackage.' + name))
    declaration = records[-1]
    if declaration['status'] != 'ok':
        return records
    info = declaration['evidence']['normalized_result']
    methods = info.get('methods', [])
    delegate_name = info.get('class_name', name)
    citations = [factory['id'], declaration['id']]
    owner_type = 'L' + owner.replace('.', '/') + ';'
    constructors = [m for m in methods if m['name']=='<init>']
    exact = match[2] == 'this' and any(m.get('dex_descriptor') == f'({owner_type})V' for m in constructors)
    if not owned(name, roots) and not exact:
        # A widened parameter alone does not link a shared R8 delegate to this database.
        for ctor in constructors:
            if len(records) + 1 >= remaining:
                return records
            if not re.fullmatch(r'\((?:L[^;]+;I?|IL[^;]+;)\)V', ctor.get('dex_descriptor','')):
                continue
            refs = query('references', 'local_storage', class_name=delegate_name,
                         method_name='<init>', overload_index=ctor['overload_index'])
            records.append(refs)
            if refs['status']=='ok' and any(references_factory(ref, factory) for ref in refs['evidence']['normalized_result'].get('references', [])):
                citations.append(refs['id'])
                break
        else:
            return records
    targets = [m for m in methods if m['name']=='createAllTables']
    if not targets:
        # R8 can rename the Room callbacks and merge delegates shared with libraries.
        targets = [m for m in methods if m['name']!='<init>' and re.fullmatch(r'\(L[^;]+;\)V', m.get('dex_descriptor',''))]
    for target in targets[:min(4, remaining-len(records))]:
        body = query('method', 'local_storage', class_name=delegate_name,
                     method_name=target['name'], overload_index=target['overload_index'])
        records.append(dict(body, delegate_evidence=citations))
    return records


def packaged_data(catalog):
    result=[]
    for item in catalog['entries']:
        name=item['member']
        if not (name.startswith('assets/') or name.startswith('res/raw')):
            continue
        suffix=PurePosixPath(name).suffix.lower()
        if item['kind'] not in {'json','sqlite','csv','opaque_data'} and suffix not in {'.pb','.proto','.protobuf'}:
            continue
        result.append({k:item[k] for k in ('id','apk','member','kind','status')})
        result[-1].update(extension=suffix,structure=item.get('inspection',{}),
                          scope='Packaged file/structure only; runtime use and ownership unverified')
    return result


def clean_url(value):
    try:
        parts=urlsplit(value)
        if parts.scheme not in {'http','https'} or not parts.hostname:return None
        host=('['+parts.hostname+']' if ':' in parts.hostname else parts.hostname) + (':'+str(parts.port) if parts.port else '')
    except ValueError:
        return None
    path='/'.join('{redacted}' if re.fullmatch(r'[A-Za-z0-9_-]{32,}',x) else x for x in parts.path.split('/'))
    return urlunsplit((parts.scheme,host,path,'',''))


def facts(records, roots):
    entities, storage, remote, contracts, assets_used = [], [], [], [], []
    field_types={r['request']['class_name']:' '.join(f['reported_type'] for f in r['evidence']['normalized_result'].get('fields',[]))
        for r in records if r['status']=='ok' and r['request']['operation']=='class'}
    for record in {r['id']: r for r in records}.values():
        if record['status'] != 'ok':
            continue
        request=record['request']; value=record['evidence']['normalized_result']; eid=record['id']
        name=request['class_name']
        if request['operation']=='class' and record['phase']=='remote':
            for method in value.get('methods',[]):
                signature=method.get('reported_signature','')
                if not method.get('is_constructor') and re.search(r'BaseResponse|Request|Response|retrofit|okhttp',signature,re.I) and not re.search(r'AdReq|AdUnit',signature):
                    contracts.append({'class_name':name,'method':method['name'],'signature':signature,'dex_descriptor':method.get('dex_descriptor'),
                        'http_method':'unknown','endpoint':'unknown','evidence_ids':[eid],
                        'scope':'Declared type contract only; HTTP annotation/body and runtime call not verified'})
        if request['operation']=='class' and record['phase']=='remote':
            for field in value.get('fields',[]):
                literal=field.get('dex_static_value')
                if isinstance(literal,dict):literal=literal.get('value')
                url=clean_url(literal) if isinstance(literal,str) and literal.startswith(('http://','https://')) else None
                if url:
                    remote.append({'class_name':name,'field':field['name'],'kind':'url_literal_unverified','url':url,
                        'http_method':'unknown','request_type':'unknown','response_type':'unknown','runtime':'not_called','evidence_ids':[eid]})
        if request['operation']=='class' and record['phase']=='entities':
            fields=[{'name':f['name'],'type':f['reported_type'],'nullability':'unknown','default':'unknown',
                     'serialization_key':'unknown','unit':'unknown','evidence_ids':[eid],
                     'json_pointer':f'/normalized_result/fields/{i}'} for i,f in enumerate(value.get('fields',[]))]
            entities.append({'class_name':name,'kind':'class_contract','fields':fields,'evidence_ids':[eid],
                'scope':'Recovered declarations, not a confirmed database table or a proposed clone schema',
                'ownership':'namespace_hint' if owned(name,roots) else 'referenced_from_app'})
        if request['operation']!='method':
            continue
        source=(value.get('source') or {}).get('text','')
        if not source:
            continue
        location={'class_name':name,'method':request['method_name'],'overload_index':request['overload_index'],'evidence_ids':[eid]}
        if not owned(name, roots):
            location['ownership'] = 'Packaged code; app versus bundled library unresolved'
            if record.get('delegate_evidence'):
                location['evidence_ids'] += record['delegate_evidence']
                location['ownership'] = 'Delegate constructed by app database; method can contain shared library branches'
        context=source+' '+field_types.get(name,'')
        # Only schema identifiers/types leave source; default values and content rows never do.
        keys=[]
        for m in re.finditer(r'\b(get|put)(StringSet|String|Boolean|Int|Long|Float)\s*\(\s*"([^"\r\n]{1,160})"',source):
            if 'SharedPreferences' in context:
                keys.append({'key':m[3],'type':m[2],'access':m[1],
                    'key_kind':'literal' if re.match(r'\s*[,)]',source[m.end():]) else 'expression_prefix'})
        for m in re.finditer(r'\b(string|boolean|int|long|float|double)PreferencesKey\s*\(\s*"([^"\r\n]{1,160})"',source):
            keys.append({'key':m[2],'type':m[1],'access':'declaration',
                'key_kind':'literal' if re.match(r'\s*[,)]',source[m.end():]) else 'expression_prefix'})
        tables=[]; table_schemas=[]
        for m in re.finditer(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\[\"]?([\w.]+)',source,re.I):
            tables.append(m[1])
        for m in re.finditer(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\[\"]?([\w.]+)[`\]\"]?\s*\(([^"\r\n]{1,20000})\)',source,re.I):
            columns=[]
            for column in re.finditer(r'(?:^|,)\s*[`\[]?([A-Za-z_]\w*)[`\]]?\s+(INTEGER|INT|REAL|TEXT|BLOB|NUMERIC|DOUBLE|FLOAT|VARCHAR|BOOLEAN)\b([^,]*)',m[2],re.I):
                columns.append({'name':column[1],'sql_type':column[2].upper(),'not_null':bool(re.search(r'\bNOT\s+NULL\b',column[3],re.I)),
                                'default':'unknown','unit':'unknown'})
            table_schemas.append({'table':m[1],'columns':columns,'scope':'Literal DDL columns only; constraints/expressions may be omitted'})
        mechanisms=[label for token,label in [('SharedPreferences','SharedPreferences'),('getSharedPreferences','SharedPreferences'),
            ('SQLiteDatabase','SQLite'),('SQLiteOpenHelper','SQLite'),('databaseBuilder','Room'),('SupportSQLiteDatabase','SQLite/Room'),
            ('DataStore','DataStore')] if token in context]
        if keys or tables or mechanisms:
            storage.append(dict(location,mechanisms=sorted(set(mechanisms)),keys=keys,tables=sorted(set(tables)),table_schemas=table_schemas,
                scope='Literal API call/schema evidence only; receiver, call sites and persistence semantics may need tracing'))
        for m in re.finditer(r'\.baseUrl\s*\(\s*"([^"\r\n]+)"',source):
            url=clean_url(m[1])
            if url:
                remote.append(dict(location,kind='base_url',url=url,http_method='unknown',request_type='unknown',response_type='unknown',runtime='not_called'))
        if record['phase']=='remote':
            for m in re.finditer(r'"(https?://[^"\s]+)"',source):
                url=clean_url(m[1])
                if url and not any(x['url']==url and x['evidence_ids']==[eid] for x in remote):
                    remote.append(dict(location,kind='url_literal_unverified',url=url,http_method='unknown',request_type='unknown',response_type='unknown',runtime='not_called'))
        for m in re.finditer(r'@(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*\(\s*"([^"\r\n]+)"',source):
            path=m[2].split('?',1)[0].split('#',1)[0]
            remote.append(dict(location,kind='http_annotation',url=clean_url(path) if path.startswith(('http://','https://')) else path,
                http_method=m[1],request_type='unknown',response_type=value.get('method',{}).get('reported_signature','unknown'),runtime='not_called'))
        for m in re.finditer(r'(?:getAssets\(\)\.open|openRawResource)\s*\(\s*([^\n;]{1,180})',source):
            reference=re.match(r'"([^"\r\n]{1,160})"|(R\.raw\.\w+)',m[1])
            if reference:
                assets_used.append(dict(location,reference=reference[1] or reference[2]))
    for item in remote + contracts:
        if not owned(item['class_name'], roots):
            item.setdefault('ownership', 'Packaged code; app versus bundled library unresolved')
    return dict(entities=entities,local_storage=storage,remote_endpoints=remote,remote_contracts=contracts,asset_readers=assets_used)


def read(root, config):
    value=load(root/OUTPUT)
    if value.get('schema_version')!=VERSION or value.get('apk_sha256')!=digest(root/'reference/original.apk'):
        raise HarnessError('Data model belongs to another APK/schema')
    verify(root,value['inputs']+value['artifacts'])
    for record in value['evidence']:
        raw=load(inside(root,record['path']))
        if raw.get('success') is True:
            raw=raw['data']
        if evidence_apk_sha(raw)!=value['apk_sha256']:
            raise HarnessError('Data model REA evidence belongs to another APK')
    return value


def projection(value):
    routine=('Coroutine wrapper omitted from body budget:', 'Library anchor not resolved by exact class name:')
    result={'entities':[],'local_storage':[],'remote_endpoints':[],'remote_contracts':[],'asset_readers':[],
            'limits':[s for s in value['limits'] if not s.startswith(routine)],'source':OUTPUT,'omitted_items':{},
            'field_semantics':'Nullability, units, defaults and serialization keys unknown unless separately evidenced'}
    for group in ('local_storage','remote_endpoints','entities','remote_contracts','asset_readers'):
        items=sorted(value.get(group,[]),key=lambda x:x.get('kind')!='traced_api') if group=='remote_endpoints' else value.get(group,[])
        for item in items:
            compact={k:v for k,v in item.items() if k not in {'fields','scope','dex_sites','base_url_candidates'}}
            if group=='entities':
                compact={k:item[k] for k in ('class_name','evidence_ids')}
                compact['fields']={f['name']:f['type'] for f in item['fields']}
            elif group=='local_storage':
                compact={k:item[k] for k in ('class_name','mechanisms','evidence_ids')}
                if item.get('keys'):
                    compact['keys']=item['keys']
                compact['table_schemas']={table['table']:{c['name']:c['sql_type']+(' NOT NULL' if c['not_null'] else '') for c in table['columns']}
                    for table in item.get('table_schemas',[])}
                if other:=sorted(set(item.get('tables',[]))-compact['table_schemas'].keys()):
                    compact['other_tables']=other
            elif item.get('kind')=='traced_api':
                compact={k:item[k] for k in ('http_method','url','base_url','parameter_keys','evidence_ids')}
            elif group=='remote_contracts':
                compact={k:item[k] for k in ('signature','endpoint','evidence_ids')}
            result[group].append(compact)
            if len(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode())>14000:
                result[group].pop()
                result['omitted_items'][group]=result['omitted_items'].get(group,0)+1
    return result


def render(value):
    from .synova import md
    lines=['# Data model — bằng chứng tĩnh','',
           'Dùng làm đầu vào cho specification/architecture. Đây là contract phục hồi từ app gốc; schema Room/DataStore cho bản clone là quyết định thiết kế riêng.',
           '',f"APK SHA-256: `{value['apk_sha256']}`",'', '## Entities / DTO / model','']
    for item in value['entities']:
        lines += ['### '+md(item['class_name']),'','Bằng chứng: '+', '.join(item['evidence_ids']),'',
                  '| Trường | Kiểu phục hồi | Nullable / default / đơn vị / serialized key |','|---|---|---|']
        lines += ['| '+md(f['name'])+' | '+md(f['type'])+' | Chưa xác minh |' for f in item['fields']]
        lines += ['','Chưa xác nhận đây là bảng DB hoặc dữ liệu đã được lưu bền vững.','']
    for title,key in [('Local storage','local_storage'),('Remote endpoints (không gọi mạng)','remote_endpoints'),('Khai báo request/response','remote_contracts'),('Đọc assets/raw từ code','asset_readers')]:
        lines += ['## '+title,'']
        for x in value[key]:
            if x.get('kind')=='traced_api':
                lines.append('- '+md(f"{x['http_method']} {x['url']} | base URL: {x['base_url'] or 'chưa xác định'} | tham số: {', '.join(x['parameter_keys']) or 'chưa ghi nhận'} | {', '.join(x['evidence_ids'])}"))
            else:
                lines.append('- '+md(json.dumps(x,ensure_ascii=False)))
        if not value[key]: lines.append('Chưa có bằng chứng đủ trong ngân sách; không có nghĩa app không sử dụng.')
        lines.append('')
    lines += ['## Dữ liệu đóng gói','', '| File | Loại | Cấu trúc |','|---|---|---|']
    lines += ['| '+md(x['member'])+' | '+md(x['extension'] or x['kind'])+' | '+md(json.dumps(x['structure'],ensure_ascii=False))+' |' for x in value['packaged_data']]
    lines += ['','## Giới hạn','']+['- '+md(x) for x in value['limits']]
    return '\n'.join(lines)+'\n'


def analyze(root, config, *, refresh=False):
    from .fresh import rea_query
    root=root.resolve()
    if (root/OUTPUT).exists():
        previous=read(root,config)
        if not refresh:return previous
        archive=inside(root,'logs/data-model-before-refresh-'+uuid.uuid4().hex)
        archive.mkdir()
        for name in (OUTPUT,REPORT):inside(root,name).rename(archive/Path(name).name)
    catalog=validate_catalog(root,config)
    package=documentation_input(load(root/'analysis/rea-report.json'))
    inputs=[{'path':p,'sha256':digest(root/p)} for p in ('analysis/rea-report.json','analysis/deep.json',CATALOG)]
    apk=digest(root/'reference/original.apk')
    if package['apk_sha256']!=apk or load(root/'analysis/deep.json')['apk_sha256']!=apk:
        raise HarnessError('Data model input APK mismatch')
    roots=prefixes(package)
    work=load(root/WORK) if (root/WORK).exists() else {'version':VERSION,'apk_sha256':apk,'inputs':inputs,'records':[]}
    if work['version']!=VERSION or work['apk_sha256']!=apk or work['inputs']!=inputs:
        raise HarnessError('Data model checkpoint inputs changed; use a new workspace')
    verify(root,[{'path':r['path'],'sha256':r['sha256']} for r in work['records'] if r.get('sha256')])
    limits=['Static, bounded investigation; no app, SQL mutation, endpoint request or device data access.',
            'Namespace and name hints select candidates; a model class is not proof of a database entity or runtime use.',
            'Field nullability, defaults, units and serialization aliases remain unknown; no values/content copied.',
            'Literal matching misses obfuscated wrappers, dynamic/encrypted URLs, reflection, SQL construction and runtime configuration.']
    names=set(); candidates={group:[] for group in QUOTAS}; inspected=[]; direct_methods=[]
    traced=[]
    with rea_session(config['rea'],root/'logs'/('data-model-mcp-'+uuid.uuid4().hex)) as rpc:
        schemas={t['name']:t['inputSchema'] for t in rpc('tools/list',{})['tools']}
        if not {'limit','offset'} <= schemas.get('search_android_classes',{}).get('properties',{}).keys():
            raise HarnessError('Installed REA class search must support limit/offset for bounded data discovery')
        def query(operation,phase,class_name='',method_name='',overload_index=0,text='',offset=0):
            request=dict(operation=operation,class_name=class_name,method_name=method_name,overload_index=overload_index,query=text,purpose='Data model: '+phase)
            key=json.dumps([request,offset],sort_keys=True)
            cached=next((r for r in work['records'] if r.get('query_key')==key and r['status']=='ok'),None)
            if cached:return cached
            record=rea_query(root,config,request,10001+len(work['records']),rpc,search_limit=512,search_offset=offset)
            record.update(phase=phase,query_key=key)
            work['records'].append(record)
            write_json_atomic(root/WORK, work)
            print('Data model:',record['id'],phase,operation,class_name or text,record['status'],flush=True)
            if record.get('provider_blocked') or 'transport' in record.get('error','').lower() or 'timed out' in record.get('error','').lower():
                raise HarnessError(record.get('error') or record['provider_blocked'])
            return record
        for prefix in roots:
            offset=0
            for _ in range(8):
                record=query('search','discovery',text=prefix,offset=offset)
                if record['status']!='ok':
                    limits.append('Class discovery failed: '+prefix);break
                data=record['evidence']['normalized_result'];names.update(n for n in data.get('matches',[]) if owned(n,roots))
                following=data.get('next_offset')
                if following is None:
                    if data.get('coverage')!='complete':limits.append('Incomplete class coverage: '+prefix)
                    break
                if not isinstance(following,int) or following<=offset:
                    raise HarnessError('REA returned invalid class-search pagination')
                offset=following
            else:limits.append('Class discovery page budget reached: '+prefix)
        for group in PATTERNS:
            candidates[group]=candidates_for(names,group)
        # Direct SDK references discover app callers hidden behind short/obfuscated helper names.
        for target,method,group in [('android.content.Context','getSharedPreferences','local_storage'),
                                    ('android.database.sqlite.SQLiteDatabase','execSQL','local_storage'),
                                    ('retrofit2.Retrofit','','remote'),('okhttp3.OkHttpClient','','remote')]:
            if not method:
                discovery=query('search','discovery',text=target)
                if discovery['status']!='ok' or target not in discovery['evidence']['normalized_result'].get('matches',[]):
                    limits.append('Library anchor not resolved by exact class name: '+target);continue
            record=query('references',group,class_name=target,method_name=method)
            if record['status']=='ok':
                for ref in record['evidence']['normalized_result'].get('references',[]):
                    name=ref.get('top_class') or ref.get('containing_class','')
                    if (owned(name,roots) or root_class(name)) and name not in candidates[group]:candidates[group].append(name)
                    selector=ref.get('source_selector')
                    if group=='local_storage' and selector and (owned(selector['class_name'],roots) or root_class(selector['class_name'])) and selector not in direct_methods:
                        direct_methods.append(selector)
        for group,budget in QUOTAS.items():
            selected=select_classes(candidates[group],group)
            used=0
            classes=[]
            for name in selected:
                if used>=budget:break
                record=query('class',group,class_name=name);used+=1;inspected.append(record)
                if record['status']=='ok':classes.append(record)
            if group=='local_storage':
                direct_methods.sort(key=lambda m:(not owned(m['class_name'],roots),'Encryption' in m['class_name'] or 'Migration' in m['class_name'],m['class_name'],m['method_name']))
                for method in direct_methods[:min(6,budget-used)]:
                    record=query('method',group,**method);inspected.append(record);used+=1
            # Round-robin across classes prevents one large repository consuming the phase.
            queues=[]
            for record in classes:
                declaration=record['evidence']['normalized_result']
                field_names={f['name'] for f in declaration.get('fields',[])}
                if group=='remote' and {'label','result'}<=field_names:
                    limits.append('Coroutine wrapper omitted from body budget: '+record['request']['class_name']);continue
                methods=declaration.get('methods',[])
                ranked=sorted(methods,key=lambda m:(method_priority(m),m['overload_index']))
                queues.append((record['request']['class_name'],ranked))
            while used<budget and any(methods for _,methods in queues):
                for name,methods in queues:
                    if methods and used<budget:
                        method=methods.pop(0)
                        record=query('method',group,class_name=name,method_name=method['name'],overload_index=method['overload_index'])
                        inspected.append(record);used+=1
                        if group=='local_storage' and method['name'].startswith('createOpen') and record['status']=='ok':
                            delegates = room_delegate(query, record, names, roots, budget-used)
                            inspected.extend(delegates)
                            used += len(delegates)
            limits.append(f'{group}: {used}/{budget} inspection queries; {len(selected)}/{len(candidates[group])} candidate classes selected. Unvisited members remain unknown.')
        if config['rea'].get('jadx'):
            from .api_trace import analyze_apis
            traced=analyze_apis(root,config,roots,query,limits,catalog)
    if not traced and not any(r['status']=='ok' for r in inspected):
        if inspected or not any(r['status']=='ok' and r['request']['operation']=='search' and r['request']['query'] in roots for r in work['records']):
            raise HarnessError('Data-layer queries failed; raw checkpoint retained')
        limits.append('No data-layer candidate was identified by bounded static discovery. Storage and remote contracts remain unknown.')
    verify(root,inputs)
    records=[dict(r, path=inside(root,r['path']).relative_to(root).as_posix()) for r in work['records']]
    successful=[r for r in records if r['status']=='ok']
    result=dict(schema_version=VERSION,apk_sha256=apk,inputs=inputs,
        artifacts=[{'path':r['path'],'sha256':r['sha256']} for r in records if r.get('sha256')],
        evidence=[{'id':r['id'],'path':r['path'],'sha256':r['sha256'],'phase':r['phase'],
                   'operation':r['request']['operation'],'class_name':r['request']['class_name'],'method':r['request']['method_name']} for r in successful],
        discovery={'namespace_hints':roots,'candidates':candidates},packaged_data=packaged_data(catalog),
        limits=limits,**facts(inspected,roots))
    result['remote_endpoints'][:0]=traced
    linked={(t['class_name'],t['method'],t['dex_descriptor']):t for t in traced}
    for contract in result['remote_contracts']:
        match=linked.get((contract['class_name'],contract['method'],contract['dex_descriptor']))
        if match:
            contract.update(http_method=match['http_method'],endpoint=match['url'],scope='APK declaration and static call sites',
                            evidence_ids=sorted(set(contract['evidence_ids']+match['evidence_ids'])))
    result['limits'].append(f"{sum(r['status']!='ok' for r in records)} REA queries failed; errors retained in {WORK}. Missing results are not proof of absence.")
    (root/'reports').mkdir(exist_ok=True)
    (root/REPORT).write_text(render(result),encoding='utf-8')
    result['artifacts'].append({'path':REPORT,'sha256':digest(root/REPORT)})
    write_json_atomic(root/OUTPUT, result)
    return result
