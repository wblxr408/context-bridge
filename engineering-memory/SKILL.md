---
name: engineering-memory
description: Retrieve engineering history from Basic Memory and retain lasting preferences, verified reusable lessons and consequential ongoing constraints. Skip one-off task details and routine acceptance results by default.
---

# Engineering memory

只在当前任务需要时使用最新有效结论。每条结论写一次，保留条件和例外。更正后用最终说法，旧称、聊天经过和重复引文留在历史资料中。

Use the existing `basic-memory` MCP service, project `main`. The confirmed local vault is `C:/Users/wblxr/basic-memory`. The unrelated `memory` server is not this knowledge base. This skill guides the agent; Basic Memory provides storage, indexing, and tools. Plugin SessionStart/PreCompact hooks supply lifecycle context, not autonomous evaluation of every conversation event.

Load only the relevant procedure, and reuse it within the task:

- **Recall:** Before relying on personal engineering history or making a consequential technical decision, read [retrieval](references/retrieval.md). Reuse applicable notes already read; changed scope or evidence can trigger a new search.
- **Capture:** Read [capture](references/capture.md) before writing. Honor explicit save requests. Otherwise save only a lasting user preference, verified reusable lesson or continuing constraint that changes a concrete future decision. Skip one-off tasks, routine acceptance results and temporary choices. Keep handoffs in task state.
- **项目归档与复盘**　只在明确结项或退役时按[项目复盘](references/capture.md#项目复盘)处理整个项目。阶段交付和旧快照单独归档。跨项目区仅保留可迁移的方法和适用边界。
- **Background listener:** For multi-client monitoring, status, source configuration, budgets, or stop/start, read [listener operations](references/listener.md). The user has authorized Codex and Claude Code sources plus periodic incremental reconciliation.
- **Connection failure:** If native tools are missing or cannot connect, read [connection fallback](references/connection.md). Its local helper uses the same MCP service and supports read-only retrieval.

Do not load all references on every task. Generic explanations and edits with no personal-history dependency can skip recall. Events with no new or changed knowledge need no capture. Routine retrieval stays quiet; explain material conflicts, failures, or the effect of prior knowledge. After a successful save, briefly state what was retained.

The user has authorized routine local capture under this workflow. Preserve evidence boundaries and deduplicate before saving; verify saved content. Store durable facts in Basic Memory, execution guidance in this skill, and only the short trigger in global AGENTS.md.

For development-learning and instinct promotion, read ../dev/references/learning.md. Keep project-scoped evidence, uncertainty and applicability in Basic Memory main. Use the existing listener; do not start ECC continuous-learning as a second observer.

- **增强召回、事实观察、知识页、反思、自动注入和历史补录：** 读 [增强记忆](references/enhanced-memory.md)。复用 main 与既有监听器。
