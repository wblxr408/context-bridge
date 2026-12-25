"use strict";
/* Human-only cross-scope grant & append-only audit panel (Tab 08 · A2ABreak v2.0). */
window.mountOrgScopeGrants = function (root, act, v) {
  if (!v || v.role === "agent") return;

  const newEl = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  };
  const add = (parent, tag, text, cls) => {
    const node = newEl(tag, text, cls);
    parent.append(node);
    return node;
  };
  const fmtCount = val => (val === null || val === undefined ? "—" : String(val));
  const fmtTime = raw => {
    if (!raw) return "—";
    const d = new Date(raw);
    return Number.isNaN(d.getTime()) ? String(raw) : d.toLocaleString("zh-CN");
  };
  const live = () => root.isConnected && root.parentNode === document.getElementById("listing");

  const panel = add(root, "section", undefined, "studio-wrap scope-studio");
  panel.id = "panel-scope-grants";

  const head = add(panel, "div", undefined, "studio-head");
  const headText = add(head, "div");
  add(headText, "h2", "08 作用域授权 · 跨作用域读取控制");
  add(headText, "p", "仅限本机人类成员签发与撤销。默认单次越界 (once)，每次跨作用域调用均写入只追加审计日志。");
  const headRight = add(head, "div", undefined, "domain-strip");
  const baselinePill = add(headRight, "span", "A2ABreak v2.0 (experimental)", "scope-tag");
  const refreshBtn = add(headRight, "button", "刷新授权与审计");
  refreshBtn.type = "button";

  const kpis = add(panel, "div", undefined, "scope-kpis");
  function makeKpi(label, extraCls) {
    const box = add(kpis, "div", undefined, "scope-kpi" + (extraCls ? " " + extraCls : ""));
    add(box, "span", label, "scope-kpi-label");
    return add(box, "strong", "—");
  }
  const kActive = makeKpi("有效授权", "is-ok");
  const kOnce = makeKpi("单次 (once)");
  const kMulti = makeKpi("持续 (multi)");
  const kAllowed = makeKpi("审计放行", "is-ok");
  const kDenied = makeKpi("审计拒绝", "is-alert");

  const split = add(panel, "div", undefined, "wf-split");
  const leftCol = add(split, "div");
  const rightCol = add(split, "div");

  // Issue Grant Form
  const issueBox = add(leftCol, "section", undefined, "wf-box");
  add(issueBox, "h3", "签发跨作用域授权");
  const form = add(issueBox, "form");
  form.id = "orgScopeGrantForm";
  const grid = add(form, "div", undefined, "grid");

  const lblTarget = add(grid, "label", "目标作用域 (target_scope)");
  const inTarget = add(lblTarget, "input");
  inTarget.name = "target_scope";
  inTarget.required = true;
  inTarget.maxLength = 500;
  inTarget.placeholder = "例如：d:/other-repo";

  const lblMode = add(grid, "label", "授权模式 (grant_mode)");
  const selMode = add(lblMode, "select");
  selMode.name = "grant_mode";
  selMode.add(new Option("单次越界 (once · 推荐默认)", "once"));
  selMode.add(new Option("持续越界 (multi)", "multi"));

  const lblDur = add(grid, "label", "有效期 (分钟，1–1440)");
  const inDur = add(lblDur, "input");
  inDur.name = "duration_minutes";
  inDur.type = "number";
  inDur.min = "1";
  inDur.max = "1440";
  inDur.value = "30";
  inDur.required = true;

  const lblSess = add(grid, "label", "绑定会话 ID（可选）");
  const inSess = add(lblSess, "input");
  inSess.name = "session_id";
  inSess.maxLength = 240;
  inSess.placeholder = "留空则按作用域与时效匹配";

  const lblReason = add(form, "label", "授权原因（必填，写入只追加审计）");
  const inReason = add(lblReason, "textarea");
  inReason.name = "reason";
  inReason.rows = 2;
  inReason.required = true;
  inReason.maxLength = 500;
  inReason.placeholder = "说明本次跨作用域核对的明确目的";

  const formActs = add(form, "div", undefined, "actions");
  const submitBtn = add(formActs, "button", "签发跨作用域授权", "primary");
  submitBtn.type = "submit";

  // Active Grants List
  const grantsBox = add(leftCol, "section", undefined, "wf-box");
  const grantsBar = add(grantsBox, "div", undefined, "scope-filter-row");
  add(grantsBar, "h3", "跨作用域授权列表");
  const activeOnlyLbl = add(grantsBar, "label", undefined, "scope-inline-check");
  const activeOnlyChk = add(activeOnlyLbl, "input");
  activeOnlyChk.type = "checkbox";
  activeOnlyChk.checked = true;
  activeOnlyLbl.append("仅显示有效授权");
  const grantsContainer = add(grantsBox, "div");
  grantsContainer.id = "orgScopeGrantsList";

  // Append-Only Audit Log Panel
  const auditBox = add(rightCol, "section", undefined, "wf-box");
  const auditBar = add(auditBox, "div", undefined, "scope-filter-row");
  add(auditBar, "h3", "跨作用域审计日志 (scope_audit_log)");
  const auditFilter = add(auditBar, "select");
  auditFilter.setAttribute("aria-label", "按审计决策筛选");
  auditFilter.add(new Option("全部决策", ""));
  auditFilter.add(new Option("已放行 (allowed_via_grant)", "allowed_via_grant"));
  auditFilter.add(new Option("已拒绝 (denied)", "denied"));
  const auditContainer = add(auditBox, "div", undefined, "scope-table-wrap");
  auditContainer.id = "orgScopeAuditList";

  function grantStatusLabel(g) {
    if (g.revoked_at) return "已撤销";
    if (g.exhausted) return "已耗尽";
    if (g.active === false) return "已过期";
    return "有效";
  }

  function renderGrants(grants) {
    grantsContainer.replaceChildren();
    if (!grants || !grants.length) {
      add(grantsContainer, "p", activeOnlyChk.checked ? "当前没有有效跨作用域授权。" : "尚无跨作用域授权记录。", "empty");
      return;
    }
    for (const g of grants) {
      const cardCls = g.active ? "card st-active" : (g.revoked_at ? "card st-open" : "card st-proposed");
      const card = add(grantsContainer, "article", undefined, cardCls);
      const top = add(card, "div", undefined, "scope-grant-head");
      add(top, "strong", g.target_scope, "mono");
      const tags = add(top, "div", undefined, "domain-strip");
      add(tags, "span", g.grant_mode === "once" ? "单次 once" : "持续 multi", "scope-tag " + (g.grant_mode === "once" ? "scope-tag-once" : "scope-tag-multi"));
      add(tags, "span", grantStatusLabel(g), "scope-tag");

      const remTxt = g.grant_mode === "once"
        ? ("剩余 " + fmtCount(g.uses_remaining) + " 次 · 已用 " + fmtCount(g.used_count) + " 次")
        : ("已用 " + fmtCount(g.used_count) + " 次 · 时效内持续");
      add(card, "p", remTxt + " ｜ 到期 " + fmtTime(g.expires_at), "scope-grant-meta");
      add(card, "p", g.reason || "—", "pre");
      add(card, "p", "ID " + g.grant_id + " ｜ 签发人 " + (g.issued_by || "—") + (g.session_id ? " ｜ 会话 " + g.session_id : ""), "scope-grant-meta");

      if (g.active) {
        const acts = add(card, "div", undefined, "actions");
        const revBtn = add(acts, "button", "撤销授权");
        revBtn.type = "button";
        revBtn.onclick = async () => {
          revBtn.disabled = true;
          try {
            await act("scope_grant_revoke", { grant_id: g.grant_id });
            if (!live()) return;
            notice("已撤销授权：" + g.target_scope);
            await reload();
          } catch (err) {
            if (live()) notice(err.message, true);
            revBtn.disabled = false;
          }
        };
      }
    }
  }

  function renderAudit(entries) {
    auditContainer.replaceChildren();
    if (!entries || !entries.length) {
      add(auditContainer, "p", "暂无跨作用域审计记录。", "empty");
      return;
    }
    const tbl = add(auditContainer, "table", undefined, "scope-table");
    const thead = tbl.createTHead().insertRow();
    for (const h of ["时间", "工具", "目标 / 请求", "决策与原因", "模式"]) {
      thead.append(newEl("th", h));
    }
    const tbody = tbl.createTBody();
    for (const e of entries) {
      const row = tbody.insertRow();
      row.insertCell().textContent = fmtTime(e.timestamp);
      row.insertCell().textContent = e.tool_name || "—";
      row.insertCell().textContent = (e.requested_scope || e.requested_identifier || "—") + (e.bound_scope ? " (bound: " + e.bound_scope + ")" : "");
      const decCell = row.insertCell();
      const isExhausted = e.decision === "denied" && e.reason === "grant_exhausted";
      const badgeText = isExhausted ? "grant_exhausted" : (e.decision || "未知");
      const badgeCls = e.decision === "allowed_via_grant" ? "scope-tag-allowed" : (isExhausted ? "scope-tag-exhausted" : "scope-tag-denied");
      add(decCell, "span", badgeText, "scope-tag " + badgeCls);
      if (e.reason && !isExhausted) {
        add(decCell, "div", e.reason, "scope-grant-meta");
      }
      row.insertCell().textContent = e.grant_mode ? (e.grant_mode + (e.remaining_uses !== null && e.remaining_uses !== undefined ? " (剩 " + e.remaining_uses + ")" : "")) : "—";
    }
  }

  async function reload() {
    refreshBtn.disabled = true;
    try {
      const params = { active_only: activeOnlyChk.checked, limit: 100 };
      if (auditFilter.value) params.decision = auditFilter.value;
      const res = await act("scope_grants_list", params);
      if (!live()) return;
      kActive.textContent = fmtCount(res.active_count);
      kOnce.textContent = fmtCount(res.once_count);
      kMulti.textContent = fmtCount(res.multi_count);
      kAllowed.textContent = fmtCount(res.allowed_count);
      kDenied.textContent = fmtCount(res.denied_count);
      if (res.a2abreak_baseline) baselinePill.textContent = "A2ABreak " + res.a2abreak_baseline;
      const navCnt = document.getElementById("cntScopeGrants");
      if (navCnt) navCnt.textContent = fmtCount(res.active_count);
      renderGrants(res.grants);
      renderAudit(res.audit);
    } catch (err) {
      if (live()) {
        notice(err.message, true);
        grantsContainer.replaceChildren(newEl("p", "加载失败：" + err.message, "empty"));
      }
    } finally {
      if (live()) refreshBtn.disabled = false;
    }
  }

  form.onsubmit = async event => {
    event.preventDefault();
    submitBtn.disabled = true;
    const payload = {
      target_scope: inTarget.value.trim(),
      grant_mode: selMode.value,
      duration_minutes: Number(inDur.value),
      reason: inReason.value.trim()
    };
    if (inSess.value.trim()) payload.session_id = inSess.value.trim();
    try {
      const created = await act("scope_grant_issue", payload);
      if (!live()) return;
      inTarget.value = "";
      inReason.value = "";
      inSess.value = "";
      selMode.value = "once";
      notice("已签发 " + (created.grant_mode === "once" ? "单次 once" : "持续 multi") + " 授权：" + created.target_scope);
      await reload();
    } catch (err) {
      if (live()) notice(err.message, true);
    } finally {
      if (live()) submitBtn.disabled = false;
    }
  };

  refreshBtn.onclick = reload;
  activeOnlyChk.onchange = reload;
  auditFilter.onchange = reload;
  reload();
};
