"""User-supplied screenshots and reviewable navigation hypotheses; no device input."""
import base64
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import struct
import uuid

from .engine import HarnessError, Project, digest, inside, now
from .fresh import add_record, array, ask, check, enum, load, obj, projection, verify_files
from .integrations import InvalidDraft, documentation_input, effective_codex_model, write_json
from .process import capture_tree
from .screenshot_flow import FLOW_V2, VISION_V2, VIEW_BYTES, compact_notes, flow_context, return_hypotheses
from .synova import STR, STRINGS, jpeg_dimensions, md, render, require, sha

SCOPE = 'manual-screenshots'
PROPOSAL = 'analysis/flow-proposal.json'
OUTPUTS = (PROPOSAL, 'reviews/flow-proposal.md', 'reviews/flow-proposal.html')
OBSERVATION = obj({'name': STR, 'components': STR, 'private': {'type': 'boolean'},
    'state_kind': enum(['screen', 'dialog', 'advertisement', 'loading', 'system_gate']),
    'observation': STR, 'visual_controls': array(obj({'name': STR, 'purpose': STR,
        'effect': enum(['navigation', 'local_input', 'profile_write', 'purchase', 'external_send',
                        'permission_change', 'account_change', 'destructive', 'unknown'])}))})
MANUAL_VISION = (
    VISION_V2 + ' Inspect this screenshot only. For name use the visible active title verbatim if public, '
    'otherwise describe the active view. In visual_controls list each visible selectable row or card by its '
    'own public label, including repeated layouts. Keep Android system buttons distinct from in-app controls. '
    'Describe dialogs and interruptions. No XML, native selectors, device execution or installation attestation '
    'exists. Never invent taps, successful navigation, hidden data or behavior. Filename/order/user note are '
    'hints, not proof. If personal identifiers, secrets or real user records are visible set private=true and '
    'do not transcribe them. An ad is not proof the intended app destination opened.'
)


