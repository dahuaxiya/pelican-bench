import { analyzeSharedOutputs, supportsSharedDetector } from './vendor/dubias/scorer.js';
import { decodeDetector } from './vendor/dubias/codec.js';

const field = name => document.getElementById('fp-' + name);
let bank, detector, run, timer, attempt, loading = false, submitting = false;
let version = 0, modelVersion = 0;
const channels = new Map();
const selected = new Map();
const rankings = new Map();
const laneNames = {success:'采样成功', incomplete:'失败或不完整', pending:'等待采样结果'};
const lanes = new Map();
const resultSites = new Map();
let rankedRun;
let sites = [], boardVersion = 0, boardRun;
const boardScores = new Map();

/** 只统一大小写和数字间的版本分隔符，保留型号、版本和后缀。 */
function modelName(name) {
  return name.toLowerCase().replace(/(?<=\d)-(?=\d)/g, '.');
}

/** 按指纹库的第一候选判断；合并参考组只能支持组级一致。 */
function verdict(record, analysis) {
  const declared = modelName(record.model);
  // 此别名由当前参考库明确标为一个合并组，升级为独立参考模型后优先使用精确匹配。
  const group = bank.models.find(item => item.display_name === 'gpt-6-astra/6.1-sol');
  const expected = bank.models.find(item => modelName(item.id) === declared) || (declared === 'gpt-6.1-sol' && group);
  if (!expected) return '参考库未收录';
  if (analysis.used_outputs !== 3 || analysis.probability_status !== 'reference_calibrated' || !(analysis.probability >= 0.9)) return '证据不足';
  if (expected.id !== analysis.prediction) return '不一致';
  return expected === group ? '仅参考组一致' : '一致';
}

/** 读取本地持久化证据。每把 Key 下每个模型只投一票，按站点聚合。 */
async function showBoard() {
  const serial = ++boardVersion;
  if (!detector || field('board-pane').hidden) return;
  field('board-state').textContent = '正在读取检测记录…';
  try {
    const {records} = await request('/api/fingerprint/board');
    if (serial !== boardVersion || field('board-pane').hidden) return;
    const groups = new Map(), owners = new Map();
    for (const site of sites) {
      groups.set(site.id,{name:site.name,rows:[],matched:0,total:0});
      for (const key of site.keys) owners.set(key.id,{group:site.id,label:key.name});
    }
    for (const record of records) {
      const owner = owners.get(record.site) || {group:'archived:'+record.site,label:record.site};
      if (!groups.has(owner.group)) groups.set(owner.group,{name:record.site+'（历史渠道）',rows:[],matched:0,total:0});
      const group = groups.get(owner.group), key = JSON.stringify([record.site,record.model]);
      let score = boardScores.get(key);
      if (score?.run !== record.run_id) {
        const analysis = analyzeSharedOutputs(record.samples,bank,detector,{allowPartial:true});
        score = {run:record.run_id,label:verdict(record,analysis),prediction:analysis.results[0]?.display_name || '—',
          probability:analysis.probability == null ? '—' : (100 * analysis.probability).toFixed(1)+'%',used:analysis.used_outputs};
        boardScores.set(key,score);
      }
      group.rows.push([owner.label,record.model,score.prediction,score.probability,`${score.used}/3`,score.label,new Date(record.finished_at*1000).toLocaleString()]);
      if (score.label === '一致') group.matched++;
      if (score.label === '一致' || score.label === '不一致') group.total++;
    }
    const rate = group => group.total ? group.matched/group.total : -1;
    const ordered = [...groups.values()].sort((left,right)=>rate(right)-rate(left) || right.total-left.total || right.rows.length-left.rows.length || left.name.localeCompare(right.name));
    const list = field('board-list'); list.replaceChildren();
    for (const [index,group] of ordered.entries()) {
      const details = document.createElement('details'), summary = document.createElement('summary');
      details.className = 'fp-card';
      const title = document.createElement('strong'), metric = document.createElement('b'), counts = document.createElement('small');
      title.textContent = (group.total ? `${index+1}. ` : '') + group.name;
      metric.textContent = group.total ? `${(rate(group)*100).toFixed(1)}%` : group.rows.length ? '待判定' : '未检测';
      counts.textContent = `一致 ${group.matched} · 不一致 ${group.total-group.matched} · 待判定 ${group.rows.length-group.total}`;
      summary.append(title,metric,counts); details.append(summary); list.append(details);
      if (!group.rows.length) { const empty = document.createElement('p'); empty.textContent = '本站暂无已完成的检测记录。'; details.append(empty); continue; }
      const scroll = document.createElement('div'), table = document.createElement('table');
      scroll.className = 'fp-scroll'; const header = table.createTHead().insertRow();
      for (const name of ['Key','声明模型','第一候选','库内概率','有效样本','判定','检测时间']) { const th=document.createElement('th'); th.textContent=name; header.append(th); }
      const body = table.createTBody();
      for (const values of group.rows) { const row=body.insertRow(); for (const value of values) row.insertCell().textContent=value; }
      scroll.append(table); details.append(scroll);
    }
    field('board-state').textContent = `已检测 ${ordered.filter(group=>group.rows.length).length} 个站点 · ${records.length} 个渠道模型`;
  } catch (error) { if (serial === boardVersion) field('board-state').textContent = '排行榜读取失败：'+error.message; }
}

