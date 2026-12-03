import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ach.engine import HarnessError
from ach.integrations import codex_process
from ach.process import capture_tree


class ProcessCaptureTests(unittest.TestCase):
    def test_capture_tree_keeps_json_stdout_separate_and_passes_environment(self):
        result=capture_tree([sys.executable,'-c',"import os,sys;print(os.environ['ACH_CAPTURE_FIXTURE']);print('diagnostic',file=sys.stderr)"],
            timeout=10,env=dict(os.environ,ACH_CAPTURE_FIXTURE='json-output'))
        self.assertEqual(result.returncode,0)
        self.assertEqual(result.stdout.strip(),b'json-output')
        self.assertEqual(result.stderr.strip(),b'diagnostic')

    def test_hung_codex_that_never_reads_large_stdin_cannot_escape_the_deadline(self):
        with tempfile.TemporaryDirectory() as folder, (Path(folder)/'stdout.log').open('wb') as out, (Path(folder)/'stderr.log').open('wb') as err:
            started=time.monotonic()
            with self.assertRaisesRegex(HarnessError,'deadline'):
                codex_process([sys.executable,'-c','import time;time.sleep(30)'],input=b'x'*250_000,
                    stdout=out,stderr=err,timeout=0.3)
            self.assertLess(time.monotonic()-started,5)

    def test_capture_tree_cleans_up_after_timeout(self):
        started=time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            capture_tree([sys.executable,'-c','import time;time.sleep(30)'],timeout=0.3)
        self.assertLess(time.monotonic()-started,5)


if __name__=='__main__':
    unittest.main()
