/* Human workbench. Never persist bearer credentials, form contents or responses in browser storage. */
window.mountOrgWorkflow = function (root, act, v) {
  const newEl = (t, s, c) => {
    const e = document.createElement(t);
    if (s !== undefined) e.textContent = s;
    if (c) e.className = c;
    return e;
  };
  function add(parent, tag, msg, cls) { const e = newEl(tag, msg, cls); parent.append(e); return e; }
  const line = (parent, msg, cls) => add(parent, "p", msg, cls);
  function button(p, name, fn, cls) {
    const b = add(p, "button", name, cls);
    b.type = "button";
    b.onclick = async () => {
      b.disabled = true;
      try { await fn(); } catch (e) { notice(e.message, true); } finally { b.disabled = false; }
    };
    return b;
  }
  function input(p, label, value = "", type = "text") {
    const l = add(p, "label", label), e = newEl(type === "long" ? "textarea" : "input");
    if (type === "number") e.type = "number";
    e.value = value;
    e.setAttribute("aria-label", label);
    if (type === "long") e.rows = 3;
    l.append(e);
    return e;
  }
  function choose(p, label, options) {
    const l = add(p, "label", label), s = add(l, "select");
    for (const val of options) s.add(new Option(val, val));
    return s;
  }
  const pretty = x => JSON.stringify(x, null, 2);

  const split = add(root, "div", undefined, "wf-split");
  const leftCol = add(split, "div");
  const rightCol = add(split, "div");
  const editor = add(leftCol, "section", undefined, "wf-box");
  const drafts = add(leftCol, "section", undefined, "wf-box");
  const exchange = add(rightCol, "details", undefined, "wf-box");
  const links = add(rightCol, "details", undefined, "wf-box");
  exchange.open = true;

  const live = () => root.isConnected && root.parentNode === document.getElementById("listing");
  let data = v;
  async function reload() {
    const fresh = await act("view", {});
    if (!live()) return false;
    data = fresh;
    showDrafts();
    return true;
  }

  function form(old) {
    editor.replaceChildren();
    add(editor, "h3", old ? "编辑 " + old.draft + " · r" + old.revision : "共同起草规则");
    const box = add(editor, "div", undefined, "grid");
    const draft = input(box, "草稿标识", old?.draft),
      rule = input(box, "规则标识", old?.rule),
      scope = input(box, "业务范围", old?.scope);
    draft.readOnly = rule.readOnly = scope.readOnly = !!old;
    const base = input(box, "已发布的基础版本", old?.base || 0, "number");
    base.min = 0;
    const body = input(box, "草稿正文", old?.text, "long"),
      source = input(box, "来源定位", old?.source);
    const g = add(editor, "details");
    add(g, "summary", "附案例、证据和判定条件");
    const gov = input(g, "治理材料 JSON", old?.gov ? pretty(old.gov) : "{}", "long");
    const actions = add(editor, "div", undefined, "actions");
    button(actions, old ? "保存改动" : "创建草稿", async () => {
      const values = { text: body.value, source: source.value, base: Number(base.value), gov: JSON.parse(gov.value || "{}") };
      const changes = Object.fromEntries(Object.entries(values).filter(([k, val]) => old && JSON.stringify(old[k]) !== JSON.stringify(val)));
      if (old && !Object.keys(changes).length) { notice("没有改动。"); return; }
      const res = old
        ? await act("draft-edit", { draft: old.draft, revision: old.revision, changes })
        : await act("draft-create", { draft: draft.value, rule: rule.value, scope: scope.value, ...values });
      if (!live()) return;
      if (res.conflict) {
        const c = add(editor, "article", undefined, "card st-open");
        add(c, "h4", "存在并发修改，请选择要保留的内容。");
        for (const k of res.fields) {
          add(c, "strong", k, "mono");
          const mc = add(c, "div", undefined, "merge-cols");
          const b0 = add(mc, "div", undefined, "merge-cell"); add(b0, "b", "原稿"); line(b0, pretty(res.base[k]), "pre");
          const b1 = add(mc, "div", undefined, "merge-cell"); add(b1, "b", "他人已保存"); line(b1, pretty(res.current[k]), "pre");
          const b2 = add(mc, "div", undefined, "merge-cell"); add(b2, "b", "你的修改"); line(b2, pretty(res.attempted[k]), "pre");
        }
        button(c, "以当前版继续编辑", async () => { if (await reload()) form(data.drafts.find(x => x.draft === old.draft)); }, "primary");
        return;
      }
      if (await reload()) { form(null); notice("草稿已保存。"); }
    }, "primary");
    if (old) button(actions, "取消编辑", () => form(null));
  }

  function showDrafts() {
    drafts.replaceChildren();
    add(drafts, "h3", "当前草稿");
    if (!data.drafts.length) line(drafts, "暂无草稿。", "empty");
    for (const d of data.drafts) {
      const c = add(drafts, "article", undefined, "card" + (d.proposal ? " st-active" : " st-proposed"));
      add(c, "h4", d.draft + " · r" + d.revision);
      line(c, d.text);
      add(c, "small", d.scope + " ｜ " + d.rule + " ｜ 编辑人 " + d.editor);
      if (d.proposal) add(c, "small", "送审版本 v" + d.proposal);
      const a = add(c, "div", undefined, "actions");
      button(a, "打开编辑", () => form(d));
      if (!d.proposal) {
        const reason = input(c, "修订理由（已有待审治理版本时必填）");
        button(a, "冻结送审", async () => {
          await act("draft-submit", { draft: d.draft, revision: d.revision, ...(reason.value.trim() ? { reason: reason.value.trim() } : {}) });
          if (await reload()) notice("已送审，可到规则版本页独立审核。");
        }, "primary");
      }
    }
  }

  add(exchange, "summary", "外部工单与同步作业");
  line(exchange, "只有管理员已绑定的端点可用于交换。每个作业须指向实际采用指定规则的成果。", "desc");
  const eb = add(exchange, "div", undefined, "grid");
  const adapter = choose(eb, "系统", ["paperclip", "openlineage"]),
    sc = input(eb, "同步范围"),
    key = input(eb, "作业标识"),
    external = input(eb, "外部工单或作业名"),
    rr = input(eb, "实际采用的规则"),
    rv = input(eb, "采用的版本", "1", "number"),
    tt = input(eb, "交付任务"),
    rt = input(eb, "交付成果");
  const jobs = add(exchange, "div");
  function showJobs() {
    jobs.replaceChildren();
    for (const j of data.jobs) {
      const row = add(jobs, "div", undefined, "job-line");
      add(row, "span", "#" + j.id + " " + j.key + " ｜ " + (j.reason || j.receipt || j.external_id));
      add(row, "span", j.status, "tag" + (j.status === "uncertain" || j.status === "blocked" ? " soft" : ""));
    }
    for (const r of data.external_records) {
      const row = add(jobs, "div", undefined, "job-line");
      add(row, "span", r.adapter + " ｜ " + r.external_id + " ｜ " + r.edition);
      add(row, "span", r.state, "tag muted");
      button(row, "查看原始记录", async () => {
        const detail = await act("workflow-detail", {id:r.id});
        if (live()) add(row, "pre", pretty(detail.record));
      });
    }
    if (data.next_external) button(jobs, "加载更早的记录", async () => {
      const next = await act("workflow-page",{external_limit:30,external_before:data.next_external});
      if (!live()) return;
      data = {...data, next_external:next.next_external, external_records:[...data.external_records,...next.external_records]};
      showJobs();
    });
  }
  button(exchange, "登记待同步作业", async () => {
    await act("workflow-enqueue", { scope: sc.value, key: key.value, adapter: adapter.value, external_id: external.value, rule: rr.value, version: Number(rv.value), task: tt.value, result: rt.value });
    if (await reload()) showJobs();
  }, "primary");
  const raw = input(exchange, "外部原始事件 JSON", "", "long");
  button(exchange, "归档外部记录", async () => {
    await act("workflow-import", { adapter: adapter.value, scope: sc.value, record: JSON.parse(raw.value) });
    if (await reload()) showJobs();
  });

  add(links, "summary", "导出来源关系");
  const ls = input(links, "导出业务范围"), fmt = choose(links, "交换格式", ["prov-json", "openlineage"]);
  button(links, "下载来源记录", async () => {
    const obj = await act("lineage-export", { scope: ls.value, format: fmt.value });
    if (!live()) return;
    const file = new Blob([pretty(obj.document || obj)], { type: "application/json" }), url = URL.createObjectURL(file);
    const a = newEl("a");
    a.href = url;
    a.download = fmt.value + ".json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }, "primary");

  form(null);
  showDrafts();
  showJobs();
};
