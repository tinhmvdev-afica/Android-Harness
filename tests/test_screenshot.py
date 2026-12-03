import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib


@unittest.skipUnless(os.name == 'nt', 'System.Drawing capture adapter is Windows-only')
class ScreenshotTests(unittest.TestCase):
    def test_fingerprint_excludes_only_reported_system_bars_and_detects_app_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            helper = root/'compress.ps1'
            helper.write_text("Add-Type -AssemblyName System.Drawing\n[IO.File]::WriteAllBytes($env:APK_ANALYSIS_SHOT_OUTPUT,[byte[]](255,216))")
            script = (Path(__file__).resolve().parents[1]/'ach/compress_shot.ps1').read_text(encoding='utf-8')
            fingerprints = []
            for index in range(3):
                def chunk(kind, payload):
                    return struct.pack('>I',len(payload))+kind+payload+struct.pack('>I',zlib.crc32(kind+payload))
                rows = [b'\x00'+bytes([index if y==0 or index==2 else 0, 100, 200, 255])*10 for y in range(20)]
                png = b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',10,20,8,6,0,0,0))
                source = root/f'{index}.png'
                source.write_bytes(png+chunk(b'IDAT',zlib.compress(b''.join(rows)))+chunk(b'IEND',b''))
                env = dict(os.environ,APK_ANALYSIS_COMPRESS_HELPER=str(helper),APK_ANALYSIS_SHOT_INPUT=str(source),
                    APK_ANALYSIS_SHOT_OUTPUT=str(root/f'{index}.jpg'),APK_ANALYSIS_APP_FRAME='[0,2,10,18]')
                result = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],env=env,
                    capture_output=True,check=True,timeout=20)
                fingerprint = json.loads(result.stdout.decode('utf-8-sig'))
                self.assertTrue(fingerprint['sha256'], fingerprint)
                self.assertRegex(fingerprint['sha256'],r'^[a-f0-9]{64}$')
                fingerprints.append(fingerprint['sha256'])
            self.assertEqual(fingerprints[0],fingerprints[1])
            self.assertNotEqual(fingerprints[0],fingerprints[2])


if __name__ == '__main__':
    unittest.main()
