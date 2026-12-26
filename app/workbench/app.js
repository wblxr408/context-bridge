'use strict';
const {taskMetrics} = window.BridgeDashboard;
const $ = id => document.getElementById(id);
const statuses = {pending:'等待执行',running:'正在研究',completed:'已完成',paused:'已暂停',failed:'需要重新研究'};
const names = {extract:'提取记忆',discover:'检索官方资料',mcp:'读取远程记忆',answer:'生成候选回答',review:'核对候选依据',answer_revision:'修订候选回答',review_revision:'复核修订回答',analyze:'分析调用记录'};
let selected = null, current = null, generation = 0, timer = null, busy = false, taskFilter = 'all', savedTasks = [];
const node = (tag, text, cls) => { const el = document.createElement(tag); if(text !== undefined) el.textContent = text; if(cls) el.className = cls; return el; };
const csrfToken = () => document.querySelector('meta[name="bridge-csrf-token"]')?.content || '';
async function api(path, options={}) {
  const headers = {'Content-Type':'application/json', ...options.headers};
  const csrf = csrfToken();
  if (csrf && !headers['X-Workbench-CSRF']) headers['X-Workbench-CSRF'] = csrf;
  const res = await fetch(path, {credentials:'same-origin', ...options, headers});
  const data = await res.json();
  if(res.status === 401){
    $('operator-panel').hidden = false;
    $('connection').textContent = '待登录';
  }
  if(!res.ok) throw new Error(data.error || '请求未完成，请重试。');
  return data;
}
function message(text) { $('message').textContent=text; $('message').hidden=!text; }
const inspectorTabs = ['sources','events','receipt'];
function tab(which) { for(const name of inspectorTabs) { const on=name===which; $(name+'-tab').setAttribute('aria-selected',String(on)); $(name+'-tab').tabIndex=on?0:-1; $(name+'-panel').hidden=!on; } }
for(const name of inspectorTabs) { $(name+'-tab').onclick=()=>tab(name); $(name+'-tab').onkeydown=e=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(e.key)){e.preventDefault();const idx=inspectorTabs.indexOf(name);const next=e.key==='Home'?inspectorTabs[0]:e.key==='End'?inspectorTabs[inspectorTabs.length-1]:inspectorTabs[(idx+(e.key==='ArrowRight'?1:-1)+inspectorTabs.length)%inspectorTabs.length];tab(next);$(next+'-tab').focus();}}; }
function inspect(citation) { tab('sources'); const target=Array.from($('sources').children).find(el=>el.dataset.citation===citation); if(target){target.open=true;target.querySelector('summary').focus();target.scrollIntoView({block:'nearest',behavior:'auto'});} }
function metrics(task) {
  const data = taskMetrics(task);
  $('activity-state').textContent=task?(statuses[task.status]||task.status):'尚未开始';
  for(const [id,value,label] of [['progress',data.progress,'任务进度'],['source',data.sourceUse,'采用来源比例']]){
    $(id+'-arc').setAttribute('stroke-dasharray',`${value} 100`);
    $(id+'-dial').setAttribute('aria-valuenow',String(value));
    $(id+'-dial').setAttribute('aria-valuetext',task?`${label} ${value}%`:'尚未选择任务');
  }
  $('progress-value').textContent=task?data.progress+'%':'—';
  $('source-value').textContent=task?`${data.used}/${data.sources}`:'—';
  $('source-caption').textContent='采用来源 / 可用来源';
  $('token-value').textContent=data.tokens==null?'—':data.tokens.toLocaleString('zh-CN');
  $('token-note').textContent=data.unknownTokens?`${data.unknownTokens} 次用量未知`:(data.completedCalls?`${data.completedCalls} 次已返回调用`:'等待调用记录');
  $('spend-value').textContent=data.cost==null?'—':data.cost;
  const spend=[];
  if(data.failedCalls) spend.push(`含 ${data.failedCalls} 次失败`+(data.failedCost==null?'，费用未知':' $'+data.failedCost));
  if(data.unknownCosts) spend.push(`${data.unknownCosts} 次费用未知`);
  $('spend-note').textContent=spend.join(' · ')||(data.completedCalls?'来自网关费用报告':'不将未知记为零');
}
function renderAnswer(task) {
  const answer=$('answer'), budget=task.evidence_budget;
  answer.replaceChildren();
  if(task.answer?.status==='insufficient_evidence' && budget?.reason==='request_exceeds_daily_budget'){
    const count=n=>Object.assign(node('data',n.toLocaleString('zh-CN')),{value:String(n)});
    const daily=budget.max_tokens_per_day, available=budget.available_tokens_per_day??daily;
    answer.append('单次请求预计需预留 ',count(budget.estimate_tokens),' 个 token，超过可用日上限 ',
      count(available),' 个。');
    if(available<daily)answer.append('共享日总额为 ',count(daily),' 个，其中一部分已为其他任务保留。');
    answer.append('请缩小检索范围后重新提问，或调整日上限后沿用已保存的来源。');
    return;
  }
  answer.textContent=task.answer?.status==='insufficient_evidence'?'当前选定来源不足以支持回答。':task.answer?.answer||(task.status==='running'?'正在检索与核对。已完成的步骤会持续保存。':'任务结果将在这里显示。');
}
function showRoute(item,route) {
  if(!route || !['standard','oversize'].includes(route.name)) return;
  const label=route.name==='oversize'?'超大证据请求':'普通请求';
  const meter=node('meter');
  meter.max=route.limit_bytes;
  meter.value=route.request_bytes;
  meter.dataset.route=route.name;
  meter.setAttribute('aria-label',label+'字节占用');
  item.append(node('p',label+' · '+route.request_bytes.toLocaleString('zh-CN')+' / '+
    route.limit_bytes.toLocaleString('zh-CN')+' B'),meter);
}
function render(task) {
  current=task; $('main').classList.add('reading'); $('result').hidden=false; $('result-title').textContent=task.query;
  metrics(task);
  $('task-status').textContent=task.status==='completed'&&task.answer?.status==='insufficient_evidence'?'证据不足':statuses[task.status]||task.status; $('task-status').dataset.status=task.status;
  $('task-time').textContent='创建于 '+new Date(task.created_at).toLocaleString('zh-CN');
  $('quality-status').hidden=!task.review_required||task.evidence_budget?.reason==='request_exceeds_daily_budget';$('quality-status').textContent=task.status==='completed'&&!task.steps.length&&!task.sources.length&&task.answer?.status==='insufficient_evidence'?'没有选定来源，未调用模型。':task.quality?.state==='approved'?`精确引用与语义核对通过 · ${task.quality.attempts.length} 次候选`:task.quality?.state==='rejected'?'候选未通过核对，未发布回答。':'候选通过核对后才会发布。';
  $('reuse-sources').disabled=task.status!=='completed'||!task.sources.length;
  const snapshot=task.answer_context?.run_facts;$('accounting-snapshot').hidden=!snapshot;$('accounting-snapshot').textContent=snapshot?`综合前快照：${snapshot.completed_calls} 次已完成调用。不含本次综合、核对及后续分析；当前已报告费用见调用账本。`:'';
  resumeControl();
  renderAnswer(task);
  $('citations').replaceChildren(); for(const [i,cite] of (task.answer?.citations||[]).entries()){const b=node('button',`[${i+1}] `+(task.sources.find(s=>s.permalink===cite)?.title||cite),'citation');b.onclick=()=>inspect(cite);$('citations').append(b);}
  $('sources-empty').hidden=!!task.sources.length; $('evidence-count').textContent=String(task.sources.length);$('sources').replaceChildren();
  for(const source of task.sources){ const d=node('details',undefined,'source');d.dataset.citation=source.permalink;const summary=node('summary',source.title);summary.tabIndex=0;summary.append(node('small',(source.kind==='official_web'?'官方网页 · 版本 '+source.revision:source.kind==='remote_mcp'?'远程原文 · 版本 '+source.revision:'记忆原文')+' · '+source.permalink));d.append(summary);
    for(const support of task.answer?.support||[])if(support.citation===source.permalink)d.append(node('blockquote',support.quote));
    if(source.url){try{const url=new URL(source.url);if(url.protocol==='https:'){const a=node('a','打开原始网页');a.href=url.href;a.target='_blank';a.rel='noopener noreferrer';d.append(a);}}catch{}}
    d.append(node('div',source.excerpt,'excerpt'));$('sources').append(d); }
  $('source-warnings').replaceChildren(...(task.source_warnings||[]).map(t=>node('p',t)));
  $('timeline').replaceChildren();$('ledger').replaceChildren();
  const firstLarge=task.steps.find(step=>step.request_route?.name==='oversize');
  for(const step of task.steps){const result=step.result, meta=result?.usage?.otari||{};const item=node('li');item.append(node('strong',names[step.name]||step.name),node('p',step.state==='completed'?'已保存结果':'请求已准备，等待完成','muted'));
    showRoute(item,step.request_route);
    if(step===firstLarge)item.append(node('p','超大证据请求与普通请求共用调用次数和 token 预算。'));
    if(meta.request_id)item.append(node('p',meta.request_id,'muted'));
    if(step.arguments.role==='review'&&result?.value){item.append(node('p',result.value.approved?'审查通过':'需要修订'));for(const issue of result.value.issues||[])item.append(node('p',issue));}
    for(const tool of result?.tool_calls||[]){const details=node('details');details.append(node('summary',`${tool.type||'tool'} · ${tool.status||'未知'}`),node('pre',JSON.stringify(tool,null,2)));item.append(details);} $('timeline').append(item);
  }
  const attempts=Array.isArray(task.billing_attempts)?task.billing_attempts:
    task.steps.filter(s=>s.result).map(s=>({step:s.name,state:'succeeded',usage:s.result.usage}));
  for(const attempt of attempts){
    const usage=attempt.usage||{}, meta=usage.otari||{};
    const tr=node('tr'), label=node('td',names[attempt.step]||attempt.step);
    tr.dataset.state=attempt.state;
    const state=attempt.state==='failed'?'失败':attempt.state==='succeeded'?'完成':attempt.state;
    label.append(node('small',state+' · '+(meta.request_id||attempt.call_id||'请求编号未报告')));
    tr.append(label,node('td',meta.model||'未报告'),node('td',`${usage.input_tokens??'?'} / ${usage.output_tokens??'?'}`),
      node('td',meta.cost_usd==null?'未知':'$'+meta.cost_usd),node('td',meta.fallback===true?'是':meta.fallback===false?'否':'未知'));
    $('ledger').append(tr);
  }
  const totals=taskMetrics(task);
  const complete=taskMetrics({billing_attempts:attempts.filter(a=>a.state==='succeeded')});
  const charges=[totals.cost==null?'暂无费用报告':`已报告 $${totals.cost}`];
  if(complete.completedCalls) charges.push(`完成 ${complete.completedCalls} 次 `+(complete.cost==null?'费用未知':'$'+complete.cost));
  if(totals.failedCalls) charges.push(`失败 ${totals.failedCalls} 次 `+(totals.failedCost==null?'费用未知':'$'+totals.failedCost));
  if(totals.unknownCosts) charges.push(`${totals.unknownCosts} 次费用未知`);
  $('cost-total').textContent=charges.join(' · ');
  $('analysis-section').hidden=!task.analysis;if(task.analysis){$('analysis-status').textContent=task.analysis.verified?'已取得成功执行记录。':'未取得成功执行记录；下面的说明不证明工具已运行。';$('analysis-output').textContent=task.analysis.executions.map(t=>t.stdout).join('\n')||task.analysis.description;}
  if(task.mcp_evidence){const item=node('li',task.mcp_evidence.verified?'MCP：已取得完成记录。':'MCP：缺少完成记录。');$('timeline').append(item);}
}
let nextCursor=null, totalTasks=0, pageVersion=0, pollVersion=0, away=false;
let submittedVersion=null;
const taskURL=id=>'/api/tasks/'+encodeURIComponent(id);
const mayRebind=task=>task?.status==='paused'&&task.resume_reason==='configuration';
const isActive=task=>['pending','running'].includes(task?.status);
function resumeControl(){
  const b=$('resume');
  const rebind=mayRebind(current);
  b.hidden=!current || (!isActive(current)&&current.status!=='paused');
  b.disabled=busy || current?.id!==selected || submittedVersion!==null || !(current?.can_resume||rebind);
  b.textContent=rebind?'使用最新配置并继续':current?.status==='running'&&current.can_resume?'接管中断任务':'继续任务';
  b.title=rebind?'从本机启动配置重新读取模型和 MCP 服务，继续尚未派发的步骤':'';
  const reason={
    configuration:'请先更新本机研究配置，再使用最新配置继续。',
    reconciliation_required:'请先核对已有派发记录，当前请求无法再次提交。',
    replay_expired:'请求已超过重放期限，请核对既有结果后创建新任务。'
  }[current?.resume_reason];
  const error=current?.error;
  const details=[error&&error.message+' ('+error.kind+')',reason].filter(Boolean);
  $('task-error').hidden=!details.length;
  $('task-error').textContent=details.join(' ');
}
function renderHistory(){
  const list=$('task-list');
  list.replaceChildren();
  $('workspace-count').textContent=totalTasks?`已显示 ${savedTasks.length} / ${totalTasks} 项研究`:'暂无任务';
  if(!savedTasks.length){
    list.append(node('p',taskFilter==='all'?'还没有研究任务。':taskFilter==='continue'?'没有待继续的任务。':'还没有已完成的任务。','empty-history'));
  }
  for(const task of savedTasks){
    const b=node('button',undefined,'history-item'+(selected===task.id?' active':''));
    b.type='button'; b.dataset.status=task.status;
    if(selected===task.id) b.setAttribute('aria-current','true');
    b.append(node('strong',task.query),node('small',(statuses[task.status]||task.status)+' · '+new Date(task.created_at).toLocaleDateString('zh-CN')));
    b.onclick=()=>openTask(task.id);
    list.append(b);
  }
  if(nextCursor){
    const more=node('button','加载更早的任务','history-item');
    more.type='button';
    more.onclick=async()=>{
      more.disabled=true;
      try{await loadPage(nextCursor);}
      catch(e){message(e.message);more.disabled=false;}
    };
    list.append(more);
  }
}
async function loadPage(cursor=null){
  const version=++pageVersion;
  const params=new URLSearchParams({limit:'30',status:taskFilter});
  if(cursor) params.set('cursor',cursor);
  const page=await api('/api/tasks?'+params);
  if(version!==pageVersion) return;
  savedTasks=cursor?savedTasks.concat(page.items):page.items;
  nextCursor=page.next_cursor;
  totalTasks=page.total;
  const billing=page.unassigned_billing;
  $('unassigned-billing').hidden=!billing?.calls;
  $('unassigned-billing').textContent=billing?.calls?
    `全库待归属 ${billing.calls} 次 · 已报告 $${billing.known_cost_usd}`+(billing.unpriced?` · ${billing.unpriced} 次费用未知`:''):'';
  renderHistory();
}
for(const button of document.querySelectorAll('[data-filter]')){
  button.onclick=async()=>{
    taskFilter=button.dataset.filter;
    for(const b of document.querySelectorAll('[data-filter]')) b.setAttribute('aria-pressed',String(b===button));
    nextCursor=null; savedTasks=[]; totalTasks=0; renderHistory();
    try{await loadPage();}catch(e){message(e.message);}
  };
}
function refreshSummary(task){
  const index=savedTasks.findIndex(row=>row.id===task.id);
  if(index!==-1){
    if(taskFilter==='continue'&&!(task.can_resume||mayRebind(task))){
      savedTasks.splice(index,1); totalTasks=Math.max(0,totalTasks-1);
    }else{
      Object.assign(savedTasks[index],{status:task.status,version:task.version,
        can_resume:task.can_resume,resume_reason:task.resume_reason});
    }
  }
  renderHistory();
}
function stopPolling(){
  pollVersion++;
  clearTimeout(timer); timer=null;
}
function watching(){
  return !document.hidden&&!away&&current?.id===selected&&(isActive(current)||submittedVersion!==null);
}
function schedule(delay=1200){
  stopPolling();
  if(!watching()) return;
  const version=pollVersion;
  timer=setTimeout(()=>poll(selected,version,delay),delay);
}
async function openTask(id,submitted=null){
  selected=id; current=null; submittedVersion=submitted;
  const version=++generation;
  stopPolling(); resumeControl(); message('');
  $('result').hidden=true;
  try{
    const task=await api(taskURL(id));
    if(version!==generation) return;
    if(task.version!==submittedVersion) submittedVersion=null;
    render(task); refreshSummary(task); schedule();
  }catch(e){if(version===generation) message(e.message);}
}
async function poll(id,version,delay){
  const stale=()=>version!==pollVersion||selected!==id||!watching();
  if(stale()) return;
  const slower=Math.min(30000,Math.max(1200,delay*2));
  try{
    const status=await api(taskURL(id)+'/progress');
    if(stale()) return;
    if(status.version!==current.version||status.status!==current.status){
      const task=await api(taskURL(id));
      if(stale()) return;
      submittedVersion=null;
      render(task); refreshSummary(task); schedule();
    }else{
      if(current.can_resume!==status.can_resume||current.resume_reason!==status.resume_reason){
        Object.assign(current,status);
        resumeControl(); refreshSummary(current);
      }
      schedule(slower);
    }
  }catch(e){if(!stale()){message(e.message);schedule(slower);}}
}
document.addEventListener('visibilitychange',()=>document.hidden?stopPolling():schedule(0));
window.addEventListener('pagehide',()=>{away=true;stopPolling();});
window.addEventListener('pageshow',()=>{if(away){away=false;schedule(0);}});
$('research-form').onsubmit=async event=>{
  event.preventDefault();
  if(busy) return;
  const payload={query:$('question').value,web:$('web').checked,analyze:$('analyze').checked,
    mcp:$('mcp').checked,source_policy:$('source-policy').value};
  const evidence=$('evidence-task');
  if(evidence.value) payload.evidence_task_id=evidence.value;
  if($('scope').value.trim()) payload.scope=$('scope').value.trim();
  if($('conversation').value.trim()) payload.event={user:$('conversation').value,final:''};
  if(payload.source_policy==='remote_only'){
    if(payload.event||payload.web) return message('仅远程来源无法使用本地对话或网页。请清空对话并关闭网页检索。');
    const reuseRemote=evidence.value&&evidence.dataset.remote==='true';
    if(!reuseRemote&&(!payload.mcp||$('mcp').disabled)) return message('仅远程来源需要启用已配置的 MCP 服务，或复用含远程原文的任务。');
  }
  message('');busy=true;resumeControl();$('submit').disabled=true;$('submit-label').textContent='正在创建…';
  const version=generation;
  try{
    const task=await api('/api/tasks',{method:'POST',body:JSON.stringify(payload)});
    if(version===generation) await openTask(task.id);
    await loadPage();
  }catch(e){message(e.message);}
  finally{busy=false;resumeControl();$('submit').disabled=false;$('submit-label').textContent='开始研究';}
};
$('resume').onclick=async()=>{
  if(busy||!current||current.id!==selected||$('resume').disabled) return;
  const id=selected, submitted=current.version, version=generation;
  const action=mayRebind(current)?'/rebind':'/resume';
  busy=true;resumeControl();
  try{
    await api(taskURL(id)+action,{method:'POST',body:'{}'});
    if(version===generation) await openTask(id,submitted);
  }catch(e){if(version===generation) message(e.message);}
  finally{busy=false;resumeControl();}
};
$('refresh').onclick=()=>loadPage().catch(e=>message(e.message));
$('new-task').onclick=()=>{selected=null;current=null;generation++;stopPolling();$('main').classList.remove('reading');$('result').hidden=true;$('sources').replaceChildren();$('timeline').replaceChildren();$('evidence-count').textContent='0';$('sources-empty').hidden=false;$('research-form').reset();$('evidence-task').value='';$('reuse-note').hidden=true;$('conversation').disabled=false;$('scope').disabled=false;metrics(null);message('');loadPage().catch(e=>message(e.message));$('question').focus();};
$('reuse-sources').onclick=()=>{if(!current||current.status!=='completed')return;const previous=current;$('new-task').onclick();$('question').value=previous.query;$('evidence-task').value=previous.id; $('evidence-task').dataset.remote=String(previous.sources.some(s=>s.kind==='remote_mcp'));$('source-policy').value=previous.source_policy||'all';$('reuse-note').textContent='沿用此任务已保存的来源，不重新采集；可修改问题和引用范围。';$('reuse-note').hidden=false;$('conversation').disabled=true;$('scope').value=previous.scope||'';$('scope').disabled=true;};
$('example').onclick=()=>{$('question').value='退款任务重试时，怎样确保只产生一次业务效果？';$('conversation').value='退款请求可能重复传输，但必须保持幂等；同一退款业务只能产生一次实际退款效果。';$('conversation').closest('details').open=true;$('web').checked=false;$('analyze').checked=false;$('question').focus();};
$('scene-web').onclick=()=>{$('question').value='functools.lru_cache 能保证并发时底层函数只执行一次吗？请核对 Python 官方文档并说明边界。';$('conversation').value='';$('web').checked=true;$('analyze').checked=false;$('question').focus();};
$('scene-analysis').onclick=()=>{$('question').value='结合退款重试的幂等约定回答，并分析本次模型调用记录、费用报告和未知项。';$('conversation').value='';$('web').checked=false;$('analyze').checked=true;$('question').focus();};
function formatUnknownCount(val){ return val == null ? '—' : Number(val).toLocaleString('zh-CN'); }
function formatIsoTime(raw){
  if(!raw) return '—';
  const d = new Date(raw);
  return Number.isNaN(d.getTime()) ? String(raw) : d.toLocaleString('zh-CN');
}
function grantFeedback(text, isError=false){
  const el = $('grant-feedback');
  if(!el) return;
  el.textContent = text || '';
  el.classList.toggle('is-error', Boolean(isError));
  el.hidden = !text;
}
function renderGrantsList(grants){
  const list = $('scope-grants-list');
  if(!list) return;
  list.replaceChildren();
  const active = (grants || []).filter(g => g.active !== false);
  if($('grants-list-count')) $('grants-list-count').textContent = String(active.length);
  if(!active.length){
    list.append(node('li', '当前没有有效跨作用域授权。', 'muted'));
    return;
  }
  for(const g of active){
    const li = node('li', undefined, 'gov-grant-item');
    const top = node('div', undefined, 'gov-grant-top');
    top.append(
      node('span', g.target_scope, 'gov-grant-scope'),
      node('span', g.grant_mode === 'once' ? '单次 once' : '持续 multi', 'mode-badge ' + (g.grant_mode === 'once' ? 'once' : 'multi'))
    );
    const usesTxt = g.grant_mode === 'once'
      ? ('剩余 ' + (g.uses_remaining == null ? '—' : g.uses_remaining) + ' 次')
      : ('已用 ' + (g.used_count == null ? '—' : g.used_count) + ' 次 · 时效内持续');
    const meta = node('div', usesTxt + ' · 到期 ' + formatIsoTime(g.expires_at), 'gov-grant-meta');
    meta.append(node('div', '会话 ' + (g.session_id || '—') + ' · 绑定 ' + (g.bound_scope || '—'), 'gov-grant-scope'));
    const reason = node('div', g.reason || '—', 'gov-grant-reason');
    const foot = node('div', undefined, 'gov-grant-foot');
    foot.append(node('span', '签发人 ' + (g.issued_by || '—'), 'gov-grant-meta'));
    const revokeBtn = node('button', '撤销', 'gov-revoke-btn');
    revokeBtn.type = 'button';
    revokeBtn.onclick = async () => {
      revokeBtn.disabled = true;
      grantFeedback('');
      try{
        await api('/api/scope-grants/' + encodeURIComponent(g.grant_id), {method:'DELETE'});
        grantFeedback('已撤销授权：' + g.target_scope);
        await loadGovernance();
      }catch(err){
        grantFeedback(err.message, true);
        revokeBtn.disabled = false;
      }
    };
    foot.append(revokeBtn);
    li.append(top, meta, reason, foot);
    list.append(li);
  }
}
function renderScopeAudit(entries){
  const list = $('scope-audit-list');
  if(!list) return;
  list.replaceChildren();
  const items = entries || [];
  if($('scope-audit-count')) $('scope-audit-count').textContent = String(items.length);
  if(!items.length){
    list.append(node('li', '暂无跨作用域审计记录。', 'muted'));
    return;
  }
  for(const e of items){
    const li = node('li', undefined, 'gov-audit-item');
    const row = node('div', undefined, 'gov-audit-row');
    const isExhausted = e.decision === 'denied' && e.reason === 'grant_exhausted';
    const badgeLabel = isExhausted ? 'grant_exhausted' : (e.decision || '未知');
    const badgeCls = e.decision === 'allowed_via_grant' ? 'allowed' : (isExhausted ? 'exhausted' : 'denied');
    row.append(
      node('strong', (e.tool_name || 'tool') + ' · ' + (e.requested_scope || e.requested_identifier || '—')),
      node('span', badgeLabel, 'mode-badge ' + badgeCls)
    );
    const modeNote = e.grant_mode ? (' · 模式 ' + e.grant_mode) : '';
    li.append(
      row,
      node('span', formatIsoTime(e.timestamp) + modeNote + (e.reason ? (' · ' + e.reason) : ''), 'gov-grant-meta')
    );
    list.append(li);
  }
}
async function loadGovernance(){
  if(!$('scope-governance-panel')) return;
  try{
    const status = await api('/api/governance-status');
    $('scope-db-path').textContent = status.scope_db_path || '未连接数据库';
    $('receipt-availability').textContent = status.nli_available
      ? '本地 NLI 模型可用。机检结果仅供参考。'
      : '本地 NLI 模型不可用。离线规则检查不能证明语义一致。';
    const mode = $('receipt-mode');
    mode.querySelector('[value="machine"]').disabled = !status.nli_available;
    $('gov-active-count').textContent = formatUnknownCount(status.active_grants_count);
    $('gov-mode-split').textContent = formatUnknownCount(status.active_once_grants_count) + ' / ' + formatUnknownCount(status.active_multi_grants_count);
    $('gov-denied-count').textContent = formatUnknownCount(status.recent_audit_denied_count);
    $('gov-nli-cache').textContent = formatUnknownCount(status.nli_memo_cache_entries);
    if(status.a2abreak_baseline && $('gov-baseline-tag')){
      $('gov-baseline-tag').textContent = 'A2ABreak ' + status.a2abreak_baseline;
    }
  }catch(_e){
    $('scope-db-path').textContent = status.scope_db_path || '未连接数据库';
    $('receipt-availability').textContent = status.nli_available
      ? '本地 NLI 模型可用。机检结果仅供参考。'
      : '本地 NLI 模型不可用。离线规则检查不能证明语义一致。';
    const mode = $('receipt-mode');
    mode.querySelector('[value="machine"]').disabled = !status.nli_available;
    $('gov-active-count').textContent = '—';
    $('gov-mode-split').textContent = '— / —';
    $('gov-denied-count').textContent = '—';
    $('gov-nli-cache').textContent = '—';
  }
  try{
    const [grantsRes, auditRes] = await Promise.all([
      api('/api/scope-grants?active_only=true'),
      api('/api/scope-audit?limit=30')
    ]);
    renderGrantsList(grantsRes.grants);
    renderScopeAudit(auditRes.entries);
  }catch(err){
    if($('scope-grants-list')){
      $('scope-grants-list').replaceChildren(node('li', '无法读取授权列表：' + err.message, 'muted'));
    }
  }
}
if($('scope-grant-form')){
  $('scope-grant-form').onsubmit = async event => {
    event.preventDefault();
    const btn = $('grant-submit');
    btn.disabled = true;
    grantFeedback('');
    const minutes = Number($('grant-duration').value);
    const session = $('grant-session-id').value.trim();
    const bound = $('grant-bound-scope').value.trim();
    if(!session && !bound){
      grantFeedback('请填写会话 ID 或绑定作用域。', true);
      $('grant-session-id').focus();
      btn.disabled = false;
      return;
    }
    const payload = {
      session_id: session || undefined,
      bound_scope: bound || undefined,
      target_scope: $('grant-target-scope').value.trim(),
      grant_mode: $('grant-mode').value,
      ttl_seconds: Math.round(minutes * 60),
      reason: $('grant-reason').value.trim()
    };
    try{
      const created = await api('/api/scope-grants', {method:'POST', body:JSON.stringify(payload)});
      $('grant-target-scope').value = '';
      $('grant-reason').value = '';
      $('grant-mode').value = 'once';
      grantFeedback('已签发 ' + (created.grant_mode === 'once' ? '单次 once' : '持续 multi') + ' 授权：' + created.target_scope);
      await loadGovernance();
    }catch(err){
      grantFeedback(err.message, true);
    }finally{
      btn.disabled = false;
    }
  };
}
if($('gov-refresh')){
  $('gov-refresh').onclick = () => loadGovernance();
}
function renderReceiptResult(res){
  const box = $('receipt-verify-result');
  if(!box) return;
  box.replaceChildren();
  const status = res.status || 'unknown';
  const cls = status === 'machine_verified' ? 'verified' : (status === 'machine_contradicted' ? 'contradicted' : 'unsupported');
  const banner = node('div', undefined, 'receipt-banner');
  banner.append(
    node('span', status, 'receipt-verdict-badge ' + cls),
    node('span', '自动激活：' + (res.auto_activate_allowed ? '允许' : '禁止') + ' · ' +
      (res.verify_mode === 'structural' ? '仅结构检查' : res.offline ? '离线规则' :
        res.nli_available ? '本地 NLI' : '本地 NLI 不可用'), 'muted')
  );
  box.append(banner);
  if(res.semantic_alignment){
    box.append(node('p', '语义对齐判定：' + res.semantic_alignment, 'muted'));
  }
  const reqs = res.verification?.requirements || [];
  const ul = node('ul', undefined, 'receipt-req-list');
  for(const r of reqs){
    const li = node('li', undefined, 'receipt-req-item');
    const head = node('div', undefined, 'gov-grant-top');
    const rCls = r.verdict === 'verified' ? 'verified' : (r.verdict === 'contradicted' ? 'contradicted' : 'unsupported');
    head.append(
      node('strong', (r.id || 'R?') + ' · r' + (r.revision ?? '—')),
      node('span', r.verdict || 'unknown', 'receipt-verdict-badge ' + rCls)
    );
    li.append(head);
    li.append(node('span', '原因：' + (r.reason || '—') + (r.short_circuited ? '（确定性短路）' : ''), 'gov-grant-meta'));
    const guards = r.guards || [];
    if(guards.length){
      const gl = node('ul', undefined, 'receipt-guard-list');
      for(const g of guards){
        gl.append(node('li', (g.kind || 'guard') + ': ' + (g.detail || '')));
      }
      li.append(gl);
    }
    const claims = r.forward_claims || [];
    const scored = claims.filter(c => c.forward_nli);
    if(scored.length){
      const topNli = scored[0].forward_nli;
      li.append(node('span', 'NLI (ent/con/neu): ' + Number(topNli.entailment).toFixed(2) + ' / ' + Number(topNli.contradiction).toFixed(2) + ' / ' + Number(topNli.neutral).toFixed(2), 'gov-grant-meta'));
    } else {
      li.append(node('span', 'NLI 分数：—（未调用 NLI）', 'gov-grant-meta'));
    }
    ul.append(li);
  }
  if(!reqs.length){
    ul.append(node('li', '未返回逐条需求机检明细。', 'muted'));
  }
  box.append(ul);
  box.hidden = false;
}
if($('receipt-verify-form')){
  $('receipt-verify-form').onsubmit = async event => {
    event.preventDefault();
    const errEl = $('receipt-verify-error');
    const resEl = $('receipt-verify-result');
    const btn = $('receipt-verify-submit');
    errEl.hidden = true;
    errEl.textContent = '';
    resEl.hidden = true;
    let requirementsObj, receiptObj;
    try{
      requirementsObj = JSON.parse($('receipt-requirements-input').value);
      receiptObj = JSON.parse($('receipt-payload-input').value);
    }catch(_err){
      errEl.textContent = '请输入合法的 requirements 与 receipt JSON 对象。';
      errEl.hidden = false;
      return;
    }
    btn.disabled = true;
    try{
      const data = await api('/api/verify-receipt', {
        method:'POST',
        body:JSON.stringify({
          requirements: requirementsObj,
          receipt: receiptObj,
          verify_mode: $('receipt-mode').value === 'structural' ? 'structural' : 'machine',
          offline: $('receipt-mode').value !== 'machine'
        })
      });
      renderReceiptResult(data);
      await loadGovernance();
    }catch(err){
      errEl.textContent = err.message;
      errEl.hidden = false;
    }finally{
      btn.disabled = false;
    }
  };
}
// File.arrayBuffer preserves original UTF-8 bytes, BOM and CRLF. A textarea
// expresses exactly its current value, including leading and trailing spaces.
async function signedInput(id, required){
  const file = $(id + '-file').files[0];
  const raw = $(id + '-raw').value;
  if(file && raw) throw new Error('文件和原文只能选择一种。');
  if(!file && !raw){
    if(required) throw new Error('请选择清单文件或粘贴原文。');
    return undefined;
  }
  if(file && file.size > 196608) throw new Error('文件超过签名验证的请求上限。');
  const bytes = file ? new Uint8Array(await file.arrayBuffer()) : new TextEncoder().encode(raw);
  let binary = '';
  for(let offset = 0; offset < bytes.length; offset += 8192){
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
  }
  return btoa(binary);
}

