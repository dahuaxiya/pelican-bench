let sites=[], revision='', selectedId='', editing=null, saving=false;
const catalogs=new Map();
const panel = document.getElementById('view-sites');
const query = selector => panel.querySelector(selector);
const escapeText=value=>String(value).replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const current=()=>sites.find(site=>site.id===selectedId);
/** 从服务端确认的数据更新目录；新建站点时将选中态切换过去。 */
function applyDirectory(data,added=false){
  const previous=new Set(sites.map(site=>site.id));
  sites=data.sites;revision=data.revision;
  if(added)selectedId=sites.find(site=>!previous.has(site.id))?.id;
  if(!current())selectedId=sites[0]?.id||'';
  render();
}
/** 只过滤目录按钮，不自动切换右侧详情；避免用户搜索时意外编辑其他站点。 */
function filterSites(){
  const term=query('#site-filter').value.trim().toLowerCase();
  const buttons=[...query('.sites').children];
  buttons.forEach(button=>{button.hidden=!button.dataset.search.includes(term)});
  query('.no-match').hidden=!buttons.length||buttons.some(button=>!button.hidden);
}

/** 只展示已保存的模型选择；未固定清单时不能把空缓存显示为零个可用模型。
 * @param {Object} key 当前站点内的公开 Key 记录
 * @return {string} 已转义的模型清单及可键盘操作的展开入口
 */
function modelSummary(key){
  if(!key.configured)return '<span class="model-note">跟随上游模型目录</span>';
  if(!key.models.length)return '<span class="model-note">尚未选择模型</span>';
  const chips=key.models.map(model=>`<code>${escapeText(model)}</code>`);
  // 首屏控制在四个标签；保留其余模型全名，长清单不挤走下一把 Key。
  return chips.slice(0,4).join('')+(chips.length>4?`<details class="model-more"><summary>更多 ${chips.length-4} 个</summary><div class="models">${chips.slice(4).join('')}</div></details>`:'');
}

/** 站点和 Key 都按原 ID 定位，显示名称和搜索条件不参与取模型或保存操作。 */
function render(){
  query('#site-total').textContent=sites.length;
  query('#directory-summary').textContent=`${sites.length} 个站点 · ${sites.reduce((total,site)=>total+site.keys.length,0)} 把访问 Key`;
  query('.sites').innerHTML=sites.map(site=>`<button data-site="${escapeText(site.id)}" data-search="${escapeText((site.name+' '+site.url).toLowerCase())}" aria-pressed="${site.id===selectedId}"><span class="site-initial" aria-hidden="true">${escapeText(Array.from(site.name)[0]||'·')}</span><b>${escapeText(site.name)}</b><small>${site.keys.length} Key</small></button>`).join('');
  query('#site-switch').replaceChildren(...sites.map(site=>new Option(site.name+' · '+site.keys.length+' 把 Key',site.id,false,site.id===selectedId)));
  query('#site-switch').disabled=!sites.length;
  filterSites();
  const site=current();
  if(!site){query('article').innerHTML='<div class="empty"><h3>还没有站点</h3><p>先添加站点，再为它配置 Key 和模型。</p></div>';return}
  query('article').innerHTML=`<div class="banner"><div class="site-identity"><span class="site-emblem" aria-hidden="true">${escapeText(Array.from(site.name)[0]||'·')}</span><div><h2>${escapeText(site.name)}</h2><code>${escapeText(site.url)}</code></div></div><button id="editSite">编辑站点</button></div>
    <div class="bar"><div><h3>访问 Key</h3><small>${site.keys.filter(key=>key.enabled).length} / ${site.keys.length} 把已启用</small></div><button id="addKey">＋ 添加 Key</button></div>
    <div class="keys">${site.keys.map(key=>`<section class="key"><div class="rowhead"><div class="key-identity"><h4>${escapeText(key.name)}</h4><span class="state" data-enabled="${key.enabled===true}">${key.enabled?'已启用':'已停用'}</span></div><button data-edit="${escapeText(key.id)}" aria-label="编辑 ${escapeText(key.name)}">编辑</button></div>
    <div class="model-label">可用模型${key.configured?' · '+key.models.length:''}</div><div class="models">${modelSummary(key)}</div></section>`).join('')||'<div class="empty">还没有 Key。添加一把 Key 后，就可以获取模型。</div>'}</div>`;
}
/** 打开独立草稿；显示所属站点，防止跨站重名 Key 误认，编辑时不回填已保存的凭据。
 * @param {string} kind 站点或 Key
 * @param {Object} item 可选的原始记录，仅编辑已有条目时传入
 */
