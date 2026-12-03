"""Explicit local handoff to the active Codex host; never impersonate a CLI call."""
import json
from pathlib import Path
import time

from .engine import HarnessError, digest
from .integrations import InvalidDraft, write_json


def respond(root, logs, model, images, effort, isolated_context, cancel=None):
    started=time.monotonic()
    files=[logs/'prompt.txt',logs/'output-schema.json',*[Path(p).resolve() for p in images]]
    if any(not p.resolve().is_relative_to(root.resolve()) for p in files):
        raise HarnessError('Desktop bridge evidence must stay inside the project')
    request={'provider':'codex_desktop_host','model':model,'effort':effort,'isolated_context':isolated_context,
             'inputs':[{'path':str(p.resolve()),'sha256':digest(p)} for p in files],
             'response_path':str((logs/'desktop-response.json').resolve())}
    write_json(logs/'desktop-request.json',request)
    expected=digest(logs/'desktop-request.json')
    result=None
    try:
        while True:
            if (logs/'desktop-response.json').exists():
                try:
                    response=json.loads((logs/'desktop-response.json').read_text(encoding='utf-8-sig'))
                except PermissionError:
                    pass  # Windows may briefly retain the publisher's file handle.
                else:
                    break
            if (cancel and cancel.is_set()) or (logs/'desktop-cancelled.json').exists():raise HarnessError('Desktop request cancelled')
            if time.monotonic()-started>600:raise HarnessError('Desktop response deadline exceeded; request retained')
            time.sleep(0.2)
        if response.get('request_sha256')!=expected or response.get('model')!=model:
            raise HarnessError('Desktop response belongs to another request/model')
        if any(digest(Path(item['path']))!=item['sha256'] for item in request['inputs']):
            raise HarnessError('Desktop request evidence changed')
        if not isinstance(response.get('result'),dict):raise InvalidDraft('Desktop result must be an object', response.get('result'))
        result=response['result']
        write_json(logs/'response.json',result)
        return result
    finally:
        write_json(logs/'timing.json',{'seconds':round(time.monotonic()-started,3),'provider':'codex_desktop_host',
            'model':model,'effort':effort,'isolated_context':isolated_context,'completed':result is not None,
            'prompt_bytes':(logs/'prompt.txt').stat().st_size,'image_bytes':sum(Path(p).stat().st_size for p in images)})
