"""用本机 SSE 站点验证协议、进程边界和历史，不访问外部模型。"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import agent_probe as agent
import codex_probe
import llm
from performance_archive import ProbeArchive


class Site(BaseHTTPRequestHandler):
    """按请求的原生协议产生工具调用或 Java 回复。"""

    def do_POST(self):
        """只有约定的三个 API 可成功；模拟真实分片和可能带私有内容的错误页。"""
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, body))
        self.server.session_ids.append(self.headers.get("session_id"))
        if body["model"] == "blocked":
            self.send_error(403, "private-error")
            return
        turns = body.get("input", body.get("messages"))
        action = re.search(r"Use workspace action (\w+) now", str(turns[-1]))
        step = action.group(1) if action else None
        arguments = json.dumps({"action": step, "value": ">=" if step == "patch" else ""})
        answer = "class Expiry {} @Test void boundary() {}"
        call = {"name": "workspace", "arguments": arguments}
        if self.path == "/v1/responses":
            usage = {"input_tokens": 650, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 40}}
            events = [{"type": "response.function_call_arguments.delta", "delta": arguments} if step else
                      {"type": "response.output_text.delta", "delta": answer},
                      {"type": "response.completed", "response": {"status": "completed", "usage": usage,
                       "output": [{"type": "function_call", "call_id": "call_1", **call}] if step else []}}]
        elif self.path == "/v1/messages":
            events = [{"type": "message_start", "message": {"usage": {"input_tokens": 610, "cache_read_input_tokens": 40}}}]
            if step:
                events.append({"type": "content_block_start", "content_block": {"type": "tool_use", "name": "workspace", "id": "call_1"}})
            events.extend([{"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": arguments}
                            if step else {"type": "text_delta", "text": answer}},
                           {"type": "message_delta", "delta": {"stop_reason": "tool_use" if step else "end_turn"},
                            "usage": {"output_tokens": 10}}, {"type": "message_stop"}])
        elif self.path == "/v1/chat/completions":
            delta = {"tool_calls": [{"id": "call_1", "index": 0, "function": call}]} if step else {"content": answer}
            events = [{"choices": [{"delta": delta, "finish_reason": "tool_calls" if step else "stop"}]},
                      {"choices": [], "usage": {"prompt_tokens": 650, "completion_tokens": 10,
                       "prompt_tokens_details": {"cached_tokens": 40}}}, "[DONE]"]
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            data = event if isinstance(event, str) else json.dumps(event)
            self.wfile.write(f"data: {data}\n\n".encode())

    def log_message(self, format, *args):
        """不输出测试 HTTP 日志。

        @param format 框架日志模板
        @param args 未使用的请求详情
        """


class AgentTests(unittest.TestCase):
    """所有写入使用隔离目录，所有请求指向测试服务器。"""

    def setUp(self):
        """启动只监听环回地址的模拟站点，结束后回收服务及临时归档。"""
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.site.calls = []
        self.site.session_ids = []
        self.addCleanup(self.site.server_close)
        threading.Thread(target=self.site.serve_forever, daemon=True).start()
        self.addCleanup(self.site.shutdown)
        self.connection = {"base_url": f"http://127.0.0.1:{self.site.server_port}/v1", "api_key": "private-key"}
        self.probe = codex_probe.Probe(Path(self.folder.name) / "current.json")

    def execute(self, mode, model="fixture"):
        """通过正式调度器发起一次受限测试，超时即取消，不在本机留下任务。

        @param mode 完整协议及档位标识
        @param model 本地站点的正常或失败模型
        @return 本次唯一的模型结果行
        """
        with patch.object(self.probe, "_catalog", return_value=(self.connection, [model], None)):
            self.probe.start(model, mode, "fake")
        deadline = time.monotonic() + 30
        while self.probe.busy() and time.monotonic() < deadline:
            time.sleep(.01)
        if self.probe.busy():
            self.probe.cancel()
            self.fail("local simulation timed out")
        return self.probe.snapshot()["rows"][0]

    def test_light_protocols(self):
        """三条路径分别往返四轮，验证真实回执、输入及缓存、正文和工具的不同计时。"""
        for wire, endpoint in (("responses", "responses"), ("chat", "chat/completions"), ("messages", "messages")):
            with self.subTest(wire=wire):
                self.site.calls.clear()
                row = self.execute("agent_light_" + wire)
                self.assertEqual(row["status"], "success", row)
                self.assertEqual([path for path, _ in self.site.calls], ["/v1/" + endpoint] * 4)
                self.assertIn("call_1", json.dumps(self.site.calls[-1]))
                metrics = row["metrics"]
                self.assertEqual(metrics["input_tokens"], 2600)
                self.assertEqual(metrics["cached_input_tokens"], 160)
                self.assertIsNone(metrics["samples"][0]["ttft_seconds"])
                self.assertIsNone(metrics["samples"][-1]["action_seconds"])
                self.assertIsNotNone(metrics["ttft_seconds"])
                final = metrics["samples"][-1]
                self.assertAlmostEqual(metrics["end_to_end_tokens_per_second"], final["output_tokens"] / final["response_seconds"])
                self.assertNotIn("private-key", json.dumps(row))
                self.assertNotIn("SessionPolicy", json.dumps(row))
                self.assertNotIn("call_1", json.dumps(row))

    def test_heavy_and_restart(self):
        """重度全程跑过多档上下文、缓存追问和修复验收；重启后不混入普通吞吐榜。"""
        row = self.execute("agent_heavy_responses")
        self.assertEqual(row["status"], "success", row)
        self.assertEqual(row["metrics"]["passed"], 26)
        self.assertEqual(len(self.site.calls), 26)
        self.assertIn("3 boundary tests passed", json.dumps(self.site.calls[-1]))
        self.assertEqual([size for _, size, _ in agent.plan("extended")].count(128), 3)
        restored = ProbeArchive(Path(self.folder.name) / "performance-runs")
        self.assertEqual(restored.listing()["total"], 0)
        result = restored.listing(profile="agent_heavy_responses", days="1")["items"][0]
        self.assertEqual(result["success"], 1)
        self.assertIsNotNone(result["metrics"]["ttft_seconds"])
        self.assertIsNotNone(result["metrics"]["end_to_end_tokens_per_second"])
        self.assertIsNone(result["metrics"]["p95_seconds"])
        self.assertEqual(restored.listing(profile="agent_light_responses")["total"], 0)

    def test_gradient_reuses_responses_cache_key(self):
        """输入梯度固定 Responses、会话缓存键和 8K 前缀，并逐档记录结果。"""
        row = self.execute("agent_gradient_responses")
        self.assertEqual(row["status"], "success", row)
        self.assertEqual(len(self.site.calls), 7)
        self.assertEqual([path for path, _ in self.site.calls], ["/v1/responses"] * 7)
        keys = {body["prompt_cache_key"] for _, body in self.site.calls}
        self.assertEqual(len(keys), 1)
        self.assertTrue(next(iter(keys)).startswith("pelican-input-gradient-v1-"))
        self.assertEqual(set(self.site.session_ids), keys)
        self.assertTrue(all(body["reasoning"] == {"effort": "high"} for _, body in self.site.calls))
        prefixes = [body["input"][0]["content"] for _, body in self.site.calls]
        self.assertEqual(len(set(prefixes)), 1)
        self.assertEqual(len(row["metrics"]["gradient"]), 7)
        self.assertEqual([point["size"] for point in row["metrics"]["gradient"]],
                         [8, 16, 32, 64, 96, 128, 160])

    def test_old_archive_reuses_valid_text_measurements(self):
        """旧批次可回算正文速度；失败轮次、工具轮次和缺失用量不参与 Token/s。"""
        samples = [
            {"step": "text", "ok": True, "ttft_seconds": 2, "output_tokens": 200, "response_seconds": 8},
            {"step": "text", "ok": True, "ttft_seconds": 4, "output_tokens": None, "response_seconds": 1},
            {"step": "read", "ok": True, "ttft_seconds": 0.1, "output_tokens": 200, "response_seconds": 1},
            {"step": "text", "ok": False, "ttft_seconds": 0.1, "output_tokens": 200, "response_seconds": 1},
        ]
        archive = ProbeArchive()
        archive.record({"id": "a" * 32, "started_at": time.time(), "concurrency": 1,
                        "mode": "agent_heavy_chat", "status": "completed", "rows": [
                            {"model": "m", "site": "s", "status": "failed", "metrics": {"samples": samples}}]})
        metrics = archive.get("a" * 32)["rows"][0]["metrics"]
        self.assertEqual(metrics["ttft_seconds"], 3)
        self.assertEqual(metrics["end_to_end_tokens_per_second"], 25)
        ranked = archive.listing(profile="agent_heavy_chat")["items"][0]
        self.assertEqual(ranked["metrics"]["end_to_end_tokens_per_second"], 25)
        self.assertEqual((ranked["count"], ranked["success"]), (1, 0))

    def test_bad_request_stops_and_redacts(self):
        """权限错误不重试，保留失败样本但不带错误页；失败也进入分母。"""
        row = self.execute("agent_heavy_chat", "blocked")
        self.assertEqual(row["reason"], "HTTP 403")
        self.assertEqual(len(self.site.calls), 1)
        self.assertNotIn("private-error", json.dumps(row))
        result = self.probe.archive.listing(profile="agent_heavy_chat")["items"][0]
        self.assertEqual((result["count"], result["success"]), (1, 0))

    def test_bad_tool_and_interrupted_stream(self):
        """拒绝错误边界、缺失流结束和截断。"""
        with self.assertRaisesRegex(llm.LLMError, "未通过"):
            agent.apply_step("test", {"action": "test", "value": ""}, ">")
        for lines in ([], [b'data: {"choices":[{"delta":{"content":"text"},"finish_reason":"length"}]}', b"data: [DONE]"]):
            with self.assertRaises(llm.LLMError):
                agent.parse_stream(lines, "chat", True, time.monotonic())

    def test_retry_and_cancel(self):
        """重试保留首试失败，占用实际请求次数；收到取消后不再调度下一步。"""
        stop = threading.Event()
        response = {"metrics": {"action_seconds": 1}, "args": {"action": "read", "value": ""}, "call_id": "call"}
        with patch.object(agent, "plan", return_value=[("边界修复", 4, "read")]), \
                patch.object(llm, "_cancellable_chat", side_effect=[llm.LLMError("HTTP 503"), response]), \
                patch.object(stop, "wait", return_value=False):
            status, _, metrics = agent.run(self.connection, "fixture", "agent_heavy_chat", "id", stop, lambda data: None)
            self.assertEqual(status, "success")
            self.assertEqual((metrics["attempts"], metrics["first_passed"], metrics["retries"]), (2, 0, 1))
        with patch.object(llm, "_cancellable_chat", return_value=response) as worker:
            status, _, _ = agent.run(self.connection, "fixture", "agent_light_chat", "id", stop,
                                     lambda data: stop.set() if data["attempts"] else None)
            self.assertEqual(status, "cancelled")
            self.assertEqual(worker.call_count, 1)

    def test_validation(self):
        """拒绝失控并发、动态全选和未支持的官方登录态，且不读取站点目录。"""
        with patch.object(self.probe, "_catalog") as catalog:
            for model, site, limit in (("fixture", "fake", 5), ("all", "fake", 1),
                                       ("fixture", codex_probe.codex_channel.SITE, 1)):
                with self.assertRaises(ValueError):
                    self.probe.start(model, "agent_heavy_chat", site, limit)
            catalog.assert_not_called()
