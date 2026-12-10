window.mountVaultCatalog = function mountVaultCatalog(root, act, initialProject, canSync) {
  const node = (tag, value) => {
    const e = document.createElement(tag);
    if (value !== undefined) e.textContent = value;
    return e;
  };
  const labels = {frequent:"项目常用",rules:"规则与偏好",project:"项目知识",methods:"跨项目方法",evidence:"案例与证据",comparisons:"跨笔记口径",history:"历史版本",review:"到期与待核对"};
  const statuses = {historical:"历史",current:"当前",candidate:"候选",needs_review:"待核对",superseded_claim:"复核后停用"};
  const toolbar = node("form");
  toolbar.className = "vault-controls";
  const select = (name) => {const s=node("select"); s.setAttribute("aria-label",name); return s;};
  const layers = select("知识层");
  Object.entries(labels).forEach(([k,v])=>layers.add(new Option(v,k)));
  const project = select("项目");
  project.add(new Option("全部项目",""));
  const search = node("input");
  search.type="search"; search.placeholder="查结论、场景或问题"; search.setAttribute("aria-label","查结论、场景或问题");
  const submit=node("button","检索");
  toolbar.append(layers,project,search,submit);
  const summary=node("p"), list=node("div"), pager=node("div"), detail=node("section");
  root.append(toolbar,summary,list,pager,detail);
  let offset=0, sequence=0, selected=0, first=true;
  const button=(label,run)=>{
    const b=node("button",label);b.type="button";
    b.onclick=async()=>{try{await run();}catch(e){summary.textContent=e.message;}};
    return b;
  };
  if(canSync){
    const sync=button("同步原库",async()=>{
      sync.disabled=true;
      try{
        const result=await act("catalog-sync",{});
        await load();
        summary.textContent+=" · 已同步 "+result.documents+" 份来源，新增 "+result.new_revisions+" 个版本";
      }finally{sync.disabled=false;}
    });
    toolbar.append(sync);
  }
  async function open(item, revision=item.revision){
    const marker=++selected;
    const d=await act("catalog-detail",{key:item.key,revision});
    if(marker!==selected||!root.isConnected)return;
    detail.replaceChildren(node("h3",d.title),node("p",d.text));
    detail.append(node("p",statuses[d.state]+" · v"+revision+" · 收录 "+d.valid_at.slice(0,10)));
    if(d.evidence.length)detail.append(node("h4","原文依据"));
    d.evidence.forEach(s=>{
      const block=node("blockquote",s.quote);
      const loc=node("div",s.project+" · "+s.title+" · "+(s.line?"行 "+s.line:s.anchor)+(s.source_state?" · "+statuses[s.source_state]+"来源":""));
      const uri=node("code",s.source);detail.append(block,loc,uri);
    });
    if(d.relations.length)detail.append(node("h4","来源笔记的关系"));
    d.relations.forEach(r=>detail.append(button((r.direction==="in"?"← ":"→ ")+r.kind+" · "+r.title,async()=>{
      const page=await act("catalog-browse",{layer:"source",source:r.peer});
      if(marker!==selected||!root.isConnected)return;
      const panel=node("section");
      page.items.forEach(hit=>panel.append(button(hit.text,()=>open(hit))));
      detail.append(panel);
    })));
    const exportBox=node("details");
    exportBox.append(node("summary","导出给 Backstage 或 Logseq"),
      node("p","Backstage 资源的 owner 使用当前导出成员。"),node("pre",JSON.stringify(d.exports.backstage,null,2)),node("pre",d.exports.logseq));
    detail.append(exportBox);
    if(d.revisions.length>1){
      detail.append(node("h4","版本"));
      d.revisions.forEach(v=>detail.append(button("v"+v,()=>open(item,v))));
    }
    const args={key:item.key,revision};
    if(d.storage.body_revisions>1)detail.append(node("p","有 "+d.storage.body_revisions+" 个可读修订共用这份正文。"));
    if(d.change){
      const names={metadata_revision:"正文相同，证据或元数据变更",factual_revision:"事实内容变更",wording_to_review:"文字变更，含义需核对"};
      const box=node("details");box.append(node("summary","与 v"+d.change.previous+" 对比 · "+names[d.change.kind]));
      if(d.change.before.length)box.append(node("p","旧版改动片段："+d.change.before.join(" … ")));
      if(d.change.after.length)box.append(node("p","本版改动片段："+d.change.after.join(" … ")));
      detail.append(box);
    }
    const evidencePanel=node("section");
    const assessment={agreement:"口径一致",possible_change:"原文改动可能影响事实",compatible_precision:"数值在舍入精度内相容",contradiction:"相同条件的记录互斥",different_context:"适用条件不同",unconfirmed_entity:"对象名称待对齐",insufficient:"条件或证据不足",unrelated:"无关",preferred:"已选择采用依据",SUPPORTS:"支持",REFUTES:"反驳",NOT_ENOUGH_INFO:"证据不足"};
    const showSource=(panel,s)=>{
      panel.append(node("blockquote",s.quote),node("p",s.title+" · "+s.source+" · "+(s.line?"行 "+s.line:s.anchor)));
      if(s.qualifiers&&Object.keys(s.qualifiers).length)panel.append(node("small",Object.entries(s.qualifiers).map(([k,v])=>k+" "+v).join(" · ")));
    };
    const reviewOptions={same_subject:"确认是同一对象",different_context:"两个适用条件不同",prefer_left:"采纳本条陈述",prefer_right:"采纳对方陈述",insufficient:"证据不足",unrelated:"两条无关",reopen:"重新按原句核对"};
    async function compare(offset=0,history=false){
      const res=await act(history?"catalog-review-history":"catalog-compare",{...args,offset});
      if(marker!==selected)return;
      evidencePanel.replaceChildren(node("h4","跨笔记口径 · "+res.total+" 组"));
      if(!res.total)evidencePanel.append(node("p","当前没有同一属性的其他可读来源。"));
      for(const pair of res.matches){
        const group=node("details");
        group.append(node("summary",assessment[pair.assessment]+" · "+pair.right.title));
        showSource(group,pair.left);showSource(group,pair.right);
        if(pair.decision){
          const resolution=pair.decision.preferred?(pair.decision.preferred===pair.left.id?"采纳本条陈述":"采纳对方陈述"):reviewOptions[pair.decision.disposition];
          group.append(node("p",resolution+" · "+pair.decision.member+" · "+pair.decision.reason+" · "+pair.decision.at));
        }
        if(d.can_review_comparisons&&!res.historical){
          const choice=select("口径复核结论");
          for(const [k,v] of Object.entries(reviewOptions))choice.add(new Option(v,k));
          const why=node("input");why.placeholder="复核依据";why.setAttribute("aria-label","复核依据");
          group.append(choice,why,button("保存复核",async()=>{
            if(!why.value.trim()){why.focus();return;}
            await act("catalog-resolve",{left:pair.left.id,right:pair.right.id,disposition:choice.value,reason:why.value.trim()});
            await load();await open(item,revision);
          }));
        }
        evidencePanel.append(group);
      }
      if(offset)evidencePanel.append(button("上一组对照",()=>compare(Math.max(0,offset-30),history)));
      if(offset+30<res.total)evidencePanel.append(button("下一组对照",()=>compare(offset+30,history)));
    }
    const claim=node("textarea");
    claim.placeholder="输入要核验的陈述";
    claim.setAttribute("aria-label","输入要核验的陈述");
    detail.append(node("h4","核对口径与原文"),button("对照其他笔记",()=>compare()),button("查看复核记录",()=>compare(0,true)),claim,
      button("用本条原文核验",async()=>{
        if(!claim.value.trim()){claim.focus();return;}
        const result=await act("catalog-verify",{...args,claim:claim.value.trim()});
        if(marker!==selected)return;
        evidencePanel.replaceChildren(node("h4",assessment[result.label]));
        for(const s of result.evidence){evidencePanel.append(node("small",assessment[s.label]+(s.basis==="local_nli"?" · 本地模型建议":"")));showSource(evidencePanel,s);}
      }),button("查找相关来源",async()=>{
        const res=await act("catalog-related",{...args,query:claim.value.trim()});
        if(marker!==selected)return;
        evidencePanel.replaceChildren(node("h4","相关来源 · "+res.result.length+" 条"));
        for(const r of res.result){
          evidencePanel.append(node("small",assessment[r.inference.label]+" · 语义候选"),button(r.name,()=>open(r.statement)));
          showSource(evidencePanel,r.statement);
          if(d.can_review_comparisons&&res.left&&(res.left.predicate===r.statement.predicate||
              [res.left.predicate,r.statement.predicate].includes("原文陈述"))){
            const form=node("details");form.append(node("summary","复核这两条原文"));
            showSource(form,res.left);
            const choice=select("相关来源复核结论");
            for(const [k,v] of Object.entries(reviewOptions))choice.add(new Option(v,k));
            const reason=node("input");reason.placeholder="复核依据";reason.setAttribute("aria-label","相关来源复核依据");
            form.append(choice,reason,button("登记复核",async()=>{
              if(!reason.value.trim()){reason.focus();return;}
              await act("catalog-resolve",{left:res.left.id,right:r.statement.id,disposition:choice.value,reason:reason.value.trim()});
              await open(item,revision);
            })); evidencePanel.append(form);
          }
        }
      }),evidencePanel);
    if(layers.value==="comparisons")await compare();
    if(marker!==selected||!root.isConnected)return;
    const wiki=node("details");wiki.append(node("summary","Wikibase 陈述 JSON"),node("pre",JSON.stringify(d.statement_export,null,2)));
    if(d.statement_export.length)detail.append(wiki);
    if(item.project) {
      const external=node("details");external.append(node("summary","OpenRefine 对齐服务"),
        node("code",location.origin+"/reconcile/"+encodeURIComponent(item.project)));detail.append(external);
    }
    const files=node("details");files.append(node("summary","附件与版本 · "+d.attachments.length));
    for(const a of d.attachments)files.append(button(a.name+" · v"+a.version+" · "+a.size+" B",async()=>{
      const f=await act("catalog-download",{...args,name:a.name,version:a.version});
      const bytes=Uint8Array.from(atob(f.content),c=>c.charCodeAt(0));
      const url=URL.createObjectURL(new Blob([bytes]));const link=node("a");
      link.href=url;link.download=f.name;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }));
    if(d.can_attach){
      const input=node("input");input.type="file";input.setAttribute("aria-label","附件");
      files.append(input,button("保存附件版本",async()=>{
        const file=input.files[0];if(!file){input.focus();return;}
        if(file.size>32*1024*1024)throw Error("单个附件上限为 32 MiB");
        const encoded=await new Promise((resolve,reject)=>{const rd=new FileReader();rd.onload=()=>resolve(rd.result.split(",")[1]);rd.onerror=()=>reject(Error("附件读取失败"));rd.readAsDataURL(file);});
        const current=d.attachments.find(a=>a.name===file.name);
        await act("catalog-attach",{...args,name:file.name,base:current?current.version:0,content:encoded});
        await open(item,revision);
      }));
    }
    detail.append(files);
    if(d.historical||d.state==="needs_review"||d.state==="superseded_claim")return;
    if(item.layer!=="evidence")detail.append(button(d.pinned?"取消置顶":"置顶到我的常用",async()=>{
      await act("catalog-pin",{key:item.key,revision,enabled:!d.pinned});
      await load();
    }));
    const task=node("input"); task.placeholder="实际采用的任务或成果编号";task.setAttribute("aria-label",task.placeholder);
    detail.append(node("h4","登记采用"),task,button("记录本次使用",async()=>{
      if(!task.value.trim()){task.focus();return;}
      await act("catalog-adopt",{key:item.key,revision,task:task.value.trim()});
      await load();summary.textContent+=" · 已记录本次采用";
    }));
    if(item.layer==="methods"){
      detail.append(node("h4","安排下次复看"));
      for (const [rating,label] of [["again","需再看"],["good","已掌握"]]){
        detail.append(button(label,async()=>{
          const res=await act("catalog-review",{key:item.key,revision,rating});
          summary.textContent="下次复看 "+res.due.slice(0,10);
        }));
      }
    }
    detail.scrollIntoView({block:"nearest"});
  }
  async function load(){
    const id=++sequence; ++selected;
    const requested=first?(initialProject||""):project.value;
    const data=await act("catalog-browse",{layer:layers.value,project:requested,query:search.value.trim(),offset});
    if(id!==sequence||!root.isConnected)return;
    first=false;
    project.replaceChildren(new Option("全部项目",""),...data.projects.map(p=>new Option(p,p)));
    if(data.projects.includes(requested))project.value=requested;
    list.replaceChildren();pager.replaceChildren();detail.replaceChildren();
    summary.textContent=data.total+" 条"+(data.total?" · 当前显示 "+(offset+1)+"–"+Math.min(offset+25,data.total):"");
    if(!data.total && layers.value==="frequent"){
      summary.textContent="可从项目知识中置顶结论。近 90 天在至少两个不同任务里明确采用的结论也会出现在这里。";
      list.append(button("查看跨项目方法",()=>{layers.value="methods";offset=0;return load();}),
                  button("查看项目知识",()=>{layers.value="project";offset=0;return load();}));
    }
    data.items.forEach(item=>{
      const card=node("article");card.className="vault-entry";
      card.append(node("small",item.project+" · "+statuses[item.state]+" · "+item.category),
                  node("p",item.text),button(item.title,()=>open(item)));
      if(item.pinned)card.append(node("span"," · 已置顶"));
      if(item.uses)card.append(node("span"," · "+item.uses+" 个任务采用"));
      list.append(card);
    });
    if(offset) pager.append(button("上一页",()=>{offset=Math.max(0,offset-25);return load();}));
    if(offset+25<data.total)pager.append(button("下一页",()=>{offset+=25;return load();}));
  }
  function start(){offset=0;load().catch(e=>{if(root.isConnected)summary.textContent=e.message;});}
  toolbar.onsubmit=e=>{e.preventDefault();start();};layers.onchange=start;project.onchange=start;
  start();
};
