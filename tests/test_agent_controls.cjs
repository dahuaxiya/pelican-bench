/** 模拟页面和只读接口，验证档位、确认及分榜，不触发真实推理。 */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

test('agent budgets, native protocol, explicit confirmation and comparison filters', async context => {
  const dom = new JSDOM('<div id="performance-tabs"></div><section id="performance-library"></section>'
    + '<div id="performance-probe"></div>', { runScripts: 'outside-only', url: 'http://127.0.0.1:8780' });
  context.after(() => dom.window.close());
  const { window } = dom, { document } = window;
  const requests = [];
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const button = title => [...document.querySelectorAll('button')].find(item => item.textContent === title);
  window.fetch = async (url, options = {}) => {
    requests.push({ url, body: options.body && JSON.parse(options.body) });
    const result = url === '/api/config' ? { sites: [{ name: 'demo' }] }
      : url.startsWith('/api/models') ? { models: ['model'] }
      : url.startsWith('/api/probe/compare') ? { total: 0, items: [], facets: {} }
      : options.body ? { status: 'completed', mode: requests.at(-1).body.mode, rows: [
        { site: 'demo', model: 'model', status: 'success', metrics: { ttft_seconds: 2.3, action_seconds: 0.2,
          end_to_end_tokens_per_second: 19.25, passed: 4, expected: 4 } }
      ] }
      : { status: 'idle', rows: [] };
    return { ok: true, json: async () => result };
  };
  for (const file of ['capacity.js', 'performance-history.js']) {
    window.eval(fs.readFileSync(path.join(__dirname, '../static', file), 'utf8'));
  }
  document.dispatchEvent(new window.CustomEvent('view-change', { detail: 'performance' }));
  button('运行测试').click(); await tick();
  assert.equal(button('轻度测试').getAttribute('aria-pressed'), 'true');
  assert.match(document.querySelector('.capacity-budget').textContent, /最多 4 次/);
  button('开始编程测试').click(); await tick();
  assert.deepEqual(requests.at(-1).body, { targets: [{ site: 'demo', model: 'model' }], mode: 'agent_light_responses', concurrency: 1 });
  assert.equal(document.querySelector('.capacity-result summary [aria-label="首字延迟"]').textContent, '2.30s');
  assert.equal(document.querySelector('.capacity-result summary .capacity-speed').textContent, '19.25 tokens/s');
  button('重度测试').click();
  const protocol = document.querySelector('[aria-label="编程协议"]');
  protocol.value = 'messages'; protocol.dispatchEvent(new window.Event('change'));
  window.confirm = message => { assert.match(message, /最多 32 次/); return false; };
  button('开始编程测试').click(); await tick();
  assert.equal(requests.filter(item => item.body).length, 1);
  document.querySelector('.agent-settings input').click();
  window.confirm = message => { assert.match(message, /最多 35 次/); return true; };
  button('开始编程测试').click(); await tick();
  assert.equal(requests.at(-1).body.mode, 'agent_extended_messages');
  button('成绩对比').click(); await tick();
  const profile = document.querySelector('[aria-label="测试类型"]');
  profile.value = 'agent_heavy_chat'; profile.dispatchEvent(new window.Event('change')); await tick();
  assert.match(requests.at(-1).url, /profile=agent_heavy_chat/);
  assert.equal(requests.filter(item => item.body).length, 2);
});

test('input gradient is Responses-only and submits one bounded batch', async context => {
  const dom = new JSDOM('<div id="performance-tabs"></div><section id="performance-library"></section>'
    + '<div id="performance-probe"></div>', { runScripts: 'outside-only', url: 'http://127.0.0.1:8780' });
  context.after(() => dom.window.close());
  const { window } = dom, { document } = window, requests = [];
  window.confirm = () => true;
  window.fetch = async (url, options = {}) => {
    requests.push({ url, body: options.body && JSON.parse(options.body) });
    const result = url === '/api/config' ? { sites: [{ name: 'demo' }] }
      : url.startsWith('/api/models') ? { models: ['model'] }
      : url.startsWith('/api/probe/compare') ? { total: 0, items: [], facets: {} }
      : options.body ? { status: 'completed', mode: 'agent_gradient_responses', rows: [] }
      : { status: 'idle', rows: [] };
    return { ok: true, json: async () => result };
  };
  window.eval(fs.readFileSync(path.join(__dirname, '../static/capacity.js'), 'utf8'));
  window.eval(fs.readFileSync(path.join(__dirname, '../static/performance-history.js'), 'utf8'));
  document.dispatchEvent(new window.CustomEvent('view-change', { detail: 'performance' }));
  await new Promise(resolve => setImmediate(resolve));
  [...document.querySelectorAll('button')].find(item => item.textContent === '运行测试').click();
  await new Promise(resolve => setImmediate(resolve));
  [...document.querySelectorAll('button')].find(item => item.textContent === '输入梯度').click();
  assert.match(document.querySelector('.agent-settings').textContent, /8K、16K、32K、64K、96K、128K、160K/);
  const protocol = document.querySelector('[aria-label="编程协议"]');
  assert.equal(protocol.value, 'responses');
  assert.equal(protocol.disabled, true);
  [...document.querySelectorAll('button')].find(item => item.textContent === '开始编程测试').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.filter(item => item.body).at(-1).body.mode, 'agent_gradient_responses');
});

/** 用逐次用量而非档位估算官方费用，并区分缓存为零、缺失和超出计价范围。 */
test('Responses trajectory prices each reported attempt and keeps unknown costs out of the subtotal', context => {
  const dom = new JSDOM('', { runScripts: 'outside-only' });
  context.after(() => dom.window.close());
  const { window } = dom;
  window.eval(fs.readFileSync(path.join(__dirname, '../static/capacity.js'), 'utf8'));
  const metrics = {
    samples: [
      { size: 64, input_tokens: 117432, cached_input_tokens: 0, output_tokens: 936 },
      { size: 96, input_tokens: 95781, cached_input_tokens: 1574, output_tokens: 738, reasoning_tokens: 100, retry: true },
      { size: 128, input_tokens: 127889, output_tokens: 826 },
      { size: 160, input_tokens: 272000, cached_input_tokens: 0, output_tokens: 781 }
    ],
    gradient: [{ size: 64, input_tokens: 117432, cached_input_tokens: 0 }, { size: 128 }]
  };
  const view = window.AgentBench.trajectory(metrics, { model: 'gpt-6.3-astra', wire: 'responses' });
  const headers = [...view.querySelectorAll('.agent-steps th')].map(cell => cell.textContent);
  const feeColumn = headers.indexOf('官方估算（USD）');
  assert.deepEqual([...view.querySelectorAll('.agent-steps tbody tr')].map(row => row.cells[feeColumn].textContent),
    ['$0.976896', '$0.7838056', '—', '—']);
  assert.match(view.textContent, /官方估算（仅已知）：\$1\.7607016 · 2\/4 次请求可估算/);
  assert.deepEqual([...view.querySelectorAll('.agent-gradient tbody tr')].map(row => row.cells[2].textContent), ['0', '—']);
  assert.doesNotMatch(window.AgentBench.trajectory(metrics, { model: 'gpt-6.3-astra', wire: 'messages' }).textContent,
    /官方估算/);
  const unknown = window.AgentBench.trajectory(metrics, { model: 'unpriced-model', wire: 'responses' });
  assert.match(unknown.textContent, /0\/4 次请求可估算/);
});
