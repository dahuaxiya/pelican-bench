"""用模拟渠道验证采样重试，不读取本机凭据或调用真实模型。"""
import tempfile
import time
import unittest
import json
from pathlib import Path
from unittest.mock import patch

import fingerprint


class RetryTests(unittest.TestCase):
    def setUp(self):
        """隔离快照、渠道配置和退避时间。"""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.use_patch(patch.multiple(fingerprint, _snapshot=root/'latest', _board=root/'board',
                                         _latest=None, _stop=None, RETRY_DELAY=0))
        self.use_patch(patch.object(fingerprint.random, 'random', return_value=0))
        self.site = {'name': 'site', 'api_key': 'mock', 'base_url': 'mock'}
        self.use_patch(patch.object(fingerprint.config, 'load', return_value={'sites': [self.site]}))
        self.chat = self.use_patch(patch.object(fingerprint.llm, 'stream_chat'))
        self.request = {'site': 'site', 'model': 'model', 'id': 'a'*32, 'auto_retry': True}

    def use_patch(self, replacement):
        """测试结束后恢复模块，兼容项目最低支持的 Python 3.10。"""
        self.addCleanup(replacement.stop)
        return replacement.start()

    def until(self, predicate):
        """轮询隔离服务直到状态满足断言，超时报告失败。"""
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            result = fingerprint.status()
            if predicate(result):
                return result
            time.sleep(.01)
        self.fail('等待检测状态超时')

    def test_transient_and_manual(self):
        """临时错误只补一次；鉴权失败可手动补采，不覆盖成功证据或重复扣费。"""
        self.chat.side_effect = [fingerprint.llm.LLMError('HTTP 429：private'), {'text':'one'},
                                 fingerprint.llm.LLMError('HTTP 401：private'), {'text':'three'}]
        fingerprint.start(self.request)
        first = self.until(lambda run: run['state'] == 'complete')
        self.assertEqual([sample['attempts'] for sample in first['samples']], [2,1,1])
        self.assertNotIn('private', str(first))
        self.assertEqual(self.chat.call_args_list[0].args, self.chat.call_args_list[1].args)
        self.chat.side_effect = [{'text':'two'}]
        retry = {'id': 'b'*32, 'retry_of': first['id']}
        fingerprint.start(retry)
        fingerprint.start(retry)
        second = self.until(lambda run: run['state'] == 'complete')
        self.assertEqual([sample['text'] for sample in second['samples']], ['one','two','three'])
        self.assertEqual(self.chat.call_count, 5)
        fingerprint._latest = None
        self.assertEqual(fingerprint.start(retry)['id'], second['id'])
        with self.assertRaises(ValueError):
            fingerprint.start(dict(retry, id='c'*32))
        self.assertEqual(self.chat.call_count, 5)

    def test_attempt_cap(self):
        """连续上游故障不会形成无限重试。"""
        self.chat.side_effect = fingerprint.llm.LLMError('HTTP 503：unavailable')
        fingerprint.start(self.request)
        run = self.until(lambda run: run['state'] == 'complete')
        self.assertEqual([sample['state'] for sample in run['samples']], ['failed']*3)
        self.assertEqual(self.chat.call_count, 6)

    def test_cancel_backoff(self):
        """停止退避中的检测，不发送重试请求或后续槽位。"""
        self.use_patch(patch.object(fingerprint, 'RETRY_DELAY', 10))
        self.chat.side_effect = fingerprint.llm.LLMError('超时（>180s）')
        fingerprint.start(self.request)
        self.until(lambda run: run['samples'][0]['state'] == 'retrying')
        fingerprint.cancel(self.request['id'])
        run = self.until(lambda run: run['state'] == 'cancelled')
        self.assertEqual([sample['state'] for sample in run['samples']], ['cancelled']*3)
        self.assertEqual(self.chat.call_count, 1)

    def test_default_and_truncated(self):
        """旧客户端沿用三次请求上限；有正文的截断回答不补发。"""
        self.chat.side_effect = [fingerprint.llm.LLMError('HTTP 503：busy'),
                                 {'text':'partial', 'truncated':True, 'error':'length'}, {'error':'empty'}]
        fingerprint.start({key:value for key,value in self.request.items() if key != 'auto_retry'})
        run = self.until(lambda run: run['state'] == 'complete')
        self.assertEqual([sample['state'] for sample in run['samples']], ['failed','complete','failed'])
        self.assertEqual(self.chat.call_count, 3)

    def test_old_snapshot_and_missing_channel(self):
        """旧样本没有计数也能补采；渠道不可用时不能改走其他 Key。"""
        failed = {'state':'failed', 'text':'', 'expected_count':300}
        valid = dict(failed, state='complete', text='original')
        previous = {'id':'a'*32, 'state':'complete', 'site':'site', 'model':'model',
                    'samples':[valid,failed,valid]}
        fingerprint._snapshot.write_text(json.dumps(previous))
        retry = {'id':'b'*32, 'retry_of':previous['id']}
        self.site['api_key'] = ''
        with self.assertRaises(ValueError):
            fingerprint.start(retry)
        self.chat.assert_not_called()
        self.site['api_key'] = 'mock'
        self.chat.return_value = {'text':'replacement'}
        fingerprint.start(retry)
        run = self.until(lambda run: run['state'] == 'complete')
        self.assertEqual([row['text'] for row in run['samples']], ['original','replacement','original'])
        self.assertEqual(run['samples'][1]['attempts'], 2)
        self.assertEqual(self.chat.call_count, 1)

    def test_multimodel_retry_preserves_other_evidence(self):
        """一个模型失败时不重测另一个模型，也不刷新另一个模型的榜单时间。"""
        def respond(url, key, model, prompt, **options):
            """模拟上游在 HTTP 200 正文里返回限流错误。"""
            return {'error':'站点返回错误：HTTP 429：private'} if model == 'limited' else {'text':'good'}

        self.chat.side_effect = respond
        fingerprint.start(dict(self.request, targets=[{'site':'site','model':model} for model in ('limited','good')]))
        first = self.until(lambda run: run['state'] == 'complete')
        before = {row['model']:row for row in fingerprint.board()}
        self.assertEqual(self.chat.call_count, 9)
        self.chat.side_effect = None
        self.chat.return_value = {'text':'fixed'}
        fingerprint.start({'id':'b'*32, 'retry_of':first['id']})
        self.until(lambda run: run['state'] == 'complete')
        after = {row['model']:row for row in fingerprint.board()}
        self.assertEqual(self.chat.call_count, 12)
        self.assertEqual(before['good'], after['good'])
        self.assertEqual([row['text'] for row in after['limited']['samples']], ['fixed']*3)
