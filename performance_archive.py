"""基础榜保留最近有效长输出；编程榜按协议和负载分组，保留失败与取消。"""
import copy
import json
import math
from pathlib import Path
import re
import statistics
import threading
import time

from agent_probe import PROFILES, gradient_performance, text_performance


def agent_summary(rows, gradient=False):
    """按同一档位、协议、并发、站点和模型统计；未通过的轨迹不参与耗时分位数。

    @param rows 最近在前的已结束记录，包括部分失败、重试与用户取消
    @return 完整轨迹耗时和通过次数；未完成样本仍可从历史展开
    """
    valid = [row for row in rows if row["status"] != "cancelled"]
    passed = [row for row in valid if row["status"] == "success"]
    totals = sorted(row["metrics"]["total_seconds"] for row in passed)
    actions = [row["metrics"]["action_seconds"] for row in passed if row["metrics"].get("action_seconds") is not None]
    # 部分轨迹也可能有有效的正文测量；保留速度，但仍按未通过统计整条轨迹。
    texts = text_performance([sample for row in valid for sample in (row.get("metrics") or {}).get("samples", [])])
    # 样本少时不用最大值冒充有代表性的尾延迟。取消单列，不计为服务故障。
    metrics = {"total_seconds": statistics.median(totals) if totals else None,
               "p95_seconds": totals[math.ceil(len(totals) * .95) - 1] if len(totals) >= 20 else None,
               "action_seconds": statistics.median(actions) if actions else None, **texts}
    if gradient:
        metrics["gradient"] = gradient_performance(
            [sample for row in valid for sample in (row.get("metrics") or {}).get("samples", [])])
    return {**rows[0], "attempts": len(rows), "count": len(valid), "success": len(passed),
            "latest_status": rows[0]["status"], "within_60": sum(value <= 60 for value in totals),
            "metrics": metrics}


