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
  add(headText, "p", "仅显示当前租户下本人的授权与审计。审核人可签发和撤销自己的授权，默认仅允许读取一次。");
  const headRight = add(head, "div", undefined, "domain-strip");
  const baselinePill = add(headRight, "span", "A2ABreak v2.0 (experimental)", "scope-tag");
  const refreshBtn = add(headRight, "button", "刷新授权与审计");
  refreshBtn.type = "button";

  panel.append(document.getElementById("orgScopeContext").content.cloneNode(true));
  const owner = panel.querySelector("#orgScopeOwner");
  const dbMode = panel.querySelector("#orgScopeDbMode");
  const dbPath = panel.querySelector("#orgScopeDbPath");
  const access = panel.querySelector("#orgScopeAccess");
  let canManage = false;
  let requireBinding = true;
  let revision = 0;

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
  issueBox.hidden = true;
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
  selMode.add(new Option("单次越界 (once)", "once"));
  selMode.add(new Option("持续越界 (multi)", "multi"));

  const lblDur = add(grid, "label", "有效期 (分钟，1–1440)");
  const inDur = add(lblDur, "input");
  inDur.name = "duration_minutes";
  inDur.type = "number";
  inDur.min = "1";
  inDur.max = "1440";
  inDur.value = "30";
  inDur.required = true;

  form.append(document.getElementById("orgScopeBindings").content.cloneNode(true));
  const inSess = form.elements.namedItem("session_id");
  const inBound = form.elements.namedItem("bound_scope");
  const bindingHint = form.querySelector("#orgScopeBindingHint");
  const clearBindingError = () => inSess.setCustomValidity("");
  inSess.oninput = inBound.oninput = clearBindingError;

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
  auditFilter.add(new Option("已签发 (grant_issued)", "grant_issued"));
  auditFilter.add(new Option("已撤销 (grant_revoked)", "grant_revoked"));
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
      add(card, "p", "ID " + g.grant_id + " ｜ 签发人 " + (g.issued_by || "—"), "scope-grant-meta");
      const bindings = [];
      if (g.session_id) bindings.push("会话 " + g.session_id);
      if (g.bound_scope) bindings.push("绑定作用域 " + g.bound_scope);
      add(card, "p", bindings.join(" ｜ ") || "未绑定会话或作用域", "scope-grant-meta");

      if (canManage && g.active) {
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
      row.insertCell().textContent = e.decision === "grant_issued" ? "签发"
        : e.decision === "grant_revoked" ? "撤销" : e.tool_name || "—";
      const target = row.insertCell();
      target.textContent = e.requested_scope || e.requested_identifier || e.resolved_target_scope || "—";
      if (e.bound_scope) add(target, "div", "绑定 " + e.bound_scope, "scope-grant-meta");
      if (e.session_id) add(target, "div", "会话 " + e.session_id, "scope-grant-meta");
      const decCell = row.insertCell();
      const isExhausted = e.decision === "denied" && e.reason === "grant_exhausted";
      const badgeText = isExhausted ? "grant_exhausted" : (e.decision || "未知");
      const badgeCls = e.decision === "allowed_via_grant" ? "scope-tag-allowed"
        : isExhausted ? "scope-tag-exhausted" : e.decision === "denied" ? "scope-tag-denied" : "";
      add(decCell, "span", badgeText, "scope-tag " + badgeCls);
      if (e.reason && !isExhausted) {
        add(decCell, "div", e.reason, "scope-grant-meta");
      }
      row.insertCell().textContent = e.grant_mode ? (e.grant_mode + (e.remaining_uses !== null && e.remaining_uses !== undefined ? " (剩 " + e.remaining_uses + ")" : "")) : "—";
    }
  }

  async function reload() {
    const request = ++revision;
    refreshBtn.disabled = true;
    const navCnt = document.getElementById("cntScopeGrants");
    try {
      const params = { active_only: activeOnlyChk.checked, limit: 100 };
      if (auditFilter.value) params.decision = auditFilter.value;
      const res = await act("scope_grants_list", params);
      if (!live() || request !== revision) return;
      canManage = res.can_manage === true;
      requireBinding = res.require_bound_context !== false;
      issueBox.hidden = !canManage;
      owner.textContent = res.tenant_id + " / " + res.principal_id;
      dbMode.textContent = res.scope_db_mode === "shared" ? "共享授权库" : "工作台授权库";
      dbPath.textContent = res.scope_db_path;
      access.textContent = !canManage ? "只读" : requireBinding ? "审核人" : "授权管理员";
      bindingHint.textContent = requireBinding
        ? "会话 ID 和绑定作用域至少填写一项。两项都填写时，读取请求须同时匹配。"
        : "管理员可留空两项。未绑定时，本人所有会话均可在有效期内使用此授权。";
      if (!requireBinding) clearBindingError();
      kActive.textContent = fmtCount(res.active_count);
      kOnce.textContent = fmtCount(res.once_count);
      kMulti.textContent = fmtCount(res.multi_count);
      kAllowed.textContent = fmtCount(res.allowed_count);
      kDenied.textContent = fmtCount(res.denied_count);
      if (res.a2abreak_baseline) baselinePill.textContent = "A2ABreak " + res.a2abreak_baseline;
      if (navCnt) navCnt.textContent = fmtCount(res.active_count);
      renderGrants(res.grants);
      renderAudit(res.audit);
    } catch (err) {
      if (live() && request === revision) {
        canManage = false;
        issueBox.hidden = true;
        access.textContent = "读取失败";
        owner.textContent = dbPath.textContent = "—";
        for (const counter of [kActive, kOnce, kMulti, kAllowed, kDenied, navCnt]) {
          if (counter) counter.textContent = "—";
        }
        auditContainer.replaceChildren();
        notice(err.message, true);
        grantsContainer.replaceChildren(newEl("p", "加载失败：" + err.message, "empty"));
      }
    } finally {
      if (live() && request === revision) refreshBtn.disabled = false;
    }
  }

  form.onsubmit = async event => {
    event.preventDefault();
    if (!canManage || submitBtn.disabled) return;
    if (requireBinding && !inSess.value.trim() && !inBound.value.trim()) {
      inSess.setCustomValidity("请填写会话 ID 或绑定作用域。");
      inSess.reportValidity();
      return;
    }
    submitBtn.disabled = true;
    const payload = {
      target_scope: inTarget.value.trim(),
      grant_mode: selMode.value,
      duration_minutes: Number(inDur.value),
      reason: inReason.value.trim()
    };
    if (inSess.value.trim()) payload.session_id = inSess.value.trim();
    if (inBound.value.trim()) payload.bound_scope = inBound.value.trim();
    try {
      const created = await act("scope_grant_issue", payload);
      if (!live()) return;
      inTarget.value = "";
      inReason.value = "";
      inSess.value = "";
      inBound.value = "";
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