function openEditor(kind,item){
  editing={kind,item,deleting:false,catalog:[...new Set([...(catalogs.get(item?.id)||[]),...(item?.models||[])])],selected:new Set(item?.models||[]),changed:false};
  const isSite=kind==='站点';
  query('#editor-context').textContent=isSite?'站点目录':current().name+' / 访问 Key';
  query('#title').textContent=(item?'编辑':'添加')+kind;
  query('#fields').innerHTML=`<label>${kind}名称<input name="label" required maxlength="80" value="${escapeText(item?.name||'')}"></label>`+
    (isSite?`<label>接口地址<input name="url" required type="url" placeholder="https://example.com/v1" value="${escapeText(item?.url||'')}"></label>${item?.keys.length?'<small>更换接口地址将停用该站全部 Key，请重新录入凭据。</small>':''}`:
    `<label>API Key<input type="password" id="secret" autocomplete="new-password" ${item?.has_key?'':'required'} placeholder="${item?.has_key?'留空沿用已保存的密钥':'输入此渠道的密钥'}"></label>
    <div class="modelbar"><b>可用模型 <small id="count"></small></b><button type="button" id="fetchModels">获取模型</button></div>
    <small>点选或按住鼠标拖过多行。键盘可用空格切换。</small>
    <div class="choices" role="group" aria-label="可用模型"></div><small id="fetchStatus" role="status"></small>
    <div class="manual-row"><label>补充模型名称<input id="manualModel" placeholder="输入模型名称"></label><button id="appendModel" type="button">加入列表</button></div>
    <label class="check"><input type="checkbox" name="enabled" ${item?.enabled===false?'':'checked'}>启用此 Key</label>`);
  query('.remove').hidden=!item;
  query('.msg').textContent='';query('#save').textContent='保存';
  query('dialog').showModal();
  if(!isSite)setupChoices();
}
/** 候选项和勾选草稿分开保存，取消编辑或拉取失败时保留原配置。 */
function setupChoices(){
  const draft=editing, list=query('.choices'), count=query('#count');
  const fetchButton=query('#fetchModels'), status=query('#fetchStatus');
  let gesture=null, suppressClick=false;
  const tally=()=>{count.textContent=`${draft.selected.size} / ${draft.catalog.length}`};
  const draw=()=>{
    list.innerHTML=draft.catalog.map((name,index)=>`<label class="choice" data-index="${index}"><input type="checkbox" ${draft.selected.has(name)?'checked':''}>${escapeText(name)}</label>`).join('');
    tally();
  };
  draw();
  const refreshAccess=()=>{
    fetchButton.disabled=!draft.item?.has_key||Boolean(query('#secret').value);
    status.textContent=fetchButton.disabled?'请先保存密钥，再获取该 Key 的模型目录。':'';
  };
  refreshAccess();
  query('#secret').oninput=()=>{draft.request?.abort();refreshAccess()};
  fetchButton.onclick=async()=>{
    const controller=new AbortController();
    draft.request=controller;
    fetchButton.disabled=true;status.textContent='正在获取目录…';
    try{
      const response=await fetch('/api/models?catalog=1&refresh=1&site='+encodeURIComponent(draft.item.id),{signal:controller.signal});
      if(!response.ok)throw Error();
      const data=await response.json();
      if(data.error||!Array.isArray(data.models))throw Error();
      const names=data.models;
      if(controller.signal.aborted)return;
      // 刷新只更新候选项。保留已选旧模型，避免目录变更静默删除用户选择。
      catalogs.set(draft.item.id,names);
      draft.catalog=[...new Set([...names,...draft.selected])];draw();
      status.textContent=`已获取 ${names.length} 个模型`;
    }catch{if(!controller.signal.aborted)status.textContent='获取失败，请检查本机渠道后重试。'}
    finally{if(!controller.signal.aborted)fetchButton.disabled=false}
  };
  query('#appendModel').onclick=()=>{
    const input=query('#manualModel'), name=input.value.trim();
    if(!name)return;
    if(!draft.catalog.includes(name))draft.catalog.push(name);
    draft.selected.add(name);draft.changed=true;input.value='';draw();
  };
  list.onchange=event=>{
    const index=Number(event.target.closest('.choice').dataset.index), name=draft.catalog[index];
    if(event.target.checked)draft.selected.add(name);else draft.selected.delete(name);
    draft.changed=true;tally();
  };
  // 鼠标按下时确定整段手势的目标值。补齐两次指针事件之间跨过的行，快速拖动也能选全。
  const paint=index=>{
    for(let offset=Math.min(gesture.last,index);offset<=Math.max(gesture.last,index);offset++){
      list.children[offset].firstElementChild.checked=gesture.checked;
      const name=draft.catalog[offset];
      if(gesture.checked)draft.selected.add(name);else draft.selected.delete(name);
    }
    gesture.last=index;draft.changed=true;tally();
  };
  list.onpointerdown=event=>{
    const row=event.target.closest('.choice');
    if(!row||event.button!==0||event.pointerType==='touch')return;
    event.preventDefault();row.firstElementChild.focus({preventScroll:true});
    const index=Number(row.dataset.index);
    gesture={last:index,checked:!row.firstElementChild.checked};
    suppressClick=true;list.setPointerCapture(event.pointerId);paint(index);
  };
  list.onpointermove=event=>{
    if(!gesture)return;
    const bounds=list.getBoundingClientRect();
    if(event.clientY<bounds.top+14)list.scrollTop-=18;
    if(event.clientY>bounds.bottom-14)list.scrollTop+=18;
    const row=document.elementFromPoint(event.clientX,Math.max(bounds.top+2,Math.min(bounds.bottom-2,event.clientY)))?.closest('.choice');
    if(row&&list.contains(row))paint(Number(row.dataset.index));
  };
  list.onlostpointercapture=()=>{gesture=null;setTimeout(()=>{suppressClick=false},0)};
  list.onclick=event=>{if(suppressClick&&event.detail){event.preventDefault()}};
}
/** 删除时明确展示站点内一并移除的 Key 数量，取消会保留全部数据。 */
function confirmRemoval(){
  const {kind,item}=editing;
  editing.request?.abort();
  editing.deleting=true;
  query('#title').textContent='删除'+kind;
  query('#fields').textContent=`确定删除「${item.name}」${kind==='站点'?'及其 '+item.keys.length+' 把 Key':''}？`;
  query('.msg').textContent='';query('.remove').hidden=true;query('#save').textContent='确认删除';
  query('#cancel').focus();
}
/** 提交当前草稿；新增站点不绑定左侧选中的已有站点。
 * @param {SubmitEvent} event 站点或 Key 表单的原生提交事件
 */