$('bundle-verify-form').onsubmit = async event => {
  event.preventDefault();
  const button = $('bundle-submit');
  const result = $('bundle-result');
  if(button.disabled) return;
  button.disabled = true;
  result.hidden = false;
  result.textContent = '正在验证签名…';
  try {
    const epoch = $('bundle-epoch').value;
    const body = {
      signature: JSON.parse($('bundle-signature').value),
      expected_task_id: $('bundle-task').value || undefined,
      expected_snapshot_id: $('bundle-snapshot').value || undefined,
      expected_epoch: epoch ? Number(epoch) : undefined
    };
    [body.manifest_bytes_b64, body.receipt_bytes_b64] = await Promise.all([
      signedInput('manifest', true), signedInput('signed-receipt', false)
    ]);
    const response = await api('/api/verify-bundle-hmac', {method:'POST', body:JSON.stringify(body)});
    result.textContent = response.verified ? '签名验证通过 · epoch ' + response.epoch
      : '签名验证失败 · ' + response.error;
  } catch(error){
    result.textContent = error instanceof SyntaxError ? '请输入有效的签名 JSON。' : error.message;
  } finally {
    button.disabled = false;
  }
};

$('operator-login').onsubmit = async event => {
  event.preventDefault();
  const field = $('operator-token');
  const error = $('operator-error');
  const button = event.currentTarget.querySelector('button');
  button.disabled = true;
  error.hidden = true;
  try {
    await api('/api/session', {method:'POST', headers:{'X-Workbench-Auth':field.value}});
    location.replace('/');
  } catch(err) {
    error.textContent = '无法登录，请核对工作台令牌和访问地址。';
    error.hidden = false;
    field.focus();
  } finally {
    field.value = '';
    button.disabled = false;
  }
};

