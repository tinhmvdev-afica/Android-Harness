import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Timer
import time
import unittest
from unittest.mock import Mock, patch
import zipfile

from ach.apktool import run, settings
from ach.assets import CATALOG, REPORT, extract_assets, projection, validate_catalog
from ach.engine import HarnessError, digest


class ApktoolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'reference/apks').mkdir(parents=True)
        self.sources = [self.root / 'reference/original.apk', self.root / 'reference/apks/split_config.vi.apk']
        for path in self.sources:
            with zipfile.ZipFile(path, 'w') as apk:
                apk.writestr('AndroidManifest.xml', b'\x03\x00\x08\x00')
                apk.writestr('res/layout/main.xml', b'\x03\x00\x08\x00')
                apk.writestr('resources.arsc', b'resource table')
        jar = self.root / 'apktool.jar'
        jar.write_bytes(b'fixture')
        self.config = {'inputs': [{'path':p.relative_to(self.root).as_posix(), 'sha256':digest(p), 'base':n==0} for n,p in enumerate(self.sources)]}
        self.tool = {'jar':str(jar),'sha256':digest(jar),'java':sys.executable}

    def fake_run(self, command, root, log, cancel=None, timeout=600):
        if '--version' in command:
            log.write_text('3.0.3\n')
            return
        self.assertIn('--no-src', command)
        self.assertIn('--no-assets', command)
        self.assertNotIn('--force', command)
        self.assertTrue(Path(command[command.index('-p')+1]).is_relative_to(root))
        output = Path(command[command.index('-o')+1])
        self.assertFalse(output.exists())
        (output / 'res/layout').mkdir(parents=True)
        (output / 'res/values-vi').mkdir()
        (output / 'original').mkdir()
        (output / 'AndroidManifest.xml').write_text('<manifest package="example"/>')
        (output / 'res/layout/main.xml').write_text('<LinearLayout/>')
        (output / 'res/values-vi/strings.xml').write_text('<resources><string name="label">DO_NOT_UPLOAD_VALUE</string></resources>')
        (output / 'original/AndroidManifest.xml').write_bytes(b'\x03\x00\x08\x00')
        log.write_text('W: Unresolved resource reference: 0x7f001234\n' if command[-1].endswith('original.apk') else 'I: decoded\n')

    def decode(self):
        self.config['apktool'] = self.tool
        with patch('ach.apktool.run', side_effect=self.fake_run) as runner:
            catalog = extract_assets(self.root, self.config)
        return catalog, runner

    def test_decodes_every_apk_separately_and_binds_original_and_derived_files(self):
        catalog, runner = self.decode()
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(catalog['schema_version'], 2)
        self.assertEqual(catalog['summary']['parsed_xml'], 6)
        self.assertEqual(catalog['summary']['xml_warnings'], 1)
        self.assertFalse(catalog['xml_decoding']['complete'])
        runs = catalog['xml_decoding']['runs']
        self.assertEqual([r['status'] for r in runs], ['partial', 'complete'])
        values = [e for e in catalog['decoded'] if 'strings.xml' in e['member']]
        self.assertEqual(len(values), 2)
        self.assertNotEqual(values[0]['path'], values[1]['path'])
        self.assertTrue(all(e['source_member']=='resources.arsc' for e in values))
        self.assertTrue(all(e['source_ids'] for e in catalog['decoded']))
        self.assertFalse(any(e['member'].startswith('original/') for e in catalog['decoded']))
        self.assertNotIn('DO_NOT_UPLOAD_VALUE', json.dumps(projection(catalog)))
        self.assertIn('XML đã giải mã', (self.root/REPORT).read_text(encoding='utf-8'))
        self.assertEqual(validate_catalog(self.root, self.config), catalog)
        with patch('ach.apktool.run') as cached:
            self.assertEqual(extract_assets(self.root, self.config), catalog)
        cached.assert_not_called()

    def test_upgrade_keeps_raw_files_and_rejects_changed_decoded_xml(self):
        raw = extract_assets(self.root, self.config)
        original_paths = [e['path'] for e in raw['entries']]
        catalog, _ = self.decode()
        self.assertEqual(original_paths, [e['path'] for e in catalog['entries']])
        target = self.root / catalog['decoded'][0]['path']
        target.write_text('<changed/>')
        with self.assertRaisesRegex(HarnessError, 'Asset evidence changed'):
            validate_catalog(self.root, self.config)

    def test_failed_upgrade_does_not_publish_partial_catalog_or_replace_report(self):
        extract_assets(self.root, self.config)
        before = [(self.root/p).read_bytes() for p in (CATALOG, REPORT)]
        self.config['apktool'] = self.tool
        def fail_split(command, *args, **kwargs):
            if command[-1].endswith('split_config.vi.apk'):
                raise HarnessError('split decode failed')
            return self.fake_run(command, *args, **kwargs)
        with patch('ach.apktool.run', side_effect=fail_split), self.assertRaisesRegex(HarnessError,'split decode failed'):
            extract_assets(self.root, self.config)
        self.assertEqual(before, [(self.root/p).read_bytes() for p in (CATALOG, REPORT)])

    def test_invalid_xml_is_kept_as_partial_not_claimed_readable(self):
        def invalid(command, *args, **kwargs):
            self.fake_run(command, *args, **kwargs)
            if 'd' in command:
                output = Path(command[command.index('-o')+1])
                (output/'res/layout/main.xml').write_text('<broken>')
        self.config['apktool'] = self.tool
        with patch('ach.apktool.run', side_effect=invalid):
            catalog = extract_assets(self.root, self.config)
        self.assertEqual(catalog['summary']['decoded_xml'], 6)
        self.assertEqual(catalog['summary']['parsed_xml'], 4)
        self.assertFalse(catalog['xml_decoding']['complete'])

    def test_changed_jar_or_unsafe_archive_blocks_before_external_command(self):
        self.config['apktool'] = self.tool
        Path(self.tool['jar']).write_bytes(b'changed')
        with patch('ach.apktool.run') as runner, self.assertRaisesRegex(HarnessError,'JAR changed'):
            extract_assets(self.root, self.config)
        runner.assert_not_called()
        self.tool['sha256'] = digest(Path(self.tool['jar']))
        with zipfile.ZipFile(self.sources[1], 'a') as apk:
            apk.writestr('../escape.xml', '<x/>')
        self.config['inputs'][1]['sha256'] = digest(self.sources[1])
        with patch('ach.apktool.run') as runner, self.assertRaisesRegex(HarnessError,'Unsafe'):
            extract_assets(self.root, self.config)
        runner.assert_not_called()

    def test_missing_tool_is_actionable_and_explicit_path_is_pinned(self):
        java_root = self.root/'jdk'
        (java_root/'bin').mkdir(parents=True)
        (java_root/'bin'/('java.exe' if os.name=='nt' else 'java')).write_bytes(b'java')
        rea = {'java':str(java_root),'jadx':str(self.root/'other.jar')}
        with patch('ach.apktool.os.environ', {'ACH_APKTOOL_JAR': str(self.root/'missing.jar')}):
            with self.assertRaisesRegex(HarnessError,'--apktool-jar'): settings(rea)
        result = settings(rea, self.tool['jar'])
        self.assertEqual(result['sha256'], self.tool['sha256'])

    def test_timeout_and_cancellation_stop_owned_process(self):
        command = [sys.executable,'-c','import time; time.sleep(30)']
        started = time.monotonic()
        with self.assertRaisesRegex(HarnessError,'timeout'):
            run(command, self.root, self.root/'timeout.log', timeout=0.3)
        cancel = Event()
        timer = Timer(0.3, cancel.set)
        timer.start()
        try:
            with self.assertRaisesRegex(HarnessError,'cancelled'):
                run(command, self.root, self.root/'cancel.log', cancel=cancel, timeout=5)
        finally:
            timer.cancel()
            timer.join()
        self.assertLess(time.monotonic()-started, 5)

    def test_cli_will_not_upgrade_catalog_bound_to_completed_analysis(self):
        from ach.cli import main
        extract_assets(self.root, self.config)
        before = digest(self.root / CATALOG)
        (self.root/'state.sqlite3').touch()
        (self.root/'.ach.lock').write_bytes(b'0')
        config_path = self.root/'reference/fresh.json'
        config_path.write_text(json.dumps(dict(self.config, rea={})))
        project = Mock()
        project.workflow.return_value = [{'id':'rea-deep','command':['python','--sha256',digest(config_path)],'outputs':[CATALOG]}]
        project.rows.return_value = [{'state':'COMPLETED'}]
        with patch('ach.cli.Project',return_value=project), patch('ach.apktool.settings',return_value=self.tool), patch('ach.apktool.run') as runner:
            self.assertEqual(main(['extract-assets',str(self.root)]), 1)
        runner.assert_not_called()
        self.assertEqual(digest(self.root / CATALOG), before)

    def test_catalog_publish_failure_restores_previous_report(self):
        from ach.assets import publish
        catalog = extract_assets(self.root, self.config)
        before = [(self.root/p).read_bytes() for p in (CATALOG, REPORT)]
        original_replace = Path.replace
        def fail_catalog(path, target):
            if path.name == 'assets.json.tmp':
                raise OSError('catalog commit failed')
            return original_replace(path, target)
        catalog['limits'] = ['New report which must not replace the existing report on failure']
        with patch.object(Path, 'replace', fail_catalog), self.assertRaisesRegex(OSError, 'commit failed'):
            publish(self.root, catalog)
        self.assertEqual(before, [(self.root/p).read_bytes() for p in (CATALOG, REPORT)])


if __name__ == '__main__':
    unittest.main()
