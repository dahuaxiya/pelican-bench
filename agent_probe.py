"""编程 Agent 的固定负载和内存工作区。只把合成内容发给已选 API，不读写用户工程。"""
import hashlib
import json
import operator
import re
import statistics
import time
import urllib.error
import urllib.request

import llm


PROFILES = {
    f"agent_{level}_{protocol}": {"concurrency": 1, "timeout": 180, "level": level, "protocol": protocol}
    for level in ("light", "heavy", "extended") for protocol in ("responses", "messages", "chat")
}
PROFILES["agent_gradient_responses"] = {
    "concurrency": 1, "timeout": 180, "level": "gradient", "protocol": "responses"
}
GRADIENT_SIZES = (8, 16, 32, 64, 96, 128, 160)
GRADIENT_CHARS_PER_K = 4100
OPERATORS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"action": {"type": "string", "enum": ["search", "read", "logs", "patch", "test"]},
                   "value": {"type": "string", "enum": ["", *OPERATORS]}},
    "required": ["action", "value"],
}
TOOL = {"name": "workspace", "description": "Inspect a simulated Java repository. Use value='' except for "
        "patch, which replaces the comparison operator in Expiry.expired.", "parameters": SCHEMA}
SOURCE = "class Expiry { boolean expired(long now, long deadline) { return now > deadline; } }"
FIXTURES = {"search": "src/Expiry.java: boolean expired(long now, long deadline)",
            "read": SOURCE, "logs": "ExpiryTest: expired(100,100) expected true but got false."}
TASK = "Expiry.expired must become true at the deadline, and stay true afterwards."
SYSTEM = ("You are a Java coding agent. Follow the current step exactly. For tool steps issue one workspace "
          "call and stop. Never call a shell. For final answers include Java source in a fenced code block.")
FINAL = ("Now return the corrected Expiry class and a complete JUnit 5 test class with boundary tests. "
         "Include imports and parameterized cases. Aim for 500-800 tokens. Do not call tools.")


def context(size, seed, chars_per_k=3500):
    """生成稳定的代码前缀，跨站点共享相同负载；K 档位只用于估计，实际用量看上游。

    @param size 目标千 token 数，按合成 Java 字符长度估算，不等同于上游实测用量
    @param seed 批次和独立样本标识，避免误把上次测试的前缀当作冷启动
    @param chars_per_k 每个目标千 token 对应的 ASCII 字符数；梯度系数按上游实测校准
    @return 不含本机文件或对话的合成仓库摘要
    """
    parts = [f"Snapshot {seed}\n{TASK}\nRelated sources:\n"]
    length = len(parts[0])
    while length < size * chars_per_k:
        index = len(parts)
        line = (f"final class SessionPolicy{index} {{\n"
                f"    private static final long TTL = {3000 + index}L;\n"
                "    boolean isExpired(long created, long now) {\n"
                "        return new Expiry().expired(now, created + TTL);\n    }\n}\n")
        length += len(line)
        parts.append(line)
    return "".join(parts)