class ProbeArchive:
    """独立于当前任务的历史存储，沿用项目的原子 JSON 文件保存方式。"""

    def __init__(self, directory=None):
        """只读加载归档；由实际启动的服务单独处理重启中断，导入模块不会改写记录。

        Args:
            directory: 服务端固定目录；None 只保存在内存，供隔离测试使用。
        """
        self.directory = Path(directory) if directory else None
        self.lock = threading.RLock()
        self.runs = {}
        self.error = None
        if self.directory and self.directory.exists():
            for path in self.directory.glob("*.json"):
                try:
                    run = self._normalize(json.loads(path.read_text(encoding="utf-8")))
                    self.runs[run["id"]] = run
                except (OSError, ValueError, TypeError):
                    # 一份损坏的文件不能隐藏其余历史，但也不能悄悄宣称全部加载成功。
                    self.error = "部分历史记录无法读取，原文件已保留"

    def interrupt_incomplete(self):
        """仅在服务启动且端口绑定成功后调用，将遗留在途记录标为中断而不重发请求。"""
        with self.lock:
            for snapshot in list(self.runs.values()):
                if snapshot["status"] not in ("running", "stopping"):
                    continue
                run = copy.deepcopy(snapshot)
                run.update(status="cancelled", finished_at=time.time())
                for row in run["rows"]:
                    if row.get("status") in ("running", "queued"):
                        row.update(status="cancelled", reason="服务重启，检测已中断")
                self.record(run)

    @staticmethod
    def _normalize(snapshot):
        """校验导入结构并只保留测试元数据，正文和连接配置不能进入历史。

        Args:
            snapshot: 当前任务或旧版导出的 JSON 对象。
        Returns:
            独立副本；缺少合法批次 ID、状态或模型行时抛出 ValueError。
        """
        if (not isinstance(snapshot, dict) or not re.fullmatch(r"[a-f0-9]{32}", str(snapshot.get("id", "")))
                or snapshot.get("status") not in ("running", "stopping", "completed", "cancelled")
                or not isinstance(snapshot.get("rows"), list)
                or type(snapshot.get("started_at")) not in (int, float)
                or not math.isfinite(snapshot["started_at"])):
            raise ValueError("无效的性能测试记录")
        run = {key: copy.deepcopy(snapshot[key]) for key in (
            "id", "status", "mode", "site", "sites", "started_at", "finished_at", "concurrency", "timeout_seconds"
        ) if key in snapshot}
        run["mode"] = run.get("mode") or "capacity"
        run["rows"] = []
        for row in snapshot["rows"]:
            if (not isinstance(row, dict) or not isinstance(row.get("model"), str)
                    or not isinstance(row.get("site") or run.get("site") or "未记录站点", str)
                    or (row.get("metrics") is not None and not isinstance(row["metrics"], dict))):
                raise ValueError("无效的模型测试记录")
            item = {key: copy.deepcopy(row[key]) for key in (
                "site", "model", "status", "events", "capacity_detected", "metrics", "transport",
                "reason", "response_model", "started_at", "finished_at", "duration_seconds", "recovery_seconds"
            ) if key in row}
            item["site"] = item.get("site") or run.get("site") or "未记录站点"
            metrics = item.get("metrics") or {}
            if run["mode"] in PROFILES and "samples" in metrics:
                # 旧记录已经有原始观测，重新读入时即可补出汇总，无需再发请求。
                metrics.update(text_performance(metrics["samples"]))
            run["rows"].append(item)
        return run

    def record(self, snapshot):
        """更新同一批次，不覆盖其他批次；写入失败保留内存结果并显式提示。

        Args:
            snapshot: 不含正文或连接凭据的当前测试状态。
        """
        run = self._normalize(snapshot)
        with self.lock:
            self.runs[run["id"]] = run
            if not self.directory:
                return
            # 所有写操作共用锁和临时文件替换，读者不会遇到写了一半的 JSON。
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                target = self.directory / (run["id"] + ".json")
                temporary = target.with_suffix(".tmp")
                temporary.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
                temporary.replace(target)
            except OSError:
                self.error = "历史记录保存失败，重启后可能丢失；请检查本地磁盘"

    def import_snapshots(self, paths):
        """幂等导入旧版明确保存过的快照，不覆盖已归档批次或导入未结束快照。

        Args:
            paths: 服务端选定的本地文件列表，不接受客户端路径。
        """
        for path in paths:
            try:
                run = self._normalize(json.loads(Path(path).read_text(encoding="utf-8")))
                with self.lock:
                    if run["id"] not in self.runs and run["status"] in ("completed", "cancelled"):
                        self.record(run)
            except (OSError, ValueError, TypeError):
                continue

    def get(self, run_id):
        """按不透明批次 ID 返回副本，不把 URL 参数拼成文件路径。

        Args:
            run_id: 完整的 32 位十六进制测试 ID。
        Returns:
            记录副本或 None；非法 ID 抛出 ValueError。
        """
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise ValueError("无效的测试 ID")
        with self.lock:
            return copy.deepcopy(self.runs.get(run_id))

    def listing(self, view="compare", site="", model="", concurrency="", sort="speed", page=1, page_size=20,
                profile="", days=""):
        """筛选、分组、排序后再分页；编程轨迹的完成率与基础榜吞吐禁止混排。

        Args:
            view: compare 为最新有效测速成绩，history 为完整批次历史。
            site: 精确站点名；空字符串包含全部。
            model: 精确模型名；空字符串包含全部。
            concurrency: 精确并发上限，空字符串不限；同一模型可据此比较不同负载。
            sort: speed、latency 或 recent；未知数值始终排最后。
            page: 从 1 开始的页码，超过末页时回到末页。
            page_size: 每页 1 到 100 项。
            profile: 编程测试档位及协议；空值保留旧版对比榜和完整历史。
            days: 可选滚动窗口，空值表示不限时间。
        Returns:
            当前页、筛选选项、总数和持久化错误，不返回模型正文。
        """
        if view not in ("compare", "history") or sort not in ("speed", "latency", "recent"):
            raise ValueError("无效的历史视图或排序")
        page, page_size = int(page), int(page_size)
        if page < 1 or not 1 <= page_size <= 100:
            raise ValueError("无效的页码或每页数量")
        if concurrency and not 1 <= int(concurrency) <= 200:
            raise ValueError("无效的并发筛选")
        if (profile and profile not in PROFILES) or days not in ("", "1", "7", "30"):
            raise ValueError("无效的编程档位或时间范围")
        with self.lock:
            runs = sorted(self.runs.values(), key=lambda run: (run["started_at"], run["id"]), reverse=True)
            cutoff = time.time() - int(days) * 86400 if days else 0
            if profile or days:
                runs = [run for run in runs if (not profile or run["mode"] == profile) and run["started_at"] >= cutoff]
            facets = {
                "sites": sorted({row["site"] for run in runs for row in run["rows"]}),
                "models": sorted({row["model"] for run in runs for row in run["rows"]}),
                "concurrencies": sorted({run["concurrency"] for run in runs if run.get("concurrency")}),
            }
            entries, latest, counts, groups = [], {}, {}, {}
            for run in runs:
                if concurrency and str(run.get("concurrency", "")) != str(concurrency):
                    continue
                rows = [row for row in run["rows"] if (not site or row["site"] == site)
                        and (not model or row["model"] == model)]
                if not rows:
                    continue
                if view == "history":
                    entries.append({key: value for key, value in run.items() if key != "rows"} | {
                        "sites": sorted({row["site"] for row in run["rows"]}),
                        "total": len(run["rows"]), "success": sum(row.get("status") == "success" for row in run["rows"]),
                        "failed": sum(row.get("status") == "failed" for row in run["rows"]),
                        "models": [row["model"] for row in run["rows"]],
                    })
                    continue
                if run["status"] not in ("completed", "cancelled"):
                    continue
                if profile:
                    for row in rows:
                        key = (row["site"], row["model"], run["concurrency"])
                        groups.setdefault(key, []).append({**row, "tested_at": run["started_at"],
                                                           "concurrency": run["concurrency"]})
                    continue
                if run["mode"] != "performance":
                    continue
                for row in rows:
                    key = (row["site"], row["model"])
                    counts[key] = counts.get(key, 0) + 1
                    latest.setdefault(key, row.get("status"))
                    metrics = row.get("metrics") or {}
                    speed = metrics.get("end_to_end_tokens_per_second")
                    # 成功但缺少真实用量、输出过短等情况，不是可比较的有效测速成绩。
                    if (row.get("status") == "success" and type(speed) in (int, float)
                            and math.isfinite(speed) and speed > 0 and not metrics.get("sample_short")):
                        entries.append({**row, "run_id": run["id"], "tested_at": run["started_at"],
                                        "concurrency": run.get("concurrency"), "timeout_seconds": run.get("timeout_seconds")})
            if view == "compare" and profile:
                entries = [agent_summary(group, gradient=profile == "agent_gradient_responses")
                           for group in groups.values()]
                if sort == "recent":
                    entries.sort(key=lambda item: -item["tested_at"])
                elif sort == "latency":
                    entries.sort(key=lambda item: (item["metrics"]["ttft_seconds"] is None,
                                                   item["metrics"]["ttft_seconds"] or 0))
                else:
                    entries.sort(key=lambda item: (item["metrics"]["end_to_end_tokens_per_second"] is None,
                                                   -(item["metrics"]["end_to_end_tokens_per_second"] or 0)))
            elif view == "compare":
                unique = {}
                for entry in entries:
                    key = (entry["site"], entry["model"])
                    unique.setdefault(key, {**entry, "attempts": counts[key], "latest_status": latest[key]})
                entries = list(unique.values())
                if sort == "speed":
                    entries.sort(key=lambda item: -item["metrics"]["end_to_end_tokens_per_second"])
                elif sort == "latency":
                    entries.sort(key=lambda item: item["metrics"].get("ttft_seconds")
                                 if item["metrics"].get("ttft_seconds") is not None else math.inf)
                else:
                    entries.sort(key=lambda item: -item["tested_at"])
            total = len(entries)
            page = min(page, max(1, math.ceil(total / page_size)))
            return copy.deepcopy({"items": entries[(page - 1) * page_size:page * page_size],
                "total": total, "page": page, "page_size": page_size, "facets": facets,
                "max_speed": max((item["metrics"]["end_to_end_tokens_per_second"] for item in entries), default=0)
                    if view == "compare" and not profile else 0,
                "active": any(run["status"] in ("running", "stopping") for run in runs), "storage_error": self.error})
