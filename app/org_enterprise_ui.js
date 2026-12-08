"use strict";

window.mountEnterprise = function (root, act, profile) {
  if (!profile.roster) return;
  const isManager = profile.position === "general_manager";
  const positions = {
    chair: ["board_director", "general_manager"],
    general_manager: ["team_lead", "team_member"],
    team_lead: ["team_member"]
  }[profile.position];

  function section(title) {
    const panel = el("section", undefined, "card");
    panel.append(el("h3", title));
    root.append(panel);
    return panel;
  }

  function input(form, name, label, options) {
    const wrapper = el("label", label);
    const control = el(options ? "select" : "input");
    control.name = name;
    control.required = true;
    if (options) {
      for (const [value, title] of options) control.add(new Option(title, value));
    } else {
      control.maxLength = 240;
    }
    wrapper.append(control);
    form.append(wrapper);
  }

  function form(title, submit, action, build, payload = values => values) {
    const panel = section(title);
    const node = el("form", undefined, "grid");
    build(node);
    const button = el("button", submit);
    button.type = "submit";
    node.append(button);
    panel.append(node);
    node.onsubmit = async event => {
      event.preventDefault();
      button.disabled = true;
      try {
        await act(action, payload(Object.fromEntries(new FormData(node))));
        await refresh();
      } catch (error) {
        if (root.isConnected) notice(error.message, true);
      } finally {
        button.disabled = false;
      }
    };
  }

  const unitOptions = profile.units.map(unit => [unit, unit]);
  if (isManager) {
    form("创建平级团队", "创建团队", "enterprise-team", node => {
      input(node, "unit", "新团队名称");
    });
    if (unitOptions.length) {
      form("分配业务范围", "分配范围", "enterprise-scope", node => {
        input(node, "scope", "业务范围名称");
        input(node, "unit", "负责团队", unitOptions);
      });
    }
  }
  if (profile.position === "chair" || unitOptions.length) {
    form("任命成员", "保存任命", "enterprise-assign", node => {
      input(node, "account", "任命账号");
      input(node, "position", "任命身份", positions.map(p => [p, positionNames[p]]));
      if (profile.position !== "chair") input(node, "unit", "所属团队", unitOptions);
    }, values => ({unit: "", ...values}));
  }
  const roster = section("当前任命");
  if (!profile.roster.length) {
    roster.append(el("p", "暂无任命记录。"));
    return;
  }
  const table = el("table");
  const head = table.createTHead().insertRow();
  for (const title of ["账号", "身份", "所属团队", "操作"]) head.append(el("th", title));
  const body = table.createTBody();
  for (const entry of profile.roster) {
    const row = body.insertRow();
    for (const value of [entry.member, positionNames[entry.position], entry.unit || "企业"]) {
      row.insertCell().textContent = value;
    }
    const cell = row.insertCell();
    addButton(cell, "解除任命", async () => {
      if (!window.confirm("解除 " + entry.member + " 的当前任命？")) return;
      try {
        await act("enterprise-unassign", {account: entry.member});
        await refresh();
      } catch (error) {
        if (root.isConnected) notice(error.message, true);
      }
    });
  }
  roster.append(table);
};