def payload(protocol, model, history, text, session_id=None):
    """把同一会话转成指定协议，保留真实调用 ID；协议被拒绝时绝不改走其他接口。

    @param protocol 已校验的协议名
    @param model 已选模型
    @param history 用户消息或已校验的工具调用与回执，均由调度器生成
    @param text 是否进入不调用工具的代码输出阶段
    @param session_id 梯度请求共用的缓存会话标识；其他模式不设置
    @return 站点相对路径及 JSON 请求体
    """
    messages = []
    for turn in history:
        if isinstance(turn, str):
            messages.append({"role": "user", "content": turn})
            continue
        call_id, arguments, result = turn
        encoded = json.dumps(arguments)
        if protocol == "responses":
            messages.extend([{"type": "function_call", "name": "workspace", "call_id": call_id,
                              "arguments": encoded},
                             {"type": "function_call_output", "call_id": call_id, "output": result}])
        elif protocol == "messages":
            messages.extend([{"role": "assistant", "content": [{"type": "tool_use", "id": call_id,
                              "name": "workspace", "input": arguments}]},
                             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                              "content": result}]}])
        else:
            messages.extend([{"role": "assistant", "content": None, "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "workspace", "arguments": encoded}}]},
                {"role": "tool", "tool_call_id": call_id, "content": result}])
    budget = 2048 if text else 1024
    body = {"model": model, "stream": True}
    choice = "none" if text else "required"
    if protocol == "responses":
        request = dict(body, input=messages, instructions=SYSTEM, store=False,
                       max_output_tokens=budget, tools=[{"type": "function", **TOOL}],
                       tool_choice=choice)
        if session_id:
            # Responses 使用标准缓存键，session_id 同步到网关头以保持同一缓存路由。
            request["prompt_cache_key"] = session_id
            request["reasoning"] = {"effort": "high"}
        return "/responses", request
    if protocol == "messages":
        # 缓存断点放在同一会话首条消息上，后续工具回执不会改变前缀。
        messages[0]["content"] = [{"type": "text", "text": messages[0]["content"],
                                   "cache_control": {"type": "ephemeral"}}]
        return "/messages", dict(body, messages=messages, system=SYSTEM, max_tokens=budget,
                                 tools=[{"name": "workspace", "description": TOOL["description"],
                                         "input_schema": SCHEMA}], tool_choice={"type": "none" if text else "any"})
    return "/chat/completions", dict(body, messages=[{"role": "system", "content": SYSTEM}, *messages],
                                    tools=[{"type": "function", "function": TOOL}], tool_choice=choice,
                                    max_tokens=budget, stream_options={"include_usage": True})


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """站点地址必须直接提供目标接口，不将认证头转送至跳转目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """拒绝重定向，让当前请求按原 HTTP 状态结束。

        @param req 原始请求
        @param fp 重定向响应流
        @param code HTTP 状态
        @param msg 状态说明
        @param headers 响应头
        @param newurl 未经用户配置的目标
        @return None 表示不创建后续请求
        """
        return None


def usage_fields(usage, protocol):
    """按渠道还原输入与缓存读取量，缺失字段保持未知。

    @param usage 当前完整响应的原始用量
    @param protocol Messages 的普通输入不包括缓存写入和读取
    @return 仅包含非负整数或未知的统一字段
    """
    inputs = usage.get("input_tokens", usage.get("prompt_tokens"))
    cached = (usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if protocol == "messages":
        cached = usage.get("cache_read_input_tokens")
        if type(inputs) is int:
            inputs += (cached or 0) + (usage.get("cache_creation_input_tokens") or 0)
    output = usage.get("output_tokens", usage.get("completion_tokens"))
    reasoning = (usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    return {key: value if type(value) is int and value >= 0 else None for key, value in
            (("input_tokens", inputs), ("cached_input_tokens", cached), ("output_tokens", output),
             ("reasoning_tokens", reasoning))}


def parse_stream(lines, protocol, text, started):
    """解析原生流，仅接受完整的正文或单次合法工具动作，断流不能触发下一步。

    @param lines 按行读取的 SSE 字节流
    @param protocol 当前站点指定协议
    @param text 是否预期生成代码
    @param started 子进程请求开始的单调时间
    @return 性能字段和已校验的调用信息，正文不出子进程
    """
    usage, tokens = {}, []
    call_id = name = arguments = ""
    first_text = first_tool = last_text = action = None
    max_gap, stalls, size = 0, 0, 0
    finish, completed = "", False
    for line in lines:
        size += len(line)
        if size > 8_000_000:
            raise llm.LLMError("响应过大")
        if not line.startswith(b"data:"):
            continue
        raw = line[5:].strip()
        if not raw:
            continue
        if raw == b"[DONE]":
            # Chat 的 finish_reason 还需配合终止帧；仅有部分参数时严禁执行。
            completed = protocol == "chat" and finish == ("stop" if text else "tool_calls")
            break
        event = json.loads(raw)
        kind = event.get("type", "")
        now = time.monotonic() - started
        piece = ""
        if event.get("error") or kind in ("error", "response.failed", "response.incomplete"):
            raise llm.LLMError("流式响应失败或截断")
        if protocol == "responses":
            if kind == "response.output_text.delta":
                piece = event.get("delta")
            elif kind == "response.output_item.added" and event["item"]["type"] == "function_call":
                first_tool = first_tool or now
            elif kind == "response.function_call_arguments.delta":
                first_tool = first_tool or now
            elif kind == "response.completed":
                response = event["response"]
                usage = response.get("usage") or {}
                calls = [item for item in response.get("output", []) if item.get("type") == "function_call"]
                if len(calls) > 1:
                    raise llm.LLMError("多次工具调用")
                if calls:
                    call_id, name, arguments = (calls[0][key] for key in ("call_id", "name", "arguments"))
                completed = response.get("status") == "completed"
                break
        elif protocol == "messages":
            if kind == "message_start":
                usage.update(event["message"].get("usage") or {})
            elif kind == "content_block_start" and event["content_block"]["type"] == "tool_use":
                if first_tool is not None:
                    raise llm.LLMError("多次工具调用")
                first_tool = now
                call_id, name = event["content_block"]["id"], event["content_block"]["name"]
            elif kind == "content_block_delta":
                delta = event["delta"]
                if delta["type"] == "text_delta":
                    piece = delta["text"]
                elif delta["type"] == "input_json_delta":
                    arguments += delta["partial_json"]
            elif kind == "message_delta":
                usage.update(event.get("usage") or {})
                finish = event["delta"].get("stop_reason")
            elif kind == "message_stop":
                completed = finish == ("end_turn" if text else "tool_use")
                break
        else:
            usage.update(event.get("usage") or {})
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                finish = choice.get("finish_reason") or finish
                piece = delta.get("content")
                for call in delta.get("tool_calls") or []:
                    if call.get("index", 0) != 0 or (call_id and call.get("id") and call_id != call["id"]):
                        raise llm.LLMError("多次工具调用")
                    first_tool = first_tool or now
                    call_id = call.get("id") or call_id
                    function = call.get("function") or {}
                    name += function.get("name") or ""
                    arguments += function.get("arguments") or ""
        # 心跳、推理及纯空白均不能缩短首字，也不能掩盖正文停顿。
        if piece and piece.strip():
            first_text = first_text or now
            if last_text is not None:
                gap = now - last_text
                max_gap = max(max_gap, gap)
                stalls += int(gap >= 1)
            last_text = now
            tokens.append(piece)
    if not completed:
        raise llm.LLMError("缺少正常结束标记")
    parsed = None
    if text:
        if call_id or first_tool is not None or not tokens:
            raise llm.LLMError("未返回有效正文")
        # 拒绝仅返回 OK、空模板或拒答的“快速”样本；不把格式检查当作编译测试。
        source = "".join(tokens)
        if "Expiry" not in source or "@Test" not in source and "@ParameterizedTest" not in source:
            raise llm.LLMError("缺少代码或测试")
    else:
        parsed = json.loads(arguments)
        if (name != "workspace" or not isinstance(call_id, str) or not 0 < len(call_id) <= 256
                or not isinstance(parsed, dict) or set(parsed) != {"action", "value"}
                or parsed["action"] not in SCHEMA["properties"]["action"]["enum"]
                or (parsed["value"] not in OPERATORS if parsed["action"] == "patch" else parsed["value"] != "")):
            raise llm.LLMError("工具参数不符合约定")
        # 完整结束并通过校验后才可执行；首个参数增量不是可用动作。
        action = time.monotonic() - started
    return {"call_id": call_id, "args": parsed, "metrics": {
        **usage_fields(usage, protocol), "ttft_seconds": first_text, "first_tool_seconds": first_tool,
        "action_seconds": action, "max_gap_seconds": max_gap if len(tokens) > 1 else None,
        "stalls": stalls if len(tokens) > 1 else None, "chars": sum(map(len, tokens)),
        "response_seconds": time.monotonic() - started}}


def exchange(base_url, api_key, protocol, model, history, text, timeout, session_id=None):
    """在可取消子进程内发送单轮请求；只暴露固定错误分类，不输出错误页或认证材料。

    @param base_url 站点目录中的 API 根地址
    @param api_key 已保存的站点密钥
    @param protocol 选定的原生协议
    @param model 目录内的模型名
    @param history 当前轮次的合成历史
    @param text 期望正文而不是工具动作
    @param timeout 单轮绝对时限由父进程同时控制
    @param session_id Responses 梯度测试的稳定会话键，不能用于其他协议
    @return 解析后的指标与本轮工具动作
    """
    path, body = payload(protocol, model, history, text, session_id)
    data = json.dumps(body, ensure_ascii=False).encode()
    headers = llm._headers(api_key if protocol != "messages" else "")
    if protocol == "messages":
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
    elif session_id:
        headers["session_id"] = session_id
    request = urllib.request.Request(llm._validate_base_url(base_url) + path, data=data, headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as stream:
            headers_at = time.monotonic() - started
            result = parse_stream(iter(lambda: stream.readline(8_000_001), b""), protocol, text, started)
            result["metrics"].update(request_bytes=len(data), ttfb_seconds=headers_at)
            return result
    except urllib.error.HTTPError as error:
        raise llm.LLMError(f"HTTP {error.code}") from None
    except (OSError, EOFError):
        raise llm.LLMError("网络连接异常") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise llm.LLMError("流或工具参数格式错误") from None


def plan(level):
    """构造有界测试轨迹，独立样本重建前缀，连续步骤只追加回执。

    @param level light、heavy、extended 或输入梯度 gradient
    @return 每项为场景、需要重建的上下文档位（0 表示续接）、预期动作
    """
    if level == "light":
        return [("初查", 4, "search"), ("读代码", 16, "read"), ("查日志", 0, "logs"), ("生成代码", 0, "text")]
    if level == "gradient":
        return [(f"输入 {size}K", size, "text") for size in GRADIENT_SIZES]
    sizes = [4, 16, 32, 64] + ([128] if level == "extended" else [])
    return ([("上下文", size, "read") for size in sizes for _ in range(3)]
            + [("连续追问", 32 if index == 0 else 0, step)
               for index, step in enumerate(("search", "read", "logs", "read", "logs"))]
            + [("生成代码", 16, "text")] * 3
            + [("边界修复", 16 if index == 0 else 0, step)
               for index, step in enumerate(("search", "read", "logs", "patch", "test", "text"))])


def gradient_history(size):
    """为每档生成相同的缓存前缀，并只在其后追加更大的合成代码上下文。

    固定前缀跨运行保持不变，避免批次 ID 或随机种子破坏缓存；真实命中量仍以
    上游 usage 为准，因为不同服务的缓存粒度和保留时间并不一致。

    @param size 8K 至 160K 的目标上下文档位
    @return 两条用户消息：可缓存的共同前缀，以及档位增量
    """
    if size not in GRADIENT_SIZES:
        raise ValueError("无效的输入梯度档位")
    seed = "pelican-input-gradient-v1"
    prefix = context(GRADIENT_SIZES[0], seed, GRADIENT_CHARS_PER_K)
    expanded = context(size, seed, GRADIENT_CHARS_PER_K)
    return [prefix, expanded[len(prefix):]]


def apply_step(step, args, comparison):
    """在内存小题上验收动作，只切换预定义比较运算符，不执行模型生成的代码。

    @param step 当前步骤要求的动作
    @param args 已经通过工具 schema 校验的参数
    @param comparison 内存中当前的过期判断运算符
    @return 工具回执及变更后的运算符；不符合轨迹或测试未通过时本步失败
    """
    if args["action"] != step:
        raise llm.LLMError("工具动作与步骤不符")
    if step == "patch":
        comparison = args["value"]
        return SOURCE.replace(" > ", f" {comparison} "), comparison
    if step == "test":
        # 同时覆盖未过期、边界和已过期，避免把能生成补丁当成能修好问题。
        if any(OPERATORS[comparison](now, 100) != expected
               for now, expected in ((99, False), (100, True), (101, True))):
            raise llm.LLMError("边界测试未通过")
        return "3 boundary tests passed", comparison
    return FIXTURES[step], comparison


def text_performance(samples):
    """从通过的正文轮次计算首字与端到端吞吐，工具轮次不参与。

    @param samples 本批次实际观测的脱敏明细，也支持旧版归档
    @return 正文首字和逐轮 token/s 的中位数；没有可靠观测时为 None
    """
    latencies, speeds = [], []
    for sample in samples:
        if sample.get("step") != "text" or not sample.get("ok"):
            continue
        latency = sample.get("ttft_seconds")
        count, elapsed = sample.get("output_tokens"), sample.get("response_seconds")
        if type(latency) in (int, float) and 0 <= latency < float("inf"):
            latencies.append(latency)
        if type(count) is int and count > 0 and type(elapsed) in (float, int) and 0 < elapsed < float("inf"):
            speeds.append(count / elapsed)
    return {"ttft_seconds": statistics.median(latencies) if latencies else None,
            "end_to_end_tokens_per_second": statistics.median(speeds) if speeds else None}


def gradient_performance(samples):
    """逐输入档汇总首字、端到端速度和缓存读取量，不把梯度折成一个均值。

    @param samples 本批次脱敏的正文请求观测
    @return 按目标上下文大小排列的中位数序列；缺失 usage 保持未知
    """
    rows = []
    for size in GRADIENT_SIZES:
        group = [sample for sample in samples if sample.get("size") == size and sample.get("ok")]
        if not group:
            continue
        def median(key):
            values = [item[key] for item in group if type(item.get(key)) in (int, float)]
            return statistics.median(values) if values else None
        rows.append({"size": size, "input_tokens": median("input_tokens"),
                     "cached_input_tokens": median("cached_input_tokens"),
                     "ttft_seconds": median("ttft_seconds"),
                     "end_to_end_tokens_per_second": median("output_tokens_per_second")})
    return rows


def summarize(samples, expected, started):
    """每轮完成后刷新跨站点可比的指标，不把失败的部分用量当完整账单。

    @param samples 每次实际尝试的脱敏记录，包含失败与重试
    @param expected 本档完整轨迹的逻辑步骤数
    @param started 该组合开始时的单调时刻
    @return 适合快照和归档的独立统计结果
    """
    passed = [item for item in samples if item["ok"]]
    actions = [item["action_seconds"] for item in passed if item.get("action_seconds") is not None]
    result = {"samples": list(samples), "expected": expected, "passed": len(passed),
              "attempts": len(samples), "retries": sum(item["retry"] for item in samples),
              "first_passed": sum(not item["retry"] for item in passed),
              "action_seconds": statistics.median(actions) if actions else None,
              **text_performance(passed),
              "total_seconds": round(time.monotonic() - started, 3)}
    if samples and samples[0].get("stage", "").startswith("输入 "):
        result["gradient"] = gradient_performance(samples)
    for key in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens"):
        values = [item.get(key) for item in samples]
        result[key] = sum(values) if values and None not in values else None
    return result


def run(connection, model, mode, batch, stop, progress):
    """按模型串行执行，独立场景允许继续，同一轨迹失败后不伪造前序动作。

    @param connection 服务端解析的 API 站点，不支持将登录态转为 API 密钥
    @param model 目录内的模型名
    @param mode 白名单内的档位和协议组合
    @param batch 共用批次 ID，使同批各站收到相同样本
    @param stop 父批次取消事件，退避和在途请求均可打断
    @param progress 接收独立指标快照的回调，不包含历史、正文和工具参数
    @return 行状态、固定错误摘要和最终指标
    """
    options = PROFILES[mode]
    steps = plan(options["level"])
    samples, history = [], []
    started = time.monotonic()
    comparison = ">"
    gradient_session_id = None
    if options["level"] == "gradient":
        identity = f'{connection["base_url"]}\0{model}'.encode()
        model_key = hashlib.sha256(identity).hexdigest()[:16]
        gradient_session_id = f"pelican-input-gradient-v1-{model_key}"
    for index, (stage, size, step) in enumerate(steps, 1):
        if stop.is_set():
            break
        if options["level"] == "gradient":
            current_size = size
            history = gradient_history(size)
            history[-1] += "\n" + SOURCE + "\n" + FINAL
        else:
            if not size and not history and options["level"] == "light" and step == "text":
                # 工具协议失败仍可测正文；新前缀不捏造成功的工具回执，也不补发已失败的工具轮次。
                size = 16
            if size:
                history = [context(size, f"{batch}-{index}")]
                current_size = size
            elif not history:
                # 前一步没有可回传的调用 ID，等下个独立样本再继续。
                continue
            instruction = FINAL if step == "text" else f"Use workspace action {step} now."
            if step == "text" and size:
                instruction = SOURCE + "\n" + instruction
            if size:
                history[0] += "\n" + instruction
            else:
                history.append(instruction)
        request = {"agent_probe": True, "base_url": connection["base_url"], "api_key": connection.get("api_key", ""),
                   "protocol": options["protocol"], "model": model, "timeout": options["timeout"],
                   "history": history, "text": step == "text", "session_id": gradient_session_id}
        # 只有修复任务允许一次暂时性故障重试，其他样本原样保留失败。
        for retry in range(2):
            if stop.is_set():
                break
            sample = {"index": index, "stage": stage, "size": current_size, "step": step,
                      "retry": retry, "ok": False}
            progress({**summarize(samples, len(steps), started), "current": f"{index}/{len(steps)} · {stage} {step}"})
            before = time.monotonic()
            again = False
            try:
                response = llm._cancellable_chat(request, stop)
                sample.update(response["metrics"])
                if step == "text" and sample.get("output_tokens") and sample.get("response_seconds"):
                    sample["output_tokens_per_second"] = sample["output_tokens"] / sample["response_seconds"]
                if step != "text":
                    result, comparison = apply_step(step, response["args"], comparison)
                    history.append((response["call_id"], response["args"], result))
                sample["ok"] = True
            except llm.LLMCancelled:
                sample["error"] = "已停止"
            except llm.LLMError as error:
                reason = str(error)
                # 不接受任意上游文本进入历史；仅识别本模块产生的有限类别。
                http = re.fullmatch(r"HTTP [345][0-9]{2}", reason)
                known = {"工具动作与步骤不符", "边界测试未通过", "工具参数不符合约定", "网络连接异常",
                         "未返回有效正文", "多次工具调用", "流或工具参数格式错误", "流式响应失败或截断",
                         "缺少正常结束标记", "响应过大", "缺少代码或测试"}
                sample["error"] = reason if http or reason in known else ("超时" if "超时" in reason else "请求失败")
                again = stage == "边界修复" and not retry and reason in {
                    "HTTP 429", "HTTP 502", "HTTP 503", "HTTP 504", "网络连接异常"}
            except RuntimeError:
                sample["error"] = "请求进程异常"
            sample["elapsed_seconds"] = round(time.monotonic() - before, 3)
            samples.append(sample)
            progress(summarize(samples, len(steps), started))
            if not again or stop.wait(1):
                break
        if stop.is_set() or samples[-1].get("error") in {"HTTP 401", "HTTP 403", "HTTP 404", "HTTP 429"}:
            break
        if not samples[-1]["ok"]:
            history = []
    metrics = summarize(samples, len(steps), started)
    if stop.is_set():
        return "cancelled", "已停止，已发送的请求可能计费", metrics
    if metrics["passed"] != len(steps):
        return "failed", next((item["error"] for item in reversed(samples) if not item["ok"]), "轨迹未完成"), metrics
    return "success", "", metrics