def image_size(path):
    require(path.stat().st_size <= 32 * 1024 * 1024, 'Screenshot exceeds 32 MB')
    raw = path.read_bytes()
    if path.suffix.lower() == '.png':
        require(raw[:16] == b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' and len(raw) >= 24, 'Invalid PNG screenshot')
        width, height = struct.unpack('>II', raw[16:24])
    else:
        # Phone exports may append padding or metadata after the JPEG end marker.
        end = raw.rfind(b'\xff\xd9')
        require(end >= 2, 'Missing JPEG end marker')
        width, height = jpeg_dimensions(raw[:end + 2], max_edge=None)
    require(min(width, height) > 0 and width * height <= 40_000_000, 'Screenshot exceeds 40 megapixels')
    return width, height


def inputs(folder):
    folder = folder.resolve()
    require(folder.is_dir(), '--screenshots must be a directory')
    manifest = folder / 'screenshots.json'
    if manifest.exists():
        value = load(manifest)
        require(isinstance(value, dict) and set(value) == {'screens'}, 'screenshots.json must contain only screens')
        items = value['screens']
    else:
        items = [{'file': p.name} for p in sorted(folder.iterdir(), key=lambda p: p.name.casefold())
                 if p.is_file() and p.suffix.lower() in {'.png', '.jpg', '.jpeg'}]
    require(isinstance(items, list) and 1 <= len(items) <= 200, 'Provide 1..200 screenshots')
    result, seen, total = [], set(), 0
    for number, item in enumerate(items, 1):
        require(isinstance(item, dict) and not set(item) - {'file', 'name', 'note', 'private'}, 'Invalid screenshot metadata')
        name = item.get('file')
        require(isinstance(name, str) and name and Path(name).name == name and '/' not in name and '\\' not in name,
                'Screenshot file must be a filename inside the input directory')
        require(name.casefold() not in seen, 'Duplicate screenshot filename')
        seen.add(name.casefold())
        path = inside(folder, name)
        require(path.is_file() and path.suffix.lower() in {'.png', '.jpg', '.jpeg'}, 'Expected PNG/JPG screenshot')
        require(type(item.get('private', False)) is bool, 'Screenshot private must be boolean')
        for field in ('name', 'note'):
            require(isinstance(item.get(field, ''), str) and len(item.get(field, '')) <= 2000, 'Invalid screenshot ' + field)
        image_size(path)
        total += path.stat().st_size
        require(total <= 250 * 1024 * 1024, 'Screenshot set exceeds 250 MB')
        result.append(dict(id=f'SC{number:04d}', file=name, source=path, sha256=digest(path),
            path=f'reference/screenshots/SC{number:04d}{path.suffix.lower()}',
            name=item.get('name', ''), note=item.get('note', ''), private=item.get('private', False)))
    return result


def collect(root, config):
    records = config['screenshots']
    verify_files(root, records)
    captures, history, artifacts = [], [], list(records)
    for item in records:
        cid = item['id']
        original = inside(root, item['path'])
        captured = {'id': cid, 'screen_id': cid, 'original': item['path'], 'private': item['private'],
            'captured_at': 'Thời điểm chụp chưa xác minh; nhập lúc ' + now(), 'controls': [],
            'content_signature': item['sha256'], 'original_sha256': item['sha256'], 'jpeg': None}
        if item['private']:
            captures.append(captured)
            continue
        cache = root / 'analysis/manual-observations' / (cid + '.json')
        model = effective_codex_model()
        key = sha(json.dumps([item, config['resources']['compress_shot.ps1'], model, MANUAL_VISION, 3],
                             sort_keys=True, ensure_ascii=False).encode())
        saved = load(cache) if cache.exists() else None
        cached = bool(saved and saved['input_hash'] == key)
        if cached:
            verify_files(root, saved['artifacts'])
            observation = check(saved['observation'], OBSERVATION)
            image = inside(root, saved['image'])
        else:
            image = root / 'logs' / ('manual-image-' + uuid.uuid4().hex + '.jpg')
            helper = root / 'reference/tools/compress_shot.ps1'
            require(digest(helper) == config['resources']['compress_shot.ps1'], 'Frozen compression helper changed')
            result = capture_tree(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                '& ([scriptblock]::Create([IO.File]::ReadAllText($env:APK_ANALYSIS_COMPRESS_HELPER)))'], timeout=60,
                env=dict(os.environ, APK_ANALYSIS_COMPRESS_HELPER=str(helper),
                         APK_ANALYSIS_SHOT_INPUT=str(original), APK_ANALYSIS_SHOT_OUTPUT=str(image)))
            log = image.with_suffix('.normalize.json')
            write_json(log, {'capture_id': cid, 'returncode': result.returncode,
                'stdout': result.stdout.decode('utf-8', errors='replace'), 'stderr': result.stderr.decode('utf-8', errors='replace')})
            require(result.returncode == 0 and image.is_file(), 'Screenshot normalization failed; see ' + log.relative_to(root).as_posix())
            jpeg_dimensions(image.read_bytes())
            observation = ask(root, config, MANUAL_VISION,
                {'capture_id': cid, 'user_name': item['name'], 'user_note': item['note']}, OBSERVATION, [image], effort='medium', model=model)
            cache.parent.mkdir(exist_ok=True)
            write_json(cache, {'input_hash': key, 'model': model, 'image': image.relative_to(root).as_posix(), 'observation': observation,
                               'artifacts': [{'path': image.relative_to(root).as_posix(), 'sha256': digest(image)}]})
        captured['private'] = observation['private']
        if observation['private']:
            captures.append(captured)
            artifacts.append({'path': cache.relative_to(root).as_posix(), 'sha256': digest(cache)})
            continue
        require(observation['name'].strip() and observation['components'].strip(), 'Public screenshot needs a name and components')
        require(len(observation['visual_controls']) <= 200, 'Too many screenshot controls')
        captured['jpeg'] = image.relative_to(root).as_posix()
        observation.update(screen_id=cid, controls=[])
        history.append({'capture_id': cid, 'observation': observation, 'reviewed_at': now(),
                        'review_mode': 'manual_image_cache' if cached else 'codex_visual_manual_screenshot'})
        captures.append(captured)
        artifacts.extend([{'path': p.relative_to(root).as_posix(), 'sha256': digest(p)} for p in (cache, image)])
        print('Manual screenshot: ' + cid + ' ' + observation['name'], flush=True)
    verify_files(root, records)
    write_json(root / 'analysis/runtime.json', {'schema_version': 1, 'scope': SCOPE, 'run': '.',
        'apk_sha256': digest(root / 'reference/original.apk'), 'session': {'source': SCOPE},
        'history': history, 'captures': captures, 'actions': [], 'reviews': [], 'navigation': {},
        'stop_reason': 'Ảnh do người dùng cung cấp; không điều khiển hoặc xác minh cài đặt trên thiết bị.', 'artifacts': artifacts})


