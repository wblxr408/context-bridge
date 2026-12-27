## Decide whether to save

For proactive writes, default to skipping. Ask what concrete decision or action would change if this information were forgotten six months from now. Use that horizon to judge lasting value, without imposing an expiry date. If the answer is unclear or limited to finishing this task, leave it in task history. Apply the same test before appending to an existing note.

Only retain new or changed knowledge in these categories:

- A lasting preference the user explicitly stated, within the scope they specified. A correction to a single deliverable does not establish a standing preference.
- A reusable engineering lesson supported by actual verification. Capture the conditions, cause, action and observed result. A rare, costly failure can qualify on one verified occurrence.
- A decision or constraint that remains in force and whose loss could cause material rework, data loss or an incorrect operation. Record what future work must respect and why.

Skip one-off requirements, temporary choices, routine acceptance results, progress, operation logs, guesses and generic advice even when a task succeeds. A greeting site's cover and music checks stay with that task. If retiring a site reveals that its host is shared and specific data must be preserved, retain only that continuing constraint. Omit the cleanup sequence and completed checks.

Honor explicit requests to save particular material within the authorized scope. Preserve the requested purpose and time limits. An explicit archive request does not establish a standing rule. Use task or checkpoint state for unfinished work and handoffs. Never store credentials or secrets.

At completion consider only new, unrecorded conclusions. Update the existing fact in place. State the final value once, with the conditions, exclusions and uncertainty that affect a future action. Keep provenance and the reason for correction in review evidence or history. Omit mistaken names, who clarified what, chat timestamps, duplicate observation bullets and incidental tasks from the current text. Preserve dates when the date itself determines validity. Never remove a real exception because it has a correction label. For automatic capture, skip an ambiguous mixed paragraph if no independent, directly supported final statement remains. Use the existing listener and incremental reconciliation. Do not re-evaluate unchanged conversations on a timer or trigger a model call merely because a session started or a periodic check ran.

## Scope and evidence

Keep project decisions, local paths and environment-specific evidence in their own project. A cross-project lesson needs independent supporting contexts or an explicit user statement of broader applicability. Separate any transferable principle from project details. State both the applicable conditions and exclusions. Follow the service's scope and access controls. A title, folder or self-declared `scope` cannot grant access or promote a note. Keep uncertain scope unassigned until resolved.

Update a matching note when possible. Keep one cause, remedy and verification together. Separate independently maintained conclusions and link related notes instead of duplicating them. Include dates or versions when they affect applicability and explain when to reconsider the conclusion.

Limit verification claims to the tested behavior. An accepted decision or preference establishes the user's choice. It gives no evidence of technical effectiveness. Keep unverified hypotheses in task state.

## 项目复盘

按已确认的工作区身份区分项目。只在用户明确结束项目、项目有正式结项记录或服务明确退役时，使用现有维护入口 `project-complete` 或 `project-retire` 并记录依据。单个里程碑完成、目录暂时不可用或长期无更新不能证明整个项目结束。只归档对应阶段或被后续进度替代的历史快照。项目恢复使用 `project-reopen`。

结项时复用项目内的历史与验证结果，按适用条件、做法、例外和可验证的结果合并候选。只保留一份项目复盘。无可归档内容时跳过空笔记。来源和审阅依据留在项目历史与本机审阅记录中。项目局部选择、未核实结论和操作流水不写入跨项目区。

判断能否跨项目复用，先看实际验证结果和适用边界。一个项目已经验证过的方法，只要能说清触发条件、可迁移的做法、可观察的效果和必要限制，去掉项目身份后仍然成立，就直接提炼。无需等待项目结束或另一个项目重复验证。只在一个项目验证过时，不能声称已在多个项目验证。

现有监听器在例行维护中复核进行中的已验证方法、结项记录、归档阶段和历史快照。自动提炼以当前有效的原文审阅和使用结果为依据。归档标记只定位来源。单个项目的结果已经充分时，生成一条跨项目参考。其他项目提供独立证据时，补充到同一条。证据不全的留在原项目，后续继续复核。验收清单、测试名称、助手自述和任务成功状态本身不能证明技术效果。

核对已有同类方法。条件、做法、限制和验证边界相同的表述合并，新增证据补入原方法。否定、数值、适用版本和操作先后不能在合并中丢失。仅主题相近时保持独立。需要综合互补信息时，逐条核实原文后保留一份简洁结论，绑定各来源版本与审阅，旧链接仍可从「已归档」的「跨项目 · 合并来源」查看。来源变更时重新核对，不能沿用旧摘要。用户明确指定跨项目使用的偏好按上方写入规则处理。

跨项目参考不自动注入，不授予项目原文的读取权限。来源撤销、出现冲突或依据不再满足条件时，撤回未被人工修改的自动参考，人工修改的条目另行核对。重复结项或重试时沿用已有复盘和方法，不重复保存。

## Save and verify

For a qualifying event, extract the conclusion, search for matching notes (or reuse an already established match), read candidates, then update or create the smallest useful note and verify the saved content. The user authorizes proactive local capture under these rules; do not ask for routine confirmation. Preserve unrelated content. Explain a material change in the reply when needed. Do not send or share notes externally without authorization.

Prefer Basic Memory write/edit tools. If those tools are unavailable, the confirmed local Markdown vault may be edited with normal file tools and then read through Basic Memory to confirm visibility; the read-only query helper cannot perform writes. If deduplication or verification is unavailable, preserve a task-local draft or explicitly pending capture and report its status, rather than claiming an indexed save. Avoid silently creating duplicates during an outage.

When nothing qualifies, continue quietly. After successful capture, briefly state what was saved, combining multiple captures into a milestone or final update when practical. Never report a save or verification that did not occur.

当前增强入口与证据边界见 [enhanced-memory.md](enhanced-memory.md)。
