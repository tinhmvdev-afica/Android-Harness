import json
from pathlib import Path
import sys
import tempfile
import unittest

from ach.engine import HarnessError
from ach.rea_session import rea_session


class ReaSessionTests(unittest.TestCase):
    def test_one_connection_reuses_server_state_and_closes_on_error_or_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server = root / 'server.py'
            server.write_text('''import json,sys
count=0
print('', flush=True)
print('JVM startup warning', flush=True)
for line in sys.stdin:
 message=json.loads(line)
 if 'id' not in message:continue
 count+=1
 name=message.get('params',{}).get('name')
 if name=='silent':continue
 reply={'jsonrpc':'2.0','id':message['id']}
 if name=='fail':reply['error']={'code':-1,'message':'expected failure'}
 else:reply['result']={'count':count,'method':message['method']}
 print(json.dumps(reply),flush=True)
''', encoding='utf-8')
            config = {'node':sys.executable,'entry':str(server),'java':'fixture','jadx':'fixture'}
            with rea_session(config, root/'session') as rpc:
                self.assertEqual(rpc('tools/call', {'name':'one'})['count'], 2)
                self.assertEqual(rpc('tools/call', {'name':'two'})['count'], 3)
                with self.assertRaisesRegex(HarnessError, 'expected failure'):
                    rpc('tools/call', {'name':'fail'})
                with self.assertRaisesRegex(HarnessError, 'not replayed'):
                    rpc('tools/call', {'name':'silent'}, timeout=0.05)
                with self.assertRaisesRegex(HarnessError, 'request not sent'):
                    rpc('tools/call', {'name':'after_timeout'})
            self.assertTrue((root/'session/stderr.log').exists())
            self.assertIn('JVM startup warning',(root/'session/stdout-noise.log').read_text())


if __name__ == '__main__':
    unittest.main()