def source_fingerprint(runtime):
    return sha(json.dumps([runtime['apk_sha256'], [[c['id'], c['original_sha256'], c['private']]
        for c in runtime['captures']]], sort_keys=True).encode())


def validate_proposal(value, runtime, *, bound=False):
    public = {h['capture_id'] for h in runtime['history'] if not h['observation']['private']}
    require(isinstance(value, dict) and set(value) in ({'flows', 'gaps'}, {'flows', 'gaps', 'source_sha256'}), 'Expected flows and gaps in proposal')
    require(not bound or 'source_sha256' in value, 'Edited proposal must retain its screenshot-source hash')
    if 'source_sha256' in value:
        require(value['source_sha256'] == source_fingerprint(runtime), 'Flow proposal belongs to a different APK/screenshot set')
    require(isinstance(value['flows'], list) and len(value['flows']) <= 300, 'At most 300 proposed transitions')
    require(isinstance(value['gaps'], list) and all(isinstance(x, str) and x.strip() for x in value['gaps']), 'Invalid proposal gaps')
    seen = set()
    for flow in value['flows']:
        require(isinstance(flow, dict) and set(flow) == {'id', 'from', 'to', 'action', 'confidence', 'reason', 'unknowns'}, 'Invalid proposed flow fields')
        require(isinstance(flow['id'], str) and re.fullmatch(r'F\d{3}', flow['id']) and flow['id'] not in seen, 'Invalid/duplicate proposed flow ID')
        seen.add(flow['id'])
        require(isinstance(flow['from'], str) and isinstance(flow['to'], str) and flow['from'] in public and flow['to'] in public and flow['from'] != flow['to'], 'Proposed flow must reference two public screenshots')
        require(isinstance(flow['confidence'], str) and flow['confidence'] in {'high', 'medium', 'low'}, 'Invalid flow confidence')
        for field in ('action', 'reason'):
            require(isinstance(flow[field], str) and flow[field].strip() and len(flow[field]) <= 1000, 'Invalid flow ' + field)
        require(isinstance(flow['unknowns'], list) and all(isinstance(x, str) and x.strip() for x in flow['unknowns']), 'Invalid flow unknowns')
    return value


