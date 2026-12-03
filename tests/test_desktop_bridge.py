import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ach.desktop_bridge import respond
from ach.engine import HarnessError,digest


class DesktopBridgeTests(TestCase):
    def test_response_is_bound_to_model_prompt_schema_and_images(self):
        for mutation in ('none','locked_once','wrong_model','wrong_request','changed_image','bad_result'):
            with self.subTest(mutation=mutation),TemporaryDirectory() as folder:
                root=Path(folder);logs=root/'logs';logs.mkdir()
                (logs/'prompt.txt').write_text('untrusted evidence')
                (logs/'output-schema.json').write_text('{}')
                shot=root/'screen.png';shot.write_bytes(b'pixels')
                def deliver(_):
                    request=logs/'desktop-request.json'
                    value={'request_sha256':digest(request),'model':'gpt-6.1-sol','result':{'observed':True}}
                    if mutation=='wrong_model':value['model']='other'
                    if mutation=='wrong_request':value['request_sha256']='stale request'
                    if mutation=='changed_image':shot.write_bytes(b'new pixels')
                    if mutation=='bad_result':value['result']=[]
                    (logs/'desktop-response.json').write_text(json.dumps(value))
                read=Path.read_text
                locked=False
                def read_response(path,*args,**kwargs):
                    nonlocal locked
                    if mutation=='locked_once' and path.name=='desktop-response.json' and not locked:
                        locked=True
                        raise PermissionError('publisher handle')
                    return read(path,*args,**kwargs)
                with patch('ach.desktop_bridge.time.sleep',side_effect=deliver),patch.object(Path,'read_text',read_response):
                    if mutation in {'none','locked_once'}:self.assertEqual(respond(root,logs,'gpt-6.1-sol',[shot],'medium',False),{'observed':True})
                    else:
                        with self.assertRaises(HarnessError):respond(root,logs,'gpt-6.1-sol',[shot],'medium',False)
                self.assertEqual(json.loads((logs/'timing.json').read_text())['provider'],'codex_desktop_host')
                self.assertEqual(json.loads((logs/'timing.json').read_text())['completed'],mutation in {'none','locked_once'})
