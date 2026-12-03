from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
import zipfile

from ach.assets import CATALOG, REPORT, extract_assets, projection, validate_catalog
from ach.engine import HarnessError, digest
from ach.fresh import deep


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "reference/apks").mkdir(parents=True)
        (self.root / "logs").mkdir()
        self.base = self.root / "reference/original.apk"
        self.split = self.root / "reference/apks/split.apk"
        self.make()

    def make(self, extra=()):
        with zipfile.ZipFile(self.base, "w") as archive:
            for name, data in [("AndroidManifest.xml", b"\x03\x00\x08\x00"), ("assets/items.json", b'[{"id":1,"name":"DO_NOT_UPLOAD_VALUE"}]'),
                               ("assets/list.csv", b"id,label\n1,DO_NOT_UPLOAD_VALUE\n"), ("assets/locked.enc", b"opaque"),
                               ("res/drawable/icon.png", b"\x89PNG\r\n"), ("classes.dex", b"dex"), ("lib/test.so", b"library"),
                               ("META-INF/CERT.RSA", b"signature"), *extra]:
                archive.writestr(name, data)
        with zipfile.ZipFile(self.split, "w") as archive:
            archive.writestr("res/drawable/icon.png", b"\x89PNG\r\n")
            archive.writestr("assets/items.json", b'[{"other":2}]')
        self.config = {"rea": {}, "inputs": [
            {"path": "reference/original.apk", "sha256": digest(self.base), "base": True},
            {"path": "reference/apks/split.apk", "sha256": digest(self.split), "base": False}]}

    def test_base_splits_data_structure_and_raw_provenance(self):
        db = self.root / "seed.db"
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute('CREATE TABLE "exercises" (id INTEGER, title TEXT)')
            connection.execute("INSERT INTO exercises VALUES (1, 'DO_NOT_UPLOAD_VALUE')")
        self.make([("assets/seed.db", db.read_bytes()), ("assets/motion.json", b'{"v":"5","fr":30,"layers":[]}')])
        catalog = extract_assets(self.root, self.config)
        self.assertEqual(catalog, validate_catalog(self.root, self.config))
        entries = catalog["entries"]
        images = [e for e in entries if e["kind"] == "image"]
        self.assertEqual(images[0]["path"], images[1]["path"])
        data = [e for e in entries if e["member"] == "assets/items.json"]
        self.assertNotEqual(data[0]["path"], data[1]["path"])
        self.assertEqual(data[0]["inspection"]["items"], 1)
        self.assertEqual(next(e for e in entries if e["kind"] == "sqlite")["inspection"]["tables"][0]["rows"], 1)
        self.assertTrue(any(e["kind"] == "animation" for e in entries))
        self.assertEqual(catalog["summary"]["excluded"], 3)
        self.assertEqual(catalog["summary"]["skipped"], 0)
        self.assertNotIn("DO_NOT_UPLOAD_VALUE", json.dumps(projection(catalog)))
        self.assertIn(b"DO_NOT_UPLOAD_VALUE", (self.root / data[0]["path"]).read_bytes())
        for entry in entries:
            if entry["status"] == "extracted":
                self.assertEqual(digest(self.root / entry["path"]), entry["sha256"])
        self.assertTrue((self.root / "analysis/asset-selection.json").is_file())
        self.assertTrue((self.root / "reports/asset-selection.md").is_file())
        selection = json.loads((self.root / "analysis/asset-selection.json").read_text(encoding="utf-8"))
        self.assertEqual(selection["catalog_sha256"], digest(self.root / CATALOG))

    def test_unsafe_members_never_escape_and_are_not_claimed_extracted(self):
        symlink = zipfile.ZipInfo("assets/link")
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.make([(p, b"bad") for p in ("../escape", "/absolute", "C:/escape", "assets/../escape")] + [(symlink, b"../escape")])
        catalog = extract_assets(self.root, self.config)
        self.assertEqual(catalog["summary"]["skipped"], 5)
        self.assertFalse(catalog["extraction_complete"])
        self.assertFalse((self.root / "escape").exists())
        self.assertTrue(all(e.get("path", "assets/").startswith("assets/") for e in catalog["entries"]))

    def test_limits_are_explicit_and_small_files_continue(self):
        self.make([("assets/huge.dat", b"x" * 200), ("assets/bad.json", b"{invalid")])
        with patch("ach.assets.MAX_FILE_BYTES", 100), patch("ach.assets.MAX_PARSE_BYTES", 10):
            catalog = extract_assets(self.root, self.config)
        self.assertEqual(catalog["summary"]["skipped"], 1)
        by_name = {e["member"]: e for e in catalog["entries"]}
        self.assertEqual(by_name["assets/bad.json"]["inspection"]["status"], "not_parsed")
        self.assertEqual(by_name["assets/locked.enc"]["inspection"]["status"], "not_decoded")
        self.assertEqual(by_name["res/drawable/icon.png"]["status"], "extracted")

    def test_retry_reuses_verified_files_but_rejects_tampering(self):
        catalog = extract_assets(self.root, self.config)
        first = (self.root / CATALOG).read_bytes()
        self.assertEqual(extract_assets(self.root, self.config), catalog)
        self.assertEqual((self.root / CATALOG).read_bytes(), first)
        index = self.root / "analysis/asset-selection.json"
        guide = self.root / "reports/asset-selection.md"
        expected = index.read_bytes(), guide.read_bytes()
        stale = json.loads(expected[0])
        stale["summary"]["indexed_resources"] = -9
        index.write_text(json.dumps(stale),encoding="utf-8")
        guide.write_bytes(b"\xffinvalid guide")
        extract_assets(self.root, self.config)
        self.assertEqual((index.read_bytes(), guide.read_bytes()), expected)
        target = next(e for e in catalog["entries"] if e["status"] == "extracted")
        (self.root / target["path"]).write_bytes(b"tampered")
        with self.assertRaisesRegex(HarnessError, "Asset evidence changed"):
            extract_assets(self.root, self.config)

    def test_changed_split_and_wrong_base_fail_before_extraction(self):
        self.split.write_bytes(b"changed")
        with self.assertRaisesRegex(HarnessError, "input changed"):
            extract_assets(self.root, self.config)
        self.assertFalse((self.root / CATALOG).exists())
        self.make()
        self.config["inputs"][0]["base"] = False
        self.config["inputs"][1]["base"] = True
        with self.assertRaisesRegex(HarnessError, "differs from REA"):
            extract_assets(self.root, self.config)

    def test_cancel_and_bad_zip_leave_no_success_manifest(self):
        cancel = Event()
        cancel.set()
        with self.assertRaisesRegex(HarnessError, "cancelled"):
            extract_assets(self.root, self.config, cancel)
        self.assertFalse((self.root / CATALOG).exists())
        self.assertFalse(list((self.root / "assets").glob(".extract-*")))
        self.split.write_bytes(b"invalid zip")
        self.config["inputs"][1]["sha256"] = digest(self.split)
        with self.assertRaisesRegex(HarnessError, "extraction failed"):
            extract_assets(self.root, self.config)
        self.assertFalse((self.root / CATALOG).exists())
        self.assertTrue(any("failed:" in p.read_text() for p in (self.root / "logs").glob("assets-*.log")))

    def test_deep_runs_concurrently_and_joins_both_before_success(self):
        extractor_started, rea_started = Event(), Event()
        real_extract = extract_assets
        def worker(root, config, cancel):
            extractor_started.set()
            self.assertTrue(rea_started.wait(3), "REA never overlapped extraction")
            return real_extract(root, config, cancel)
        def queries(*args):
            self.assertTrue(extractor_started.wait(3), "Extraction never overlapped REA")
            rea_started.set()
            return {"apk_sha256": digest(self.base), "records": []}
        with patch("ach.fresh.extract_assets", side_effect=worker), patch("ach.fresh.rea_session", return_value=nullcontext(None)), patch("ach.fresh.deep_queries", side_effect=queries):
            deep(self.root, self.config)
        output = json.loads((self.root / "analysis/deep.json").read_text())
        self.assertEqual(output["assets"]["sha256"], digest(self.root / CATALOG))
        self.assertTrue((self.root / REPORT).is_file())

    def test_background_failure_blocks_deep_output(self):
        with patch("ach.fresh.extract_assets", side_effect=HarnessError("disk failure")), patch("ach.fresh.rea_session", return_value=nullcontext(None)), patch("ach.fresh.deep_queries", return_value={}):
            with self.assertRaisesRegex(HarnessError, "disk failure"):
                deep(self.root, self.config)
        self.assertFalse((self.root / "analysis/deep.json").exists())

    def test_rea_failure_cancels_worker_and_preserves_original_error(self):
        cancelled = Event()
        def worker(root, config, cancel):
            self.assertTrue(cancel.wait(3))
            cancelled.set()
            raise HarnessError("worker cancelled")
        with patch("ach.fresh.extract_assets", side_effect=worker), patch("ach.fresh.rea_session", return_value=nullcontext(None)), patch("ach.fresh.deep_queries", side_effect=HarnessError("REA failed")):
            with self.assertRaisesRegex(HarnessError, "REA failed"):
                deep(self.root, self.config)
        self.assertTrue(cancelled.is_set())
        self.assertFalse((self.root / "analysis/deep.json").exists())


if __name__ == "__main__":
    unittest.main()
