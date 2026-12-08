// Mounted by the authenticated workbench. Never interpolate project data into HTML.
window.mountOrgKnowledge = function mountOrgKnowledge(container, act) {
  if (!container || container.dataset.knowledgeMounted) return;
  container.dataset.knowledgeMounted = "1";
  function el(tag, value) { const x=document.createElement(tag); if(value!==undefined)x.textContent=value; return x; }
  const title=el("h2","案例、依据与规则判定"), help=el("p","先登记原文，再以原句和案例提交规则。规则发布及撤回沿用工作台的独立审核。");
  const scope=el("input");scope.value="ops";scope.setAttribute("aria-label","知识项目范围");
  const pick=el("select");pick.setAttribute("aria-label","知识操作");
  const fields=el("div"), send=el("button","执行"), summary=el("div"), panel=el("pre");send.type="button";summary.setAttribute("aria-live","polite");
  const line=(label, control)=>{const l=el("label",label+" ");l.appendChild(control);return l;};
  const raw=el("details");raw.append(el("summary","查看带原文与编号的完整记录"),panel);
  container.append(title,help,line("项目范围",scope),line("操作",pick),fields,send,summary,raw);
  const field=(key,label,example="",kind="text")=>({key,label,example,kind});
  const rule=field("rule","规则标识","R"),ver=field("version","规则版本","1","number"),
    base=field("base","当前基础版（初版填 0）","0","number"),source=field("source","原文标识","guide"),
    quote=field("quote","来自该原文的完整引句","Members may submit reports."),
    task=field("task","任务"),result=field("result","成果版本标识");
  const definitions={
    view:["查阅项目现有记录",[]],
    memory:["使用轨迹记忆与递归进化",[field("request","操作 JSON（record、compile、recall、read、cite、feedback、evolve、history）",'{"op":"recall","mode":"wikitrace","query":"发票审核"}',"area")]],
    trace_bind:["为草案依据关联 WikiTrace 运行记录",[rule,ver,field("evidence","草案中的依据 ID","e"),field("record","compilations.jsonl 中的一条编译记录","","area")]],
    maintenance:["查看规则原文、依赖与维护建议",[rule,ver,field("limit","可保留的依据条数","2","number"),field("holdout","可选：独立案例 JSON 数组，每项含 id、evidence","","area"),field("memevolve","可选：分析原文 source 和任务到依据的 mapping（JSON）","","area")]],
    sources:["登记不可改写的原文",[field("source_id","原文标识","guide"),field("fact_at","事实时间（带时区）","2026-01-01T10:00:00+08:00"),field("text","原文；可识别部分中英文限额、义务和逐行字段","采购报销上限为 500 元。\nMembers may submit reports.","area")]],
    propose:["提交有依据的规则",[rule,base,field("text","条款正文","Members may submit reports.","area"),source,quote,
      field("op","适用案例的操作","submit"),field("outside","范围外案例的操作","unrelated"),
      field("expect","适用案例应当如何处置","allow"),field("outcome","策略会如何处置","allow"),
      field("amends","可选：修订哪一份未发布提案"),field("reason","修订理由"),field("advanced","可选：完整案例、证据和政策对象（JSON，覆盖上面简单示例）","","area")]],
    object:["提交针对冻结版本的异议",[rule,ver,source,quote,field("note","异议理由","","area")]],
    decide:["审核人决定如何处理异议",[field("objection_id","异议编号","","number"),field("disposition","决定（incorporate 纳入修订 / dismiss 驳回）","incorporate"),field("reason","决定依据","","area")]],
    publish:["审核后发布冻结版本",[rule,ver,field("review_policy","追溯模式（historical 或 future_only）","historical")]],
    conflict:["人工核实来源冲突",[field("id","候选编号","","number"),field("disposition","处置（different_period / contradiction / not_conflict / insufficient）","different_period"),field("note","依据和结论","","area"),field("rule","可选：已生效的关联规则"),field("version","与规则同时填写的版本")]],
    policy_diff:["比较两版政策的案例判定",[rule,field("old","旧版","1","number"),field("new","新版","2","number"),field("cases","可选：独立留出案例 JSON 数组","","area")]],
    evaluate:["按当前版本判定并登记决定",[rule,ver,field("facts","业务属性 JSON（不填个人资料）",'{"operation":"submit"}',"area"),field("engine","判定器（builtin / opa，后者需主机已配置）","builtin")]],
    policy_export:["导出冻结策略的 OPA Rego、数据和入口",[rule,ver]],
    graphiti_bind:["将已核对的 Graphiti episode 绑定到项目原文",[source,field("episode","上游 episode 的 JSON（uuid、group_id、content、valid_at、created_at）","","area")]],
    graphiti_read:["读取现有 Graphiti 检索结果并核对引文",[field("response","上游 /search 的 JSON（含 facts 数组）","","area"),field("citations","每条边的原文引证 JSON 数组（edge、episode、quote）","","area")]],
    support:["登记成果的替代或联合依据",[task,result,base,field("groups","每行是一个替代方案，同行用 + 连接必要依据；? 表示需人审的推理","A@1 + B@1\nC@1?","area")]],
    support_status:["查看依据变动后还能否支持成果",[task,result]]
  };
  for(const [key,[name]] of Object.entries(definitions)){const o=el("option",name);o.value=key;pick.append(o);}
  const memoryOps = {
    recall:["检索 WikiTrace 洞见与相似任务",{query:"发票审核",mode:"wikitrace"}],
    record:["记录一次完整任务",{step:"step-0001",task:"发票审核",turns:[{role:"assistant",content:"核对发票抬头"}],outcome:"success",result:"抬头一致"}],
    compile:["从原始轨迹编译洞见",{step:"step-0001"}],
    read:["查阅原始轮次",{step:"step-0001",layer:"raw",start:1,end:1}],
    cite:["登记任务实际引用的记忆",{task:"报销复核",references:[{step:"step-0001",layer:"raw",turn:1}]}],
    bind:["把原始轮次关联到规则草案",{rule:"R",version:1,evidence:"e",step:"step-0001",turn:1}],
    feedback:["登记后续检索的有用来源",{event:"review-1",query:"报销",relevant:["step-0001"]}],
    evolve:["运行维护程序的多代进化",{generation:0,rounds:2,run:"maintenance-1"}],
    history:["查阅进化谱系与引用",{}],
    native_catalog:["查看作者的记忆系统及当前代",{}],
    native_write:["将新轨迹写入原生 provider",{}],
    native_read:["从原生 provider 提取记忆",{query:"发票审核",status:"begin"}],
    native_tool:["使用已检索的 API 记忆",{query:"发票审核",id:"已返回的记忆编号",arguments:{}}],
    native_evolve:["生成并使用下一代 Python provider",{generation:0,rounds:1,run:"native-1",candidates:3}],
    coevo_history:["用历史会话初始化记忆图",{steps:["step-0001"],fixed:false}],
    coevo_begin:["开始使用组织记忆的任务",{event:"task-1",query:"发票审核"}],
    coevo_finish:["按任务结果更新记忆图或路由",{event:"task-1",step:"step-0001",reward:1,success:true}],
    coevo_recall:["从组织记忆图检索",{query:"发票审核"}],
    coevo_advance:["切换路由与记忆阶段",{}],
    coevo_cancel:["取消未完成的任务",{event:"task-1"}]
  };
  let current={};
  function render(){fields.replaceChildren();current={};
    for(const d of definitions[pick.value][1]){const control=el(d.kind==="area"?"textarea":"input");if(d.kind==="number"){control.type="number";control.min="0";}control.value=d.example;if(d.kind==="area")control.rows=3;
      if(pick.value==="memory" && d.key==="request"){
        const operation=el("select");
        for(const [key,[name]] of Object.entries(memoryOps)){const option=el("option",name);option.value=key;operation.append(option);}
        const example=()=>{control.value=JSON.stringify({op:operation.value,...memoryOps[operation.value][1]},null,2);};
        operation.addEventListener("change",example);example();control.rows=8;fields.append(line("记忆操作",operation));
      }
      const wrap=el("p");wrap.append(line(d.label,control));fields.append(wrap);current[d.key]=[control,d.kind];}}
  pick.addEventListener("change",render);render();
  const labels={supported:"仍有有效依据",unsupported:"已失去登记的结构化依据",human_review:"需要人工解释"};
  function table(name,headers,rows){
    summary.append(el("h3",name));if(!rows.length){summary.append(el("p","暂无记录"));return;}
    const t=el("table"),h=el("tr");for(const header of headers)h.append(el("th",header));t.append(h);
    for(const row of rows){const tr=el("tr");for(const cell of row)tr.append(el("td",String(cell??"—")));t.append(tr);}summary.append(t);
  }
  function explain(v){
    summary.replaceChildren();if(!v||typeof v!=="object")return;
    if(v.winner){
      summary.append(el("p","当前第 "+v.generation+" 代，选中 "+v.winner));
      const rounds=v.generations || [v];
      table("进化谱系",["代数","父代","选中的后代"],rounds.map(g=>[g.generation,g.parent,g.winner]));
    }else if(v.insights && v.recommended){
      table("相似任务",["编号","任务","结果"],v.recommended.map(r=>[r.step,r.task,r.outcome]));
      table("可复用洞见",["原始任务","做法","适用条件"],v.insights.map(i=>[i.step,i.guideline,i.applicability]));
    }else if(v.entries && v.phase){
      table("本次取回的组织记忆",["原始任务","结果","经验"],v.entries.map(i=>[i.step,i.outcome,i.content]));
    }else if(v.strategies && v.dependents){
      const strategyNames={registration:"按登记顺序",case_coverage:"优先覆盖冻结案例",observed_failures:"优先复核历史错误"};
      summary.append(el("p","规则 "+v.rule+"@"+v.version+"。按本次案例覆盖数建议："+strategyNames[v.recommended]+"。"));
      table("规则依据",["依据","引文","原文","运行结果"],v.evidence.map(e=>[e.id,e.quote,e.original,e.trace?.outcome]));
      table("经验及适用条件",["运行","经验","适用条件","原始轨迹"],v.evidence.flatMap(e=>(e.trace?.insight_items||[]).map(i=>[e.trace.step_id,i.guideline,i.applicability,e.trace.raw_locator?e.trace.raw_locator.path+" · "+e.trace.raw_locator.line:"成员关联"])));
      if(v.analysis)table("维护依据",["分析来源","曾给出错误答案的任务"],[[v.analysis.source,v.analysis.failed_tasks.join("、")]]);
      table("成果复核",["任务","成果","状态","结论"],v.reviews.map(r=>[r.task,r.result,r.status,r.note]));
      table("依赖此版本的成果",["任务","成果","关系"],v.dependents.map(d=>[d.task,d.result,d.impact]));
      table("相同案例下的维护策略",["策略","纳入依据","覆盖案例","遗漏案例"],Object.entries(v.strategies).map(([name,s])=>[strategyNames[name],s.evidence.join("、"),s.covered.join("、"),s.missed.join("、")]));
    }else if(v.support_statuses){
      table("每份成果当前的依据",["任务 / 成果","判断","支持路径"],v.support_statuses.map(z=>[z.task+" / "+z.result,labels[z.state],z.any_of.map(g=>g.all_of.map(a=>a.rule+"@"+a.version+" ("+a.status+")").join(" 且 ")).join(" 或 ")]));
      table("冻结提案",["规则","版本","状态","证据 / 案例","发布人"],v.bundles.map(b=>[b.rule,b.version,b.status,b.evidence.length+" / "+b.cases.length,b.published_by]));
      table("来源冲突",["编号","字段","两份原文及事实时间","处置"],v.conflicts.map(c=>[c.id,c.topic,c.originals.map(o=>o.quote+" · "+o.fact_at).join(" / "),c.status]));
      table("异议与决定",["编号","冻结版本","异议","决定","决定者"],v.objections.map(o=>[o.id,o.rule+"@"+o.version,o.note,o.status,o.decider]));
    }else if(v.any_of)table("成果依据",["成果","判断","按组判断"],[[v.result,labels[v.state],v.any_of.map(g=>labels[g.state]).join(" / ")]]);
    else if(v.cases&&v.old&&v.new){table("版本判定差异",["案例","预期","旧版","新版"],v.cases.map(c=>[c.case,c.expected,c.before,c.after]));
      summary.append(el("p","新版误准 "+v.new.false_allow+"，误拒 "+v.new.false_deny+"，范围外误准 "+v.new.outside_as_allowed+"。"));}
    else summary.append(el("p","操作已记录。"+(v.outcome?" 判定 "+v.outcome+"，决定编号 "+v.decision_id:"")));
  }
  send.addEventListener("click",async()=>{send.disabled=true;
    try {const op=pick.value,s=scope.value.trim();let p={};
      for(const [k,[ctrl,kind]] of Object.entries(current)){const val=ctrl.value.trim();if(val==="")continue;p[k]=kind==="number"?Number(val):val;}
      if(["view","sources","propose","support","support_status","graphiti_bind","graphiti_read"].includes(op))p.scope=s;
      if(op==="memory")p={...JSON.parse(p.request),scope:s};
      if(op==="trace_bind")p.record=JSON.parse(p.record);
      if(op==="maintenance"){
        for(const key of ["holdout","memevolve"])if(p[key])p[key]=JSON.parse(p[key]);
      }
      if(op==="graphiti_bind")p.episode=JSON.parse(p.episode);
      if(op==="graphiti_read"){p.response=JSON.parse(p.response);p.citations=JSON.parse(p.citations);}
      if(op==="propose"){
        const x={...p};p={scope:s,rule:x.rule,base:x.base,text:x.text,source:x.source,
          evidence:[{id:"e",source:x.source,quote:x.quote,stance:"support"}],
          cases:[{id:"normal",category:"in_scope",facts:{operation:x.op},expect:x.expect,evidence:"e"},{id:"outside",category:"out_of_scope",facts:{operation:x.outside},expect:"out_of_scope",evidence:"e"}],
          policy:{clauses:[{when:{operation:x.op},outcome:x.outcome}],default:"out_of_scope"}};
        if(x.amends){p.amends=Number(x.amends);p.reason=x.reason;}
        if(x.advanced){const a=JSON.parse(x.advanced);for(const key of ["evidence","cases","policy"])if(a[key]!==undefined)p[key]=a[key];}
      }
      if(op==="policy_diff"&&p.cases)p.cases=JSON.parse(p.cases);
      if(op==="evaluate")p.facts=JSON.parse(p.facts);
      if(op==="conflict"&&p.version!==undefined)p.version=Number(p.version);
      if(op==="support")p.groups=p.groups.split(/\r?\n/).filter(Boolean).map(row=>row.split("+").map(item=>{const m=item.trim().match(/^(.+)@(\d+)(\?)?$/);if(!m)throw new Error("依据格式示例：R@2 或 R@2?");return {rule:m[1].trim(),version:Number(m[2]),kind:m[3]?"human":"structured"};}));
      const value=await act(op==="publish"?op:"knowledge_"+op,p);
      explain(value);panel.textContent=JSON.stringify(value,null,2);
    } catch(e){summary.replaceChildren(el("p","未完成："+(e.message||String(e))));panel.textContent="";} finally{send.disabled=false;}
  });
};
