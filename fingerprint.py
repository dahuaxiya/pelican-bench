"""为 Dubias 数字指纹采集三次独立回答。凭据只在服务端使用，评分由浏览器完成。"""

import copy
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config
import llm
from network_probe import save_json
from runtime_paths import DATA_DIR

_lock = threading.Lock()
_latest = None
_stop = None
_snapshot = DATA_DIR / 'fingerprint-latest.json'
_board = DATA_DIR / 'fingerprint-board.json'
MAX_PARALLEL = 3
RETRY_DELAY = 2


def _board_records():
    """调用方持锁。将已归档渠道与最近一次落盘轮次合并，兼容旧的单模型快照。"""
    try:
        archived = json.loads(_board.read_text(encoding='utf-8'))
    except FileNotFoundError:
        archived = []
    records = {(row['site'], row['model']): row for row in archived}
    try:
        latest = json.loads(_snapshot.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return list(records.values())
    stamp = latest.get('finished_at') or _snapshot.stat().st_mtime
    for target in latest.get('targets', [latest]):
        # 停止批次时已完成的模型仍有证据；排队或中途取消不应抹掉上次结果。
        if target['state'] == 'complete':
            records[target['site'], target['model']] = {
                'site': target['site'], 'model': target['model'], 'samples': target['samples'],
                'run_id': target.get('sample_run_id', latest['id']), 'finished_at': target.get('finished_at', stamp)}
    return list(records.values())


def board():
    """返回每个渠道模型最近一次完整采样，由浏览器用与检测页相同的参考库评分。"""
    with _lock:
        return _board_records()


def busy():
    """供其他评测和账号切换判断当前是否仍有采样请求。"""
    with _lock:
        return bool(_latest and _latest['state'] == 'running')


def status():
    """返回最近一轮的只读快照，刷新页面可继续查看；快照不含模型凭据。"""
    with _lock:
        if _latest is None:
            # 升级前的单模型快照沿用原格式，浏览器可以直接恢复结果。
            try:
                return json.loads(_snapshot.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return None
        return _public(_latest)


def _public(run):
    """复制批次状态。单模型调用者仍可从顶层读取样本和渠道。"""
    result = copy.deepcopy(run)
    if len(result['targets']) == 1:
        target = result['targets'][0]
        result.update({key: target[key] for key in ('site', 'model', 'samples')})
    return result


def cancel(run_id):
    """只停止指定轮次；旧标签页不能误停刚启动的新任务。"""
    with _lock:
        if not _latest or _latest['id'] != run_id:
            raise ValueError('检测记录已变化，请刷新')
        if _latest['state'] == 'running':
            _stop.set()


def start(data):
    """锁内登记一次采样请求；重复提交同一请求标识只返回原轮次。"""
    run_id = data.get('id')
    if not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id):
        raise ValueError('检测标识无效')
    auto_retry = data.get('auto_retry', False)
    if not isinstance(auto_retry, bool):
        raise ValueError('自动重试设置无效')
    if 'retry_of' in data:
        if auto_retry:
            raise ValueError('失败样本重试不支持再次自动重试')
        return _retry_failed(run_id, data['retry_of'])
    targets = data.get('targets', [data])
    if not isinstance(targets, list) or not 1 <= len(targets) <= 32:
        raise ValueError('每轮可选择 1 至 32 个模型')
    cfg = config.load(include_official=False)
    channels = {site['name']: site for site in cfg['sites']}
    selected = {}
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError('请选择要检测的模型')
        identity, model = target.get('site'), target.get('model')
        if not isinstance(identity, str) or not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise ValueError('请选择渠道和模型')
        site = channels.get(identity)
        if not site or not site['api_key'] or (site.get('model_selection') and model not in site['models']):
            raise ValueError('该 Key 已停用、未配置或未选择这个模型')
        # 全批校验通过后才发请求。同名模型在不同渠道使用各自凭据。
        selected[identity, model] = site
    with _lock:
        previous = _latest
        if previous is None:
            # 服务重启后，浏览器可能重试已经计费的最近一批。兼容迁移的单轮快照。
            try:
                previous = json.loads(_snapshot.read_text(encoding='utf-8'))
            except FileNotFoundError:
                pass
        if previous and previous['id'] == run_id:
            if previous.get('retry_of') or previous.get('auto_retry', False) != auto_retry or {
                    (item['site'], item['model']) for item in previous.get('targets', [previous])} != set(selected):
                raise ValueError('检测标识与所选渠道不匹配')
            return _public(_latest) if _latest else previous
        if _latest and _latest['state'] == 'running':
            raise ValueError('已有检测正在运行')
        # 使用上游同版多语言模板和不重复的目标长度；不接受浏览器提交的提示词或地址。
        templates = _templates()
        run = {'id': run_id, 'state': 'running', 'auto_retry': auto_retry, 'targets': []}
        jobs = []
        for (identity, model), site in selected.items():
            counts = random.sample(range(292, 333), 3)
            target = {'site': identity, 'model': model, 'state': 'queued', 'samples': [
                {'expected_count': count, 'text': '', 'state': 'queued', 'attempts': 0} for count in counts]}
            run['targets'].append(target)
            jobs.append((target, site, [(sample, _prompt(templates, sample['expected_count'])) for sample in target['samples']]))
        return _launch(run, jobs)


def _templates():
    """读取随版本打包的提示词；采样不使用客户端给出的提示词。"""
    return json.loads((Path(__file__).parent / 'static/vendor/dubias/templates.json').read_text(encoding='utf-8'))


def _prompt(templates, count):
    """按样本原定长度生成本次采样题；自动重试沿用同一道题。"""
    spec = random.choice(templates)
    return spec['space'].join((random.choice(spec['openings']), spec['request'].format(
        action=random.choice(spec['actions']), count=count), spec['rules'], random.choice(spec['endings']),
        random.choice(spec['separators']), spec['start']))


def _launch(run, jobs):
    """持锁启动并登记批次，调用者已完成所有渠道校验。"""
    global _latest, _stop
    stop = threading.Event()
    threading.Thread(target=_batch, args=(run, jobs, stop), daemon=True).start()
    _latest, _stop = run, stop
    return _public(run)


def _retry_failed(run_id, parent_id):
    """复制最近批次的成功证据，仅对失败槽位各发一次请求；兼容旧版单模型快照。"""
    if not isinstance(parent_id, str) or not re.fullmatch('[0-9a-f]{32}', parent_id):
        raise ValueError('原检测标识无效')
    channels = {site['name']: site for site in config.load(include_official=False)['sites']}
    with _lock:
        previous = _latest or (json.loads(_snapshot.read_text()) if _snapshot.exists() else None)
        if previous and previous['id'] == run_id and previous.get('retry_of') == parent_id and parent_id:
            return copy.deepcopy(previous) if not _latest else _public(_latest)
        if not previous or previous['id'] != parent_id or run_id == parent_id or previous['state'] == 'running':
            raise ValueError('只能重试最近一次已结束的检测，请刷新')
        targets = copy.deepcopy(previous.get('targets', [previous]))
        run = {'id': run_id, 'retry_of': parent_id, 'auto_retry': False, 'state': 'running', 'targets': targets}
        templates, jobs = _templates(), []
        for target in targets:
            failed = [sample for sample in target['samples'] if sample['state'] == 'failed']
            if not failed:
                # 合并结果不会给未重跑的模型增加一次检测记录或刷新其证据时间。
                target.setdefault('sample_run_id', parent_id)
                target.setdefault('finished_at', previous.get('finished_at') or _snapshot.stat().st_mtime)
                continue
            site = channels.get(target['site'])
            if not site or not site['api_key'] or (site.get('model_selection') and target['model'] not in site['models']):
                raise ValueError('失败样本的渠道已停用或模型已移除，请先检查站点管理')
            target['state'] = 'queued'
            target['sample_run_id'] = run_id
            target.pop('finished_at', None)
            for sample in failed:
                sample.setdefault('attempts', 1)
                sample.update(state='queued', text='')
                sample.pop('reason', None)
            jobs.append((target, site, [(sample, _prompt(templates, sample['expected_count'])) for sample in failed]))
        if not jobs:
            raise ValueError('没有失败样本可以重试')
        return _launch(run, jobs)


def _batch(run, jobs, stop):
    """每个模型占一个并发槽；保留各渠道最近证据，再原子替换最新批次。"""
    futures = []
    try:
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool:
            for target, site, prompts in jobs:
                futures.append((target, pool.submit(_collect, target, site, prompts, stop, run['auto_retry'])))
            for target, future in futures:
                try:
                    future.result()
                except Exception:
                    # 兜底处理线程内部异常，不能让样本永久停在排队或运行状态。
                    with _lock:
                        for sample in target['samples']:
                            if sample['state'] in ('queued', 'running', 'retrying'):
                                sample.update(state='failed', reason='本地执行器失败')
                        target['state'] = 'complete'
    finally:
        with _lock:
            run['state'] = 'cancelled' if stop.is_set() else 'complete'
            run['finished_at'] = time.time()
            # 先归档即将被覆盖的快照；中途退出时旧快照仍能按渠道、模型幂等合并。
            save_json(_board, _board_records())
            save_json(_snapshot, _public(run))


def _failure(error):
    """用固定文案替代可能包含凭据的上游错误，只自动重试明确的临时故障。"""
    message = str(error)
    match = re.search(r'\bHTTP (\d{3})\b', message)
    if match:
        code = int(match[1])
        reasons = {401: 'Key 无效', 403: '无访问权限', 404: '接口或模型不存在', 429: '渠道限流', 408: '请求超时'}
        return f'HTTP {code} · {reasons.get(code, "上游请求失败")}', code in {408, 429, 500, 502, 503, 504}
    for prefix, reason in [('超时', '请求超时'), ('连接失败', '连接失败'), ('读取响应失败', '连接中断')]:
        if prefix in message:
            return reason, True
    return '请求失败', False


def _collect(run, site, prompts, stop, auto_retry):
    """同一槽位最多补发一次。停止会唤醒退避等待；已有截断正文交由评分器判断。"""
    try:
        for sample, prompt in prompts:
            for attempt in range(2 if auto_retry else 1):
                with _lock:
                    if stop.is_set():
                        return
                    run['state'] = sample['state'] = 'running'
                    sample['attempts'] += 1
                try:
                    response = llm.stream_chat(site['base_url'], site['api_key'], run['model'], prompt,
                                               max_tokens=None, temperature=None, timeout=180,
                                               retry_stream_options=False, cancel_event=stop)
                    response_error = response.get('error')
                    text = (response.get('text') or '') if not response_error or response.get('truncated') else ''
                    reason, transient = _failure(response_error) if response_error else ('未收到可用正文', False)
                except Exception as exc:
                    text = ''
                    reason, transient = _failure(exc)
                with _lock:
                    if stop.is_set():
                        return
                    if text:
                        sample.update(state='complete', text=text[:65536])
                        sample.pop('reason', None)
                        break
                    retry = auto_retry and transient and attempt == 0
                    sample.update(state='retrying' if retry else 'failed', reason=reason)
                if not retry or stop.wait(RETRY_DELAY + random.random()):
                    break
    finally:
        with _lock:
            for sample in run['samples']:
                if sample['state'] in ('queued', 'running', 'retrying'):
                    if stop.is_set():
                        sample['state'] = 'cancelled'
                    else:
                        sample.update(state='failed', reason='本地执行器失败')
            run['state'] = 'cancelled' if any(sample['state'] == 'cancelled' for sample in run['samples']) else 'complete'
            run['finished_at'] = time.time()