async function init(){metrics(null);$('local-date').textContent=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'long',day:'numeric',weekday:'long'}).format(new Date())+' · 让每条记忆，都有来处。';try{const settings=await api('/api/settings');$('connection').textContent=settings.credential_ready?'Otari 凭据已配置':'待连接 Otari';$('connection').classList.toggle('ready',settings.credential_ready);$('setup-note').hidden=settings.credential_ready;$('setup-note').textContent='尚未配置 Otari 凭据，可先查看已保存的任务。配置后即可开始研究。';$('mcp').disabled=!settings.mcp_ready;$('mcp').parentElement.title=settings.mcp_ready?'使用配置的远程只读服务器':'先连接已发布的只读 MCP 服务器';$('credential-status').textContent=settings.credential_ready?'已配置':'待配置';$('credential-status').classList.toggle('ready',settings.credential_ready);const roles=Object.values(settings.models||{}).filter(v=>typeof v==='string'&&v.trim()&&!v.startsWith('SET_'));const distinct=new Set(roles).size;$('model-status').textContent=distinct>=2?`${distinct} 个调用目标已配置`:'待配置调用目标';$('model-status').classList.toggle('ready',distinct>=2);$('mcp-status').textContent=settings.mcp_ready?'已配置':'待连接';$('mcp-status').classList.toggle('ready',settings.mcp_ready);const list=$('settings-list');for(const [key,value] of Object.entries(settings.models||{})){list.append(node('dt',key),node('dd',value));}list.append(node('dt','允许的官方域名'),node('dd',settings.official_domains.join('、')||'尚未配置'));await Promise.all([loadPage(), loadGovernance()]);}catch(e){message(e.message);}}
if(csrfToken()){
  $('operator-panel').hidden = true;
  init();
} else {
  $('connection').textContent = '待登录';
  $('operator-token').focus();
}
