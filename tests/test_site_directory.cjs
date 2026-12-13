const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { JSDOM } = require('jsdom');

/** 通过实际页面验证新增草稿为空、提交不带选中 ID，并且新增成功后切换到新站点。 */
test('adding a site does not submit the selected site as an edit target', async context => {
  const html = readFileSync(join(__dirname, '../static/index.html'), 'utf8');
  const dom = new JSDOM(html, { runScripts: 'outside-only' });
  context.after(() => dom.window.close());
  const { window } = dom;
  const { document } = window;
  const dialog = document.querySelector('#view-sites dialog');
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };

  const existing = { id: 'existing', name: '原站点', url: 'https://original.example/v1', keys: [] };
  const added = { id: 'new', name: '新站点', url: 'https://new.example/v1', keys: [] };
  const requests = [];
  window.fetch = async (_url, options) => {
    if (options) requests.push(JSON.parse(options.body));
    return { ok: true, json: async () => options
      ? { revision: 'new-rev', sites: [existing, added] }
      : { revision: 'old-rev', sites: [existing] } };
  };
  window.eval(readFileSync(join(__dirname, '../static/sites.js'), 'utf8'));
  document.dispatchEvent(new window.CustomEvent('view-change', { detail: 'sites' }));
  await new Promise(resolve => setImmediate(resolve));
  document.querySelector('#addSite').click();
  assert.equal(dialog.querySelector('#title').textContent, '添加站点');
  assert.equal(dialog.querySelector('[name=label]').value, '');
  assert.equal(dialog.querySelector('.remove').hidden, true);
  dialog.querySelector('[name=label]').value = added.name;
  dialog.querySelector('[name=url]').value = added.url;
  dialog.querySelector('#save').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests, [{ revision: 'old-rev', action: 'site-add', name: added.name, url: added.url }]);
  assert.equal(document.querySelector('#site-switch').value, 'new');
  assert.equal(document.querySelectorAll('#view-sites .sites button').length, 2);

  document.querySelector('#editSite').click();
  assert.equal(dialog.querySelector('#title').textContent, '编辑站点');
  assert.equal(dialog.querySelector('[name=label]').value, added.name);
  dialog.querySelector('#save').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests[1], { revision: 'new-rev', action: 'site-edit', site_id: 'new', name: added.name, url: added.url });
});