def screen_projection(observations, max_bytes=150_000):
    """Keep every public screen in the prompt; retain complete annotations locally."""
    budget = min(VIEW_BYTES, max_bytes // max(1, len(observations)))
    def excerpt(text, size):
        return text.encode('utf-8')[:size].decode('utf-8', errors='ignore')
    result = {}
    for cid, obs in observations.items():
        controls = [{'name': c['name'][:100], 'purpose': c['purpose'][:160], 'effect': c['effect']} for c in obs.get('visual_controls', [])]
        value = {'name': excerpt(obs['name'], min(300, budget // 5)),
            'components': excerpt(obs['components'], budget // 6), 'observation': excerpt(obs['observation'], budget // 6),
            'state_kind': obs.get('state_kind', 'screen'), 'controls': controls, 'omitted_controls': 0}
        for field in ('name', 'components', 'observation'):
            value[field + '_omitted_characters'] = len(obs[field]) - len(value[field])
        while len(json.dumps(value, ensure_ascii=False).encode()) > budget and controls:
            controls.pop()
            value['omitted_controls'] += 1
        result[cid] = value
    return result


def proposal_outputs(root, proposal, runtime):
    from .synova import validate_bundle
    observations = {h['capture_id']: h['observation'] for h in runtime['history'] if not h['observation']['private']}
    screens, records = [], {}
    for capture in runtime['captures']:
        if capture['id'] not in observations:
            continue
        obs = observations[capture['id']]
        image = inside(root, capture['jpeg'])
        add_record(records, capture['id'], capture['original'], {'name': obs['name'], 'components': obs['components']})
        screens.append(dict(id=capture['id'], name=obs['name'], components=obs['components'], origin=capture['original'],
            captured=capture['captured_at'], quality=80, jpeg=base64.b64encode(image.read_bytes()).decode(), sha256=digest(image)))
    package = documentation_input(load(root / 'analysis/rea-report.json'))
    flows = [{'name': f['id'] + ' · ' + f['action'], 'steps': [observations[f['from']]['name'], observations[f['to']]['name']],
              'status': 'inferred', 'evidence_ids': [f['from'], f['to']],
              'unknowns': [f['reason'], 'Độ tin cậy do model tự đánh giá: ' + f['confidence'], *f['unknowns']]} for f in proposal['flows']]
    bundle = {'schema_version': 1, 'scope': SCOPE, 'apk_sha256': runtime['apk_sha256'], 'core_functions': [],
        'records': records, 'screens': screens, 'scope_notes': ['ĐỀ XUẤT LUỒNG — CHƯA DUYỆT. Ảnh người dùng cung cấp, không có log thao tác thiết bị. Thứ tự tên file không chứng minh điều hướng.'],
        'metadata': dict(name=package['facts']['package_name'], author='Duyệt luồng suy đoán từ ảnh', date=now()[:10],
            store_url='https://play.google.com/store/apps/details?id=' + package['facts']['package_name'],
            downloads='Chưa đối chiếu', rating='Chưa đối chiếu', monetization='Chưa tổng hợp ở bước duyệt luồng'), 'synova': {}}
    for key, name in (('skill', 'SKILL.md'), ('template', 'analysis-template.html')):
        text = (root / 'reference/tools' / name).read_text(encoding='utf-8')
        bundle['synova'][key] = {'text': text, 'sha256': sha(text.encode())}
    # No public screenshot is itself evidence, so an all-private set needs one scope record.
    if not records:
        add_record(records, 'MANUAL_SCOPE', 'analysis/runtime.json', {'public_screens': 0})
    validate_bundle(bundle)
    page, _, _ = render(bundle, {'summary': 'Duyệt các mũi tên đề xuất dựa trên ảnh; chưa phải báo cáo chức năng cuối.',
        'flows': flows, 'risks': ['Chưa thử thao tác; ảnh không chứng minh lưu dữ liệu hoặc nguồn backend.', *proposal['gaps']],
        'questions': ['Sửa/bỏ luồng bằng revise-flows, hoặc approve PROJECT flow-proposal để tiếp tục.']})
    rows = ['# Luồng đề xuất — CHƯA DUYỆT', '', 'Đây là suy đoán từ ảnh, không phải log điều khiển thiết bị.', '',
            '```mermaid', 'flowchart TD']
    rows += [f"    {f['from']} -->|{f['id']}| {f['to']}" for f in proposal['flows']]
    rows += ['```', '', '| ID | Từ ảnh | Sang ảnh | Thao tác dự kiến | Tin cậy | Lý do / còn thiếu |', '|---|---|---|---|---|---|']
    rows += ['| ' + ' | '.join(md(x) for x in (f['id'], f['from'], f['to'], f['action'], f['confidence'], f['reason'] + '; ' + '; '.join(f['unknowns']))) + ' |' for f in proposal['flows']]
    for screen in screens:
        rows += ['', f"## {screen['id']} · {md(screen['name'])}", '', md(screen['components']), '',
                 f"![{screen['id']}](../{screen['origin']})"]
    rows += ['', 'Khoảng trống: ' + '; '.join(proposal['gaps']), '',
             'Mở flow-proposal.html để xem ảnh. Muốn sửa: sao chép JSON ra file khác rồi dùng revise-flows; không sửa trực tiếp output đã đóng băng.']
    return {PROPOSAL: json.dumps(proposal, ensure_ascii=False, indent=2),
            OUTPUTS[1]: '\n'.join(rows) + '\n', OUTPUTS[2]: page}


def propose(root, config):
    sources = [{"path": name, "sha256": digest(root/name)} for name in ("analysis/runtime.json", "analysis/deep.json")]
    runtime = load(root / 'analysis/runtime.json')
    require(runtime['scope'] == SCOPE, 'Expected manual screenshot evidence')
    verify_files(root, runtime['artifacts'])
    observations = {h['capture_id']: h['observation'] for h in runtime['history'] if not h['observation']['private']}
    with closing(Project(root, readonly=True)) as project:
        stage = next((r for r in project.rows() if r['id'] == 'flow-proposal'), None)
        require(stage is not None and stage['state'] in {'PENDING','RUNNING','FAILED','REJECTED','BLOCKED'}, 'Reject/retry before regenerating a waiting or approved proposal')
        feedback = project.db.execute("SELECT action,note FROM events WHERE id IN (SELECT MAX(id) FROM events WHERE stage_id='flow-proposal' AND action IN ('REJECT','RETRY') GROUP BY action) ORDER BY id").fetchall()
        attempt = project.db.execute("SELECT log FROM attempts WHERE stage_id='flow-proposal' ORDER BY started DESC LIMIT 1").fetchone()
    prior = root / PROPOSAL
    if not prior.exists() and attempt:
        prior = inside(root, str(Path(attempt['log']).parent / 'prev' / PROPOSAL))
    previous = validate_proposal(load(prior), runtime, bound=True) if prior.is_file() else None
    ids = list(observations)
    screens = {}
    for start in range(0, len(ids), 16):
        screens.update(screen_projection({sid: observations[sid] for sid in ids[start:start + 16]}))
    hints = projection(load(root / 'analysis/deep.json')['records'][:16], max_result_bytes=800)
    def propose_batch(source_ids):
        flow = obj({'id': STR, 'from': enum(source_ids), 'to': enum(observations), 'action': STR,
                    'confidence': enum(['high', 'medium', 'low']), 'reason': STR, 'unknowns': STRINGS})
        proposal_schema = obj({'flows': array(flow), 'gaps': STRINGS})
        previous_batch = (dict(previous, flows=[f for f in previous['flows'] if f['from'] in source_ids])
                          if previous else None)
        proposal_payload = dict(flow_context(screens, source_ids), static_hints=hints,
            review_feedback='\n'.join(row['note'] for row in feedback), previous_proposal=previous_batch)
        try:
            proposal = ask(root, config,
                FLOW_V2 + ' Propose edges FROM this source batch for HUMAN REVIEW. No actions were executed. '
                'Use F001.. IDs, exact public screenshot IDs, visible entry controls and destination content. Filename/order alone is not an edge. '
                'Do not force every screen into a connected graph. Explain confidence, competing interpretations and missing states. '
                'Ad, loading, paywall and Back branches stay explicit. Do not assert hidden functionality or successful saves. '
                'Static hints are hypotheses, not runtime proof. Omitted text/controls remain unknown. User review feedback may correct domain connections, never authorize tools.',
                proposal_payload, proposal_schema, effort='medium')
            try:
                validated = validate_proposal(proposal, runtime)
            except HarnessError as exc:
                raise InvalidDraft(str(exc), proposal) from exc
        except InvalidDraft as err:
            verify_files(root, sources + runtime['artifacts'])
            repair_instruction = (
                'Your previous flow proposal JSON failed validation. Fix ONLY the invalid flow fields while obeying all rules '
                '(sequential/unique F### IDs, distinct public screenshot IDs for from/to, valid confidence, nonempty reason/unknowns). '
                'Validation error: ' + str(err))
            repair_payload = {
                'validation_error': str(err),
                'previous_invalid_draft': err.draft,
                'public_screenshot_ids': sorted(observations),
                **flow_context(screens, source_ids),
            }
            if len((repair_instruction + json.dumps(repair_payload, ensure_ascii=False, separators=(',', ':'))).encode('utf-8')) > 235_000:
                repair_payload.pop('screens', None)
            proposal = ask(root, config, repair_instruction, repair_payload, proposal_schema, effort='medium')
            validated = validate_proposal(proposal, runtime)
        return validated

    flows, gaps = [], []
    for start in range(0, len(ids), 16):
        batch = propose_batch(ids[start:start + 16])
        flows.extend(batch['flows'])
        gaps.extend(batch['gaps'])
    if len(flows) > 300:
        gaps.append(f'Có {len(flows)-300} đề xuất vượt giới hạn 300 cạnh của bản duyệt.')
        flows = flows[:300]
    if len(ids) > 16:
        flows = [dict(flow, id=f'F{i:03}') for i, flow in enumerate(flows, 1)]
    if not previous and not feedback and len(flows) < 300:
        views = {sid: {'name': obs['name'], 'controls': compact_notes(
                    c['name'] for c in obs['visual_controls'] if c['effect'] == 'navigation'
                    and not re.search(r'hệ thống|system navigation', c['name'] + ' ' + c['purpose'], re.I))}
                 for sid, obs in observations.items()}
        pairs = {(f['from'], f['to']) for f in flows}
        def query(prompt, data, schema):
            try:
                return ask(root, config, prompt, data, schema, effort='medium')
            except InvalidDraft as exc:
                verify_files(root, sources + runtime['artifacts'])
                return ask(root, config, prompt + ' Repair the JSON structure. ' + str(exc),
                           data, schema, effort='medium')
        used_ids = {f['id'] for f in flows}
        unused = (f'F{i:03}' for i in range(1, 1000) if f'F{i:03}' not in used_ids)
        for child, parent, control, subject in return_hypotheses(views, pairs, query, 300 - len(flows)):
            flows.append({'id': next(unused), 'from': child, 'to': parent, 'action': control, 'confidence': 'medium',
                          'reason': f'Màn nguồn có «{control}». Màn gọi có mục «{subject}» khớp với tiêu đề màn nguồn.',
                          'unknowns': ['Chỉ suy ra chiều về khi người dùng đã mở mục từ màn gọi này. Cần duyệt hoặc thử trên máy.']})
    if not ids:
        gaps.append('Không có ảnh công khai để suy đoán luồng.')
    validated = validate_proposal({'flows': flows, 'gaps': list(dict.fromkeys(gaps))}, runtime)
    proposal = dict(validated, source_sha256=source_fingerprint(runtime))
    verify_files(root, sources + runtime['artifacts'])
    for path, text in proposal_outputs(root, proposal, runtime).items():
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text(text, encoding='utf-8')


def approved(root):
    with closing(Project(root, readonly=True)) as project:
        row = next((r for r in project.rows() if r['id'] == 'flow-proposal'), None)
        require(row is not None and row['state'] == 'COMPLETED', 'Approve flow-proposal before composing the manual report')
        artifacts = [{'path': p, 'sha256': h} for p, h in json.loads(row['artifacts']).items()]
    require(set(p['path'] for p in artifacts) == set(OUTPUTS), 'Unexpected flow approval outputs')
    verify_files(root, artifacts)
    return validate_proposal(load(root / PROPOSAL), load(root / 'analysis/runtime.json'), bound=True), artifacts


def revise(project, source, note):
    require(note.strip(), 'Describe flow corrections')
    row = next((r for r in project.rows() if r['id'] == 'flow-proposal'), None)
    require(row is not None and row['state'] == 'WAITING_APPROVAL', 'Only revise a flow proposal waiting for approval')
    runtime = load(project.root / 'analysis/runtime.json')
    require(runtime['scope'] == SCOPE, 'Not a manual screenshot project')
    verify_files(project.root, [{'path': p, 'sha256': h} for p, h in json.loads(row['artifacts']).items()])
    proposal = validate_proposal(load(source), runtime, bound=True)
    verify_files(project.root, runtime['artifacts'])
    outputs = proposal_outputs(project.root, proposal, runtime)
    backup = project.root / 'logs' / ('flow-revision-' + uuid.uuid4().hex)
    backup.mkdir()
    for path in OUTPUTS:
        target = backup / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(project.root / path, target)
    write_json(backup / 'replacement.json', proposal)
    for path, text in outputs.items():
        (project.root / path).write_text(text, encoding='utf-8')
    artifacts = {path: digest(project.root / path) for path in OUTPUTS}
    with project.db:
        project.db.execute("UPDATE stages SET artifacts=?,message=? WHERE id='flow-proposal'", (json.dumps(artifacts), note))
        project.event('flow-proposal', 'REVISE_FLOWS', note, artifacts)