/** 切换视图只读取本地记录，不提交采样请求。 */
function boardTab(open) {
  field('board-pane').hidden = !open; field('detect-pane').hidden = open;
  field('detect-tab').setAttribute('aria-pressed',String(!open)); field('board-tab').setAttribute('aria-pressed',String(open));
  if (open) showBoard(); else ++boardVersion;
}

/** 读取本机资源和 API，服务端拒绝时将原因显示在当前视图。 */
async function request(path, body) {
  const response = await fetch(path, body && { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
  if (!response.ok) throw Error((await response.json()).error || '请求失败');
  return response.json();
}

/** 只有库已校验且选好了渠道才能发起收费请求。 */
function controls() {
  const busy = submitting || run?.state === 'running';
  field('start').disabled = loading || busy || !detector || !selected.size;
  field('site').disabled = busy || !channels.size;
  field('model').disabled = busy;
  field('auto-retry').disabled = busy;
  field('retry').disabled = busy || loading;
  for (const button of field('selected').children) button.disabled = busy;
  field('stop').hidden = run?.state !== 'running';
  field('start').hidden = run?.state === 'running';
}

/** 用渠道和模型共同标识一项，切换目录后可保留选择，也能直接移除。 */
function selection() {
  const chips = [];
  for (const [id, target] of selected) {
    const label = `${channels.get(target.site)?.label || target.site} · ${target.model}`;
    const button = document.createElement('button');
    button.type = 'button'; button.textContent = `${label} ×`; button.setAttribute('aria-label', `移除 ${label}`);
    button.onclick = () => { selected.delete(id); selection(); };
    chips.push(button);
  }
  field('selected').replaceChildren(...chips);
  for (const box of field('options').querySelectorAll('input')) {
    box.checked = selected.has(box.value);
    box.disabled = !box.checked && selected.size >= 32;
  }
  const limit = field('auto-retry').checked ? 6 : 3;
  field('budget').textContent = selected.size ? `已选 ${selected.size} 项 · 最多 ${limit * selected.size} 次请求 · 最多 3 个模型同时检测` : `每个模型最多请求 ${limit} 次，按所选渠道计费。`;
  controls();
}

/** 鼠标划过的标签沿用起点的勾选方向。键盘和触屏沿用原生复选框。 */
function enableModelDrag() {
  const options = field('options');
  let drag = null;

  /** 命中检测跟随屏幕坐标；捕获指针后事件本身的 target 会固定在容器上。 */
  function paintAt(x, y) {
    const label = document.elementFromPoint(x, y)?.closest('#fp-options label');
    const box = label?.querySelector('input');
    if (!box || box.matches(':disabled') || box.checked === drag.checked) return;
    box.checked = drag.checked;
    box.dispatchEvent(new Event('change', { bubbles: true }));
  }

  /** 补齐快速拖动跨过的标签，换行时只处理指针实际经过的位置。 */
  function paintPath(event) {
    if (drag?.id !== event.pointerId) return;
    const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
    const steps = Math.ceil(Math.hypot(dx, dy) / 8);
    for (let step = 1; step <= steps; step++) {
      paintAt(drag.x + dx * step / steps, drag.y + dy * step / steps);
    }
    drag.x = event.clientX; drag.y = event.clientY;
  }

  options.addEventListener('pointerdown', event => {
    const box = event.target.closest('label')?.querySelector('input');
    if (event.pointerType !== 'mouse' || event.button !== 0 || !box || box.matches(':disabled')) return;
    event.preventDefault();
    box.focus({ preventScroll: true });
    drag = { id: event.pointerId, checked: !box.checked, x: event.clientX, y: event.clientY };
    // 释放时 click 落在容器上，避免原生 label 再切换一次。
    options.setPointerCapture(event.pointerId);
    paintAt(drag.x, drag.y);
  });
  options.addEventListener('pointermove', paintPath);
  options.addEventListener('pointerup', paintPath);
  options.addEventListener('lostpointercapture', () => { drag = null; });
}

/** 为当前 Key 取目录，慢响应不能覆盖后来选中的渠道。 */
async function models() {
  const serial = ++modelVersion, key = channels.get(field('site').value);
  field('options').replaceChildren(); selection();
  if (!key) return;
  try {
    const names = key.configured ? key.models : (await request('/api/models?site=' + encodeURIComponent(key.id))).models;
    if (serial !== modelVersion) return;
    const available = new Set(names || []);
    for (const [id,target] of selected) if (target.site === key.id && !available.has(target.model)) selected.delete(id);
    for (const model of available) {
      const label = document.createElement('label'), box = document.createElement('input');
      box.type = 'checkbox'; box.value = JSON.stringify([key.id, model]);
      box.onchange = () => {
        if (box.checked) selected.set(box.value, {site:key.id, model}); else selected.delete(box.value);
        selection();
      };
      label.append(box, model); field('options').append(label);
    }
    selection();
    field('error').textContent = names?.length ? '' : '该 Key 没有可选模型，请到站点管理获取或选择模型。';
  } catch (error) { if (serial === modelVersion) field('error').textContent = error.message; }
  finally { controls(); }
}

/** 参考样本数来自用户导出的库，按模型名、标识或家族过滤。 */
function library() {
  if (!bank) return;
  const query = field('search').value.trim().toLowerCase();
  const rows = bank.models.filter(model => [model.id,model.display_name,model.family_name].join(' ').toLowerCase().includes(query));
  field('library').replaceChildren(...rows.map(model => {
    const row = document.createElement('tr');
    for (const value of [model.display_name, model.family_name, model.response_count]) row.insertCell().textContent = value;
    return row;
  }));
  field('library-title').textContent = `参考样本库 · ${bank.models.length} 个模型 · ${bank.models.reduce((sum,model)=>sum+model.response_count,0)} 条样本`;
}

/** 初始化本批结果栏，按站点合并多把 Key，并保留已移除渠道的历史记录。
 * @param {Array} targets 本批待测的渠道和模型。
 */
function startResultView(targets) {
  rankings.clear();
  lanes.clear();
  field('result').replaceChildren();
  for (const [kind, title] of Object.entries(laneNames)) {
    const lane = field('column').content.firstElementChild.cloneNode(true);
    lane.dataset.kind = kind;
    lane.querySelector('h4').textContent = title;
    field('result').append(lane);
    lanes.set(kind,lane);
  }
  const filter = field('result-site');
  const previous = filter.value;
  filter.replaceChildren(new Option('全部站点',''));
  resultSites.clear();
  const available = new Map();
  for (const target of targets) {
    if (resultSites.has(target.site)) continue;
    const owner = sites.find(site => site.keys.some(key => key.id === target.site));
    const siteId = owner?.id ?? 'archived:'+target.site;
    resultSites.set(target.site, siteId);
    available.set(siteId, owner?.name ?? target.site);
  }
  for (const [id,name] of available) filter.add(new Option(name,id));
  if (available.has(previous)) filter.value = previous;
}

/** 筛选只改变可见行，保留已展开的候选排名；栏头计数跟随所选站点。 */
function filterResults() {
  const site = field('result-site').value, kind = field('result-state').value;
  const counts = {success:0, incomplete:0, pending:0};
  for (const entry of rankings.values()) {
    entry.card.hidden = !!site && entry.site !== site;
    if (!entry.card.hidden) counts[entry.kind]++;
  }
  for (const [key,lane] of lanes) {
    lane.hidden = Boolean(kind && kind !== key) || (key === 'pending' && counts.pending === 0);
    lane.querySelector('h4').textContent = `${laneNames[key]} · ${counts[key]}`;
    lane.querySelector('.fp-empty').hidden = counts[key] > 0;
  }
}

/** 按模型更新进度，并把批量结果保持为可扫描的单行列表。
 *
 * 评分详情只在模型完成采样后创建，避免轮询时反复重建 DOM，也避免把用户已经
 * 展开的候选排名收起。行内只放判断结果和必要的样本进度，完整证据交给 details
 * 按需展开，这样同一批几十个模型可以连续浏览。
 */
function render() {
  controls();
  field('results-panel').hidden = !run;
  if (!run) return;
  const targets = run.targets || [run];
  if (rankedRun !== run.id) { startResultView(targets); rankedRun = run.id; }
  const states = {queued:'排队中',running:'采样中',cancelled:'已停止',complete:'采样结束'};
  const finished = targets.filter(target => target.state === 'complete').length;
  const failures = targets.reduce((total,target) => total + target.samples.filter(sample => sample.state === 'failed').length, 0);
  field('status').textContent = `${states[run.state]} · ${finished}/${targets.length} 个模型完成采样` + (failures ? ` · ${failures} 条采样失败` : '');
  field('retry').hidden = !failures || run.state === 'running';
  field('retry').textContent = `重试整批失败样本（最多 ${failures} 次请求）`;
  for (const target of targets) {
    const id = JSON.stringify([target.site,target.model]);
    // 保留列表行，轮询其他模型时不会收起用户正在查看的排名或移走键盘焦点。
    if (!rankings.has(id)) {
      const card = document.createElement('details'), line = document.createElement('summary');
      const title = document.createElement('strong'), channel = document.createElement('small');
      const match = document.createElement('span'), used = document.createElement('span'), probability = document.createElement('span');
      const detail = document.createElement('div'), progress = document.createElement('p');
      card.className = 'fp-result-row'; line.className = 'fp-result-line';
      detail.className = 'fp-row-detail'; progress.className = 'fp-evidence';
      used.textContent = '—'; probability.textContent = '—';
      title.textContent = target.model; channel.textContent = channels.get(target.site)?.label || target.site;
      line.append(title,channel,match,used,probability); detail.append(progress);
      card.append(line,detail);
      lanes.get('pending').querySelector('.fp-rows').append(card);
      rankings.set(id,{card,site:resultSites.get(target.site),kind:'pending',match,used,probability,detail,progress,scored:false});
    }
    const entry = rankings.get(id);
    const done = target.samples.filter(sample => ['complete','failed'].includes(sample.state)).length;
    const errors = target.samples.filter(sample => sample.state === 'failed').map(sample => sample.reason || '请求失败');
    const waiting = target.samples.find(sample => sample.state === 'retrying');
    const attempts = target.samples.reduce((total,sample) => total + (sample.attempts ?? (sample.state === 'queued' ? 0 : 1)), 0);
    entry.progress.textContent = `${states[target.state]} · ${done}/3 · 已请求 ${attempts} 次` +
      (errors.length ? ` · ${errors.length} 条失败：${[...new Set(errors)].join('、')}` : '') +
      (waiting ? ` · ${waiting.reason}，等待重试` : '');
    if (entry.scored) continue;
    entry.match.textContent = waiting ? '等待重试' : `${states[target.state]} · ${done}/3`;
    if (['complete','cancelled'].includes(target.state) && detector) {
      const analysis = analyzeSharedOutputs(target.samples, bank, detector, {allowPartial:true});
      entry.match.textContent = analysis.results.length ? analysis.prediction_name : errors[0] || analysis.evidence.label;
      if (target.state === 'cancelled') entry.match.textContent = `已停止 · ${entry.match.textContent}`;
      entry.match.classList.toggle('fp-no-match', !analysis.results.length);
      entry.used.textContent = `${analysis.used_outputs}/3`;
      // 部分样本能排出候选，但不能把缺少的校准概率显示成零。
      const probability = analysis.results[0]?.probability;
      if (probability != null) entry.probability.textContent = (100 * probability).toFixed(1) + '%';
      entry.detail.append(scoreDetails(analysis));
      // 样本可能返回成功但有效数字不足，归栏必须用评分器的有效数。
      entry.kind = analysis.used_outputs === 3 ? 'success' : 'incomplete';
      lanes.get(entry.kind).querySelector('.fp-rows').append(entry.card);
      entry.scored = true;
    }
  }
  filterResults();
}

/** 展开时显示同一次评分的证据和候选，不发起二次检测。
 * @param {object} analysis 检测器返回的结果，样本不足时可能没有候选。
 * @return {DocumentFragment} 证据说明和至多五条候选。
 */
function scoreDetails(analysis) {
  const result = document.createDocumentFragment(), description = document.createElement('p');
  description.textContent = `有效样本 ${analysis.used_outputs}/3。${analysis.evidence.reason}`;
  description.className = 'fp-evidence'; result.append(description);
  if (analysis.results.length) {
    const table = document.createElement('table');
    const header = table.createTHead().insertRow();
    for (const title of ['候选模型','匹配分数','库内概率']) { const th = document.createElement('th'); th.textContent = title; header.append(th); }
    const body = table.createTBody();
    for (const item of analysis.results.slice(0,5)) {
      const row = body.insertRow();
      for (const value of [item.display_name,item.score.toFixed(3),item.probability == null ? '—' : (100*item.probability).toFixed(1)+'%']) row.insertCell().textContent = value;
    }
    result.append(table);
  }
  return result;
}

/** 页面离开或被重新打开后丢弃旧轮询，重连仅查询本机状态。 */
async function poll(serial) {
  clearTimeout(timer);
  try {
    const response = await request('/api/fingerprint');
    if (serial !== version) return;
    run = response.run; render();
    // 只有批次状态改变才刷新可见榜单，避免轮询反复重算历史证据。
    const terminal = run?.state === 'running' ? null : run?.id;
    if (terminal !== boardRun) { boardRun = terminal; if (terminal && !field('board-pane').hidden) showBoard(); }
    if (run?.state !== 'running') return;
  } catch (error) { if (serial === version) field('error').textContent = error.message; }
  if (serial === version) timer = setTimeout(() => poll(serial), 1200);
}

/** 初次打开才加载检测器。同一页面固定使用一版，刷新后可以读取启动时下载的新版。 */
async function enter(serial) {
  loading = true; controls(); field('error').textContent = '';
  try {
    if (!detector) {
      const metadata = await request('/api/fingerprint/library');
      const response = await fetch(metadata.detector_url);
      if (!response.ok) throw Error('读取指纹检测器失败');
      const artifact = decodeDetector(new Uint8Array(await response.arrayBuffer()));
      if (!supportsSharedDetector(metadata,artifact) || metadata.detector_reference !== artifact.source_reference_sha256) throw Error('样本库与检测器版本不匹配');
      bank=metadata; detector=artifact; library();
    }
    const directory = await request('/api/site-directory');
    if (serial !== version) return;
    const previousSite = field('site').value;
    sites = directory.sites;
    channels.clear();
    for (const site of directory.sites) for (const key of site.keys) if (key.enabled && key.has_key) channels.set(key.id,{...key,label:site.name+' / '+key.name});
    field('site').replaceChildren(...Array.from(channels.values(),key=>new Option(key.label,key.id)));
    if (channels.has(previousSite)) field('site').value = previousSite;
    for (const [id,target] of selected) if (!channels.has(target.site)) selected.delete(id);
    if (!channels.size) field('error').textContent = '请先在站点管理中启用一把 Key。';
    await Promise.all([models(),poll(serial),showBoard()]);
  } catch (error) { if (serial === version) field('error').textContent=error.message; }
  finally { if (serial === version) { loading=false; controls(); } }
}

document.addEventListener('view-change',event=>{
  clearTimeout(timer); ++version; ++modelVersion;
  if (event.detail==='fingerprint') enter(version);
});
field('search').addEventListener('input',library);
field('result-site').addEventListener('change',filterResults);
field('result-state').addEventListener('change',filterResults);
field('detect-tab').addEventListener('click',()=>boardTab(false));
field('board-tab').addEventListener('click',()=>boardTab(true));
field('site').addEventListener('change',models);
field('auto-retry').addEventListener('change',selection);
enableModelDrag();
field('form').addEventListener('submit',async event=>{
  event.preventDefault(); if (field('start').disabled) return;
  const targets = Array.from(selected.values());
  // 回包丢失时，同一组选择重用请求标识，避免重复收费。
  const autoRetry = field('auto-retry').checked;
  if (!attempt || attempt.auto_retry!==autoRetry || JSON.stringify(attempt.targets)!==JSON.stringify(targets)) attempt={targets,auto_retry:autoRetry,id:crypto.randomUUID().replaceAll('-','')};
  submitting=true; controls(); field('error').textContent='';
  try { run=await request('/api/fingerprint/start',attempt); attempt=null; render(); if(location.hash==='#fingerprint') await poll(version); }
  catch(error){field('error').textContent=error.message;}
  finally{submitting=false;controls();}
});
field('retry').addEventListener('click',async()=>{
  if (!run || submitting || run.state==='running') return;
  // 补采也是计费请求；回包丢失时必须复用同一标识，且不能把旧按钮作用到新批次。
  if (attempt?.retry_of !== run.id) attempt={retry_of:run.id,id:crypto.randomUUID().replaceAll('-','')};
  submitting=true; controls(); field('error').textContent='';
  try { run=await request('/api/fingerprint/start',attempt); attempt=null; render(); if(location.hash==='#fingerprint') await poll(version); }
  catch(error){field('error').textContent=error.message;}
  finally{submitting=false;controls();}
});
field('stop').addEventListener('click',async()=>{
  if (!run) return;
  try{await request('/api/fingerprint/cancel',{id:run.id}); if(location.hash==='#fingerprint') await poll(version);}
  catch(error){field('error').textContent=error.message;}
});