async function submit(event){
  event.preventDefault();
  if(saving)return;
  const {kind,item,deleting}=editing;
  const isSite=kind==='站点', fields=event.currentTarget.elements;
  const action=(isSite?'site-':'key-')+(deleting?'delete':item?'edit':'add');
  const payload={revision,action};
  if(action!=='site-add')payload.site_id=isSite?item.id:current()?.id;
  if(!isSite&&item)payload.key_id=item.id;
  if(!deleting){
    payload.name=fields.label.value.trim();
    if(isSite){
      payload.url=fields.url.value.trim();
    }else{
      payload.enabled=fields.enabled.checked;payload.secret=query('#secret').value;
      // 只改名称/密钥时沿用原目录策略，显式勾选后才改为固定清单。
      if(editing.changed)payload.models=editing.catalog.filter(name=>editing.selected.has(name));
    }
  }
  saving=true;query('#save').disabled=true;query('#cancel').disabled=true;
  query('#fields').inert=true;query('.remove').disabled=true;
  try{
    const response=await fetch('/api/site-directory',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const data=await response.json();
    if(!response.ok)throw Error(data.error||'保存失败');
    if(item&&(deleting||payload.secret))catalogs.delete(item.id);
    applyDirectory(data,action==='site-add');query('dialog').close();
    document.dispatchEvent(new Event('site-directory-saved'));
    query('#pageStatus').textContent='已保存';
  }catch(error){query('.msg').textContent=error.message}
  finally{saving=false;query('#save').disabled=false;query('#cancel').disabled=false;query('#fields').inert=false;query('.remove').disabled=false}
}
query('#site-filter').addEventListener('input',filterSites);
query('#site-switch').addEventListener('change',event=>{selectedId=event.target.value;render()});
panel.addEventListener('click',event=>{
  const button=event.target.closest('button');if(!button)return;
  if(button.dataset.site){selectedId=button.dataset.site;render();query('.sites [aria-pressed=true]').focus()}
  else if(button.id==='addSite')openEditor('站点');
  else if(button.id==='editSite')openEditor('站点',current());
  else if(button.id==='addKey')openEditor('Key');
  else if(button.dataset.edit)openEditor('Key',current().keys.find(key=>key.id===button.dataset.edit));
  else if(button.classList.contains('remove'))confirmRemoval();
  else if(button.id==='cancel')query('dialog').close();
});
query('form').addEventListener('submit',submit);
query('dialog').addEventListener('close',()=>{editing?.request?.abort();query('#fields').replaceChildren()});
query('dialog').addEventListener('cancel',event=>{if(saving)event.preventDefault()});
/** 每次打开目录读取服务端最新状态；请求跨视图返回时，只采用最近一次结果。 */
let directoryRequest = 0;
document.addEventListener('view-change', async event => {
  if (event.detail !== 'sites') return;
  const request = ++directoryRequest;
  try {
    const response = await fetch('/api/site-directory');
    if (!response.ok) throw Error('站点读取失败，请刷新重试');
    const directory = await response.json();
    if (request !== directoryRequest || query('dialog').open) return;
    applyDirectory(directory);
    query('#addSite').disabled = false;
    query('#pageStatus').textContent = '';
  } catch (error) {
    if (request === directoryRequest) query('#pageStatus').textContent = error.message;
  }
});
