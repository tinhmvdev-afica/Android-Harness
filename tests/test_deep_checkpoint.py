from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ach.engine import HarnessError, digest
from ach.fresh import deep_queries, load
from ach.integrations import write_json


class DeepCheckpointTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("reference", "analysis", "logs"):
            (self.root / name).mkdir()
        apk = self.root / "reference/original.apk"
        apk.write_bytes(b"apk fixture")
        self.sha = digest(apk)
        self.report = self.root / "analysis/rea-report.json"
        write_json(self.report, {"scope":"static-package-only", "apk_sha256":self.sha, "limitations":[],
            "evidence":{"operation":"inspect_android_package", "evidence_id":"fixture", "subject":{"digest":{"sha256":self.sha}},
                        "normalized_result":{"package_name":"test.app"}}})
        self.config = {"max_queries":4, "rea":{"node":"node","entry":"rea","java":"jdk","jadx":"jar"}}
        self.work = self.root / "analysis/deep-work.json"
        self.assets = Future()
        self.assets.set_result(None)
        self.queries = [dict(operation="method",class_name="test.app.Main",method_name=name,overload_index=0,
                             query="",purpose="inspect") for name in ("start","open","finish")]

    def rpc(self, method, params):
        target = params["arguments"]["method_name"]
        return {"structuredContent":{"operation":"inspect_android_method", "evidence_id":"raw_"+target,
                "subject":{"digest":{"sha256":self.sha}}, "normalized_result":{"body_status":"available"}}}

    def investigate(self, rpc=None):
        return deep_queries(self.root, self.config, rpc or self.rpc, self.assets)

    def test_resume_mid_batch_retries_only_unfinished_query_and_retains_ids(self):
        calls = []
        def flaky(method, params):
            target = params["arguments"]["method_name"]
            calls.append(target)
            if calls == ["start", "open"]:
                raise HarnessError("transport timed out")
            return self.rpc(method, params)

        plans = [{"queries":[self.queries[0], dict(self.queries[0],purpose="duplicate"), *self.queries[1:]],"stop_reason":""},
                 {"queries":[],"stop_reason":"finished"}]
        with patch("ach.fresh.ask",side_effect=plans) as planner:
            with self.assertRaisesRegex(HarnessError,"pending query retained"):
                self.investigate(flaky)
            saved = load(self.work)
            self.assertEqual([r["id"] for r in saved["records"]],["E0001"])
            self.assertNotIn("evidence",saved["records"][0])
            self.assertEqual(saved["pending"],self.queries[1:])
            result = self.investigate(flaky)
            self.assertEqual(self.investigate(flaky),result)
            self.assertEqual(planner.call_count,2)
        self.assertEqual(calls,["start","open","open","finish"])
        self.assertEqual(result["method_evidence_ids"],["E0001","E0002","E0003"])
        self.assertEqual(result["records"][0]["evidence"]["evidence_id"],"raw_start")

    def test_saved_plan_survives_interrupt_and_tampered_raw_or_inputs_stop_before_provider(self):
        def interrupted(*_):
            raise KeyboardInterrupt()
        with patch("ach.fresh.ask",return_value={"queries":self.queries,"stop_reason":""}):
            with self.assertRaises(KeyboardInterrupt):
                self.investigate(interrupted)
        self.assertEqual(load(self.work)["pending"],self.queries)
        with patch("ach.fresh.ask",return_value={"queries":[],"stop_reason":"done"}):
            result = self.investigate()
        with patch("ach.fresh.ask") as planner, patch("ach.fresh.rea_query") as rea:
            self.config["max_queries"] += 1
            with self.assertRaisesRegex(HarnessError,"inputs changed"):
                self.investigate()
            self.config["max_queries"] -= 1
            (self.root / result["records"][0]["path"]).write_text("{}")
            with self.assertRaisesRegex(HarnessError,"Evidence file changed"):
                self.investigate()
            planner.assert_not_called()
            rea.assert_not_called()

    def test_budget_exhaustion_without_bodies_keeps_audit_and_permits_a_new_plan(self):
        self.config["max_queries"] = 1
        with patch("ach.fresh.ask",return_value={"queries":self.queries,"stop_reason":""}):
            def no_body(method, params):
                reply = self.rpc(method,params)
                reply["structuredContent"]["normalized_result"]["body_status"] = "not_available"
                return reply
            with self.assertRaisesRegex(HarnessError,"No method-body"):
                self.investigate(no_body)
            self.assertTrue(list((self.root/"logs").glob("deep-exhausted-*.json")))
            self.assertEqual(self.investigate()["method_evidence_ids"],["E0001"])
