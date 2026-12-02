"""验证续跑只追加缺失位置，包括同一题的不同重复编号。"""
import copy
import hashlib
import unittest
from unittest.mock import patch

import iq
from test_iq_history_cache import sample_run


class ResumeTests(unittest.TestCase):
    def test_adjust_parameters_and_continue_cancelled_and_missing_cells(self):
        """停止留下的取消项原地替换，空位追加，两者都使用新预算，旧答案保持原文。"""
        data = sample_run()
        endpoint = "https://example.invalid/v1"
        data["configurations"][0]["endpoint_sha256"] = hashlib.sha256(endpoint.encode()).hexdigest()
        data.update(options={"repeats": 3, "concurrency": 1, "timeout_seconds": 60, "max_tokens": 512},
                    total=3, done=2, status="cancelled", seed=7)
        original = copy.deepcopy(data["results"][0])
        data["results"].append(dict(original, repeat=2, status="cancelled", response_ok=False))
        changes = {"concurrency": 2, "timeout_seconds": 120, "max_tokens": 1024}
        request = dict(run_id=data["run_id"], request_id="b" * 32, scope="remaining", options=changes)
        cfg = {"sites": [{"name": "site", "base_url": endpoint}]}
        with (patch.dict(iq._RUNS, {}, clear=True), patch.object(iq, "get", return_value=data) as get,
              patch.object(iq, "history", return_value=[]), patch.object(iq.iq_tasks, "manifest", return_value={"grader_version": None}),
              patch.object(iq.Run, "save"), patch.object(iq.Run, "snapshot")):
            with patch.object(iq.threading.Thread, "start") as start:
                iq.retry_failed(cfg, request)
                run = iq._RUNS[data["run_id"]]
                get.return_value = run.data
                with self.assertRaisesRegex(ValueError, "同一请求"):
                    iq.retry_failed(cfg, dict(request, options=dict(changes, concurrency=4)))
                start.assert_called_once()
            with patch.object(iq, "_attempt", side_effect=lambda cfg, model, question, repeat, opts, stop:
                              dict(original, repeat=repeat, reason="fixture")) as attempt:
                self.assertFalse(iq._execute_round(run))
            self.assertEqual({call.args[3] for call in attempt.call_args_list}, {2, 3})
            self.assertTrue(all(call.args[4] == dict(changes, repeats=3) for call in attempt.call_args_list))
            self.assertEqual(run.data["initial_options"], data["options"])
            self.assertEqual(run.data["results"][0], original)
            self.assertEqual((run.data["done"], run.data["status"]), (3, "completed"))

    def test_resume_keeps_recorded_positions_and_replays_idempotently(self):
        """原有错答和取消项都保留，重复提交同一请求只启动一次。"""
        data = sample_run()
        endpoint = "https://example.invalid/v1"
        data["configurations"][0]["endpoint_sha256"] = hashlib.sha256(endpoint.encode()).hexdigest()
        data.update(options={"repeats": 3, "concurrency": 1}, total=3, done=2, status="cancelled", seed=7)
        data["results"].append(dict(data["results"][0], repeat=2, status="cancelled", response_ok=False))
        original = copy.deepcopy(data["results"])
        request = {"run_id": data["run_id"], "request_id": "b" * 32, "scope": "unexecuted"}
        cfg = {"sites": [{"name": "site", "base_url": endpoint}]}
        with (patch.dict(iq._RUNS, {}, clear=True), patch.object(iq, "get", return_value=data) as get,
              patch.object(iq, "history", return_value=[]), patch.object(iq.iq_tasks, "manifest", return_value={"grader_version": None}),
              patch.object(iq.Run, "save"), patch.object(iq.Run, "snapshot")):
            with patch.object(iq.threading.Thread, "start") as start:
                iq.retry_failed(cfg, request)
                run = iq._RUNS[data["run_id"]]
                get.return_value = run.data
                iq.retry_failed(cfg, request)
                start.assert_called_once()
            self.assertEqual(run.data["retry"]["targets"], [["site", "model", "q1", 3]])
            with patch.object(iq, "_attempt", return_value=dict(original[0], repeat=3, reason="fixture")) as attempt:
                self.assertFalse(iq._execute_round(run))
            attempt.assert_called_once()
            self.assertEqual(run.data["results"][:2], original)
            self.assertEqual((run.data["done"], run.data["retry"]["done"]), (3, 1))
            with self.assertRaisesRegex(ValueError, "没有未执行项"):
                iq.retry_failed(cfg, dict(request, request_id="c" * 32))
