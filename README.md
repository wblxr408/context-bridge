# Context Bridge

[原生客户端与 Hook 对照实测](docs/native-comparison-20261229.md)涵盖 Claude Code 资料送达、进程树开销与热检索。新版降低了 Windows 空工具事件的成本，完整任务仍慢于使用原生项目文件的对照组。

组织工作台可从完整任务轨迹生成记忆、追溯原文、演进维护程序并使用记忆图检索。[WikiTrace、MemEvolve 与 CoEvo-Mem 操作说明](docs/PAPER_MEMORY.md)

组织管理工作台的最新功能见[实现清单](docs/ORGANIZATION_TODO.md)。[规则提案与依据](docs/KNOWLEDGE.md)、[跨部门权限和外部身份](docs/PROJECT_ACCESS.md)、[协作编辑与跨系统作业](docs/WORKFLOW.md)均附运行入口。

[组织功能 TODO 与验收](docs/ORGANIZATION_TODO.md) · [双人试用包和评分说明](docs/study/README.md) · [比较直接与间接影响的界面](docs/research/indirect-impact-workbench.png)

**组织知识管理分支。** [团队规则工作台](docs/ORGANIZATION.md)可在本机为两个成员建立独立身份，审核、发布和撤回有出处的规则，按版本追到受影响的结果，并由责任人关闭复核。代理可在指定范围内登记任务使用。参见[调研总览](docs/research/README.md)。

[![M8ven Score](https://m8ven.ai/badge/mcp/wblxr408-context-bridge-1g1nhf?v=cc714653076f803031e714c85887629e)](https://m8ven.ai/mcp/wblxr408-context-bridge-1g1nhf?s=readme)

**为 Codex 和 Claude Code 提供可恢复的任务交接、有出处的长期记忆，以及 checkpoint 的摘要、隔离、恢复和到期删除。**

Context Bridge builds resumable task handoffs and evidence-backed personal memory on top of an existing Basic Memory installation. Codex and Claude Code share the same Markdown knowledge base, MCP bridge and background listener.

本分支新增 **Otari 记忆研究台**：对话提取、官方资料核对、精确引用、调用账本、
代码分析与中断恢复，以及受发布名单限制的只读 HTTP MCP。
见[独立启动与使用指南](docs/OTARI_GUIDE.md)、[TODO 与阶段证据](docs/OTARI_TODO.md)
和[真人演示/提交材料](docs/OTARI_SUBMISSION.md)。代码与本地契约已完成；真实托管
验收待配置密钥后进行，当前不宣称比赛得分。

项目在既有 Basic Memory `main` 上增强检索、事实历史、知识页和任务连续性。Markdown 是权威知识源；SQLite、向量及派生页用于索引和缓存。后台复用原 `EngineeringMemoryListener`，前台通过现有 MCP 和提示 Hook 接入两客户端。

项目支持 **Codex 和 Claude Code**。截至 **2026-10-13**，本地部署完成，最终 **87 项功能回归通过**；两端实际 MCP 配置、30 秒 Hook、checkpoint 恢复和原监听任务的真实到期删除已经验收。Claude 原生模型验收时，其模型渠道返回 **503**，该次调用未得到成功结果；这是渠道服务可用性问题。具体证据见[完整验收记录](docs/checkpoint-lifecycle验收.md)和[结构化证据](docs/checkpoint-部署端到端验收.json)。

## 能解决什么

- 长任务跨会话时，保存目标、约束、完成证据、失败原因和下一步，并通过精确 cursor 恢复。
- 中文历史问题通过字词 BM25、多语向量、重排与有限关系扩展检索，返回可回读的来源。
- 对来源明确的事实保留原文、角色、时间和修改历史；观察及知识页可从权威笔记重建。
- 反思回答综合当前证据并提供出处；无来源或额度不足时明确返回限制。
- Codex 与 Claude Code 按当前问题和工作目录注入相关记忆，同会话重复资料抑制。
- 旧 checkpoint 先形成历史摘要、退出当前上下文，再隔离和到期删除；仍能恢复隔离原件或读取删除后的墓碑。

## 质量优先的读取规则

先用相同的获准来源核对结论、例外条件、引用和未能回答的任务，再比较资源用量。即使请求更小，只要漏掉一个会改变决定的条件，就不能认定优化通过。

- 公开 `memory_recall` 默认交付完整的已选获准正文。`compact=true`、Hook 和普通检索列表适合浏览。按 `readback` 取得当前审核范围内的原文后再判断。来源失效时重新检索。
- 反思、研究和复核需要同一版本的完整依据。研究请求只允许省略 JSON 的多余空白。若返回 `insufficient_evidence`，查看 `evidence_budget` 和 `incomplete_sources`，区分请求容量、原文缺页和来源版本问题。保留原件的任务可以在容量允许时复用材料，复核仍单独计算额度。
- 知识页缺少完整证据时会标记为 `stale`。原版本可按版本号查阅。重新生成前应核对当前来源、规则和权限。旧队列的裁短输入会转为 `needs_review`，不能作为完整问答自动发布。

公开接口与回归案例见[知识页和证据](tests/test_quality_evidence.py)、[研究与复核](tests/test_quality_research.py)、[客户端回读](tests/test_quality_native_hook.py)和[捕获与预算](tests/test_quality_capture_input.py)。

## 功能与入口

| 功能 | 实现与使用方式 |
| --- | --- |
| 任务交接 | `context-bridge/` 技能；目标、需求版本、所有权与交接回执 |
| 混合检索 | MCP `memory_recall`；项目范围、时间过滤、来源去重、历史显式开启 |
| 有出处的反思 | MCP `memory_reflect`；当前事实与原文支持，复用模型预算 |
| 持续知识页 | MCP `memory_knowledge_page`；来源变化标记过期，支持刷新 |
| 自动记忆 | 原监听器处理 Codex/Claude 记录；前台工程记忆技能负责明确的持久决策 |
| 提示注入 | 原生 `UserPromptSubmit` Hook；当前问题、cwd 和重复抑制 |
| 历史补录 | CLI `backfill`、`import-document`、`import-git`；补录入队后渐进处理 |
| checkpoint 生命周期 | CLI `checkpoint-plan/apply/restore/purge`；复用原任务维护周期 |
| 本地升级和恢复 | `install.py`、`install_checkpoint.py`；停写锁、代码配置备份和恢复 |

## 架构

```mermaid
flowchart LR
    C[Codex] --> M[既有 Basic Memory MCP 桥接]
    A[Claude Code] --> M
    C --> H[提示 Hook]
    A --> H
    M --> R[混合检索与证据综合]
    H --> R
    R --> V[main Markdown 权威库]
    R --> I[可重建索引与事实缓存]
    L[既有 EngineeringMemoryListener] --> I
    L --> V
    L --> Q[已批准 checkpoint 到期维护]
```

默认嵌入采用多语 MiniLM，重排采用 BGE。自动 Hook 优先使用字面证据，精确路径/错误码和充分命中不会启动检索模型；证据不足时才补充语义候选，最多重排 8 个供 4 个注入槽位。普通 MCP 默认 hybrid、最多重排 20 个；`memory_recall` 可显式选择 `mode="adaptive"`，或通过 `allow_semantic=false` 禁止该模式的语义升级。模型失败时 adaptive 保留已有字面结果。

adaptive 最多处理 1,024 字符查询、16 条候选、64 个语义片段（每条最多 6 个）；受限前缀不会覆盖完整向量缓存。没有搜索到整个库时会报告 `routing.semantic_limited`。当前模型阶段的 6 秒检查是软预算，不能保证中断单次正在运行的推理；Hook 的端到端 2 秒总期限仍在优化 TODO 中。长提示的可选 Hook 采用 text 路由，保留完整问题。历史摘要不进入当前反思、知识页和自动上下文；明确使用 `include_history=true` 才纳入历史召回。

## 环境与安装

当前部署脚本针对 **Windows + Python 3.12**。2026-11-30 优化候选的原生 MCP 与本地模型业务验收使用 Basic Memory **1.0.0**、FastEmbed **0.8.1**；依赖记录见 [requirements.txt](requirements.txt)。上方 2026-10-13 的部署记录使用 Basic Memory 0.23.2。优化候选已收敛 listener、SDK 及保留业务数据的运行时升级入口；实际启用状态和剩余能力见 [优化 TODO](docs/token-quality-todo.md)。

这是对既有个人记忆安装的升级。运行安装脚本前，目标机器需要已有：

1. Basic Memory 的 `main` 项目和本地 Markdown 知识库。
2. `~/.codex/services/engineering-memory` 的配置、状态数据库和 `EngineeringMemoryListener` Windows 任务。
3. Codex、Claude Code 各自已配置的本地 Basic Memory stdio MCP 路由。
4. 用于模型归纳的原有 Codex 登录，以及可使用的多语模型缓存。

仓库不提供全新主机的一键初始化器。它保留既有项目、配置、监听器和预算，在这个基础上升级。

工作区绑定优先使用客户端给出的 MCP roots 或显式 `--session-scope`。如果 Codex 启动 stdio 时使用项目目录、但不提供 roots，可在 Python 参数中使用 `["-u", "<已安装的 basic-memory-mcp-bridge.py 绝对路径>", "--bind-project-cwd"]`，同时移除固定指向知识库的 `cwd`。此选项使用进程实际目录，跳过卷根、用户目录及其父目录和默认知识库，也保留已有显式绑定。未绑定的会话仍拒绝读取。仅在受信任的宿主按项目设置工作目录时启用。

工作区检索只采用有明确归属的主库结果。跨库搜索时，相同相对路径或 permalink 不能替其他库证明归属。远端仓库 URL 不会把未归属笔记映射到某个项目。检索旧记录可显式设置 `include_history=true`，作用域限制仍生效。

克隆后，在仓库根目录使用 Basic Memory 所在的 Python 环境：

```powershell
git clone https://github.com/wblxr408/context-bridge.git
cd context-bridge

$MemoryPython = Join-Path $HOME 'AppData/Roaming/uv/tools/basic-memory/Scripts/python.exe'
uv pip install --python $MemoryPython -r requirements.txt
```

MCP、Hook 和后台任务必须使用这个安装了 Basic Memory 与 FastEmbed 的同一环境。只指向另一个没有这些依赖的 Python，会在真实请求中报依赖错误。

升级既有运行时，保留已选模型、资源限额、用户配置、原文和队列：

```powershell
& $MemoryPython install.py --runtime-only
# 已具备增强检索与监听器、仅升级 checkpoint 时使用：
& $MemoryPython install_checkpoint.py
```

默认入口与 `--runtime-only` 相同。安装器取得原 listener 字节锁后，整体替换 app 目录并更新兼容的 SDK/stdio 适配器；保留计划任务动作和 B03 包装入口，不重置模型或执行全量索引重建。备份及确切回执位于服务目录 `backups/runtime-<id>/`。需要不同于原安装代码的兼容回退版本时，用 `--rollback-source <reviewed-source-root>` 指定已验证来源。模型、计费、批次和主库的兼容性须由相应业务场景证明，版本标签本身不构成验收。

服务重启后用实际读写确认新入口。已加载旧 SDK 的长期进程需要重新连接以加载新适配器；其他聊天的绑定与配置不由安装器重写。尚无原始派发/结果凭据的旧重试会保留原文和费用并进入 `reconciliation_required`，不会自动加入新批次；`batch-status --home <service-home>` 的 `legacy` 字段提供对应审计入口。

### 个人监听器的磁盘与内存

在 Windows/NTFS 上，可以对正在使用的 SQLite 主文件启用文件系统压缩。文件的逻辑长度保持原值，资源管理器的「占用空间」反映实际分配字节。工作台、Hook 和预算账本沿用同一 SQLite 路径、事务和权限。以下命令针对服务主库。随附的 WAL、共享内存文件和模型目录按各自的实际空间另计。[Windows compact](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/compact)

```powershell
$serviceDir = Join-Path $env:USERPROFILE '.codex/services/engineering-memory'
compact.exe /C (Join-Path $serviceDir 'state.sqlite')
```

2026-12-09 本机快照主文件的逻辑和原始分配长度为 3,875,377,152 字节。常规 NTFS 压缩后的在线主文件分配 1,789,976,576 字节。相同快照经 SQLite 重排再压缩为 1,779,081,216 字节，本机采用直接压缩。通过 SQLite backup API 生成一致性快照后，Zstandard 的 `-16 --long=26` 得到 319,449,394 字节的离线归档。还原到独立数据库后，通过监听器原生接口读取早期和近期的原始事件、事件列表、时间线，并验证提交的更新可以重新打开。归档需解压成数据库才能供现有客户端直接读写。

中文证据核验可从原有量化 ONNX 文件按需映射权重。一次性转换只生成约 2.1 MiB 的图描述和位置表；运行时仍使用原有模型。模型目录位于服务的 `models/claim-nli-<revision>`。准备工具需要 ONNX，仅转换时使用。服务端复用已安装的 ONNX Runtime、NumPy 和分词器。已有模型在首次准备映射时可执行以下命令。

```powershell
$claimDir = Join-Path $serviceDir 'models/claim-nli-0864ced79bf1ef851bfaf9dd9de0aa54d735d9d0'
uv run --no-project --with onnx python prepare_claim_weights.py $claimDir
```

检索与证据核验共用同一个有内存限额的模型进程。切换任务会释放前一组模型。监听器取得本次启动的原生工具清单后，空闲回收的进程在下一次纯数值请求中直接推理；原生笔记访问按需启动子进程。本机将 `config.json` 中 `resource_manager.idle_seconds` 从 600 调为 30。空闲时资源释放更早，下一次使用需要重新加载。衡量时应分别记下请求延迟、监听器进程树的驻留工作集与私有提交，并注明是否在推理。原有 Job 内存上限 1280 MiB 继续生效。

本机实测中，较短空闲窗口结束时，监听器进程树驻留约 20 MiB，私有提交约 48–53 MiB。此前模型仍留在内存时，私有提交约 1,335 MiB；两个数字对应不同驻留状态。连续执行中文段落检索、证据核验、再次检索，纯数值进程树采样峰值为 561.6 MiB 驻留、821.2 MiB 私有提交。两次检索对相关与无关段落给出相同分数，核验返回符合预期的类别。单次冷核验从 24.41 秒降至 3.99 秒。同一进程随后首次读取原生笔记耗时 17.22 秒。以上是该主机和工作负载的观测值。

### 运行时回退

按升级返回的确切回执回退代码，保留升级后新增的原文、审阅和队列：

```powershell
& $MemoryPython install.py --runtime-restore '<service-home>/backups/runtime-<id>/receipt.json'
```

旧代际回执不能覆盖更新的运行时。回退中断时保留停止状态，可按同一回执继续；SDK 文件有未知后续修改时保留现场供审阅。隔离或自定义服务可显式使用 `--home <service-home> --already-stopped`，仍须取得实际 listener 锁；此模式不改写全局 SDK、插件或计划任务。

历史全量模型/配置迁移保留为显式 `--legacy-full`，历史含数据库备份的恢复仍为 `--restore <legacy-backup-directory>`；这两条路径只适用于原默认服务，不接受自定义运行时目标，不能与新回执混用。checkpoint 专项部署继续使用自身备份格式。

## 日常使用

通过已连接的 MCP 调用：

```json
{
  "tool": "memory_recall",
  "arguments": {
    "query": "这个项目上次决定采用什么方案？",
    "scope": "C:/work/my-project",
    "limit": 5
  }
}
```

来源可用 Basic Memory 的 `read_note` 精确回读。历史问题需在召回参数中明确设置 `include_history: true`。

前台 CLI 使用已部署服务路径：

```powershell
$Service = Join-Path $HOME '.codex/services/engineering-memory'
$MemoryCli = Join-Path $Service 'app/memory_cli.py'
$Scope = (Get-Location).Path

& $MemoryPython $MemoryCli recall '之前的验收约定' --scope $Scope
& $MemoryPython $MemoryCli reflect '目前采用的方案和理由是什么？' --scope $Scope
& $MemoryPython $MemoryCli page '项目开发约定' --name '项目开发约定' --scope $Scope
```

补录历史和材料：

```powershell
& $MemoryPython $MemoryCli backfill --source '<configured-log-directory>' --kind codex
& $MemoryPython $MemoryCli import-document --source '<workspace/document.md>' --scope $Scope
& $MemoryPython $MemoryCli import-git --scope $Scope --limit 50 --after 2026-01-01
```

历史补录只从已配置的来源读取；入队表示等待处理。分类和反思沿用原预算：每小时 2 次、每天 8 次、每天 60000 tokens，单次预留 12000。不会因重新安装清空预算账本。

## checkpoint 删除规则

| 通道 | 默认规则 |
| --- | --- |
| 普通 | 原件至少 24 小时，审核隔离后保留 72 小时 |
| 快速 | 明确批量请求可免等原件年龄；默认隔离 60 分钟 |
| 数量 | 同任务超过 8 份目标保留 3 份；同 cwd 超过 20 份目标保留 10 份，保护规则优先 |

最新恢复点、固定、使用中、原件依赖、未知身份/时间/目录，以及未完成覆盖审核的来源均受保护。`--active-session` 可明确保护活动聊天。

删除按以下顺序推进：

1. 为精确来源编写覆盖审核及读者核对依据，生成计划。
2. 写入每组历史摘要并回读；使用固定 tokenizer 计量完整 Markdown，上限 2000 tokens。
3. 原件移动到隔离区，退出当前召回，增量协调原生索引；同步失败时阻止永久删除。
4. 隔离期内精确 cursor 可回读原件，恢复后自动固定。
5. 原监听任务在真实期限后重新核对保护和摘要版本，删除原件；旧 cursor 返回墓碑及摘要链接。

```powershell
& $MemoryPython $MemoryCli checkpoint-plan --review review.json --lane fast --fraction .8 --active-session '<session-id>'
# 将返回的计划保存为 plan.json，按计划准备并审核 drafts.json。
& $MemoryPython $MemoryCli checkpoint-apply --source plan.json --drafts drafts.json
& $MemoryPython $MemoryCli checkpoint-restore '<exact-permalink>'
```

原监听器启动时立即处理已到期的批准项，随后按既有 300 秒周期维护；它不会自行批准新的原件删除。隔离暂存原件，实际到期删除才释放对应原件空间。详细审核字段、摘要修订事务和失败处理见 [checkpoint 生命周期](context-bridge/references/checkpoint-lifecycle.md)。本规则管理 Basic Memory 原件；local bundle retention 是另一条显式工作流。

## 项目归档、经验提炼与遗忘

整项目只在确认结项或退役后退出当前上下文。已验证且适用边界清楚的方法可以提前提炼，单个项目即可提供充分证据。项目复盘和跨项目参考保留方法、适用条件、验证结果和例外。自动生成的参考不会自动注入其他工作区。详见[方法调研与边界](docs/archive-memory-research.zh.md)。

同一监听器在例行维护中更新 `project-lifecycle.json` 的 `coverage` 和 `condensed`。前者统计归档覆盖情况，后者统计本轮进入可恢复隔离的项目原件。用 `project-coverage --detail` 只读查看项目、文件夹、归档类型、保留原因和待复核段落。按同一项目、目录、代理和会话核对较新版本，比较同名章节中按顺序保留的段落，行号从正文起算。改写和拆散保存的内容可能匹配不到。逐段或整篇相同均不授予清除权限。

本机负责人可用 `project-learning --detail` 只读查看历史快照中的候选经验、原文行号、观察到结果的行号和仍未验证的范围。例行维护在 `project-lifecycle.json` 的 `learning` 下只写计数，每轮最多计算 32 条新语句的向量。命令行可按需一次算完。旧来源撤销、审阅过期或原文变化后，下一轮会重新核对候选和缓存。

| 复核信息 | 含义 |
|---|---|
| `matches` | 只在同一项目内比较相同角色、数字和限定词相容的语句。保留各自的来源和例外。 |
| `guide_matches` | 单独比较已通过审阅、仍然有效的跨项目指南正文。显示相近方法的位置，不把其他项目的原始快照带进来。 |
| `prior_use` | 按原件审阅编号反查已提炼的方法。同一快照可能还有其他独立信息。 |

本地模型用余弦相似度筛选待复核项。快照间暂取 0.80，压缩后的指南暂取 0.75。后者在一批 339 份历史快照上调试，找回两处约 0.78 的改写，同时过滤了一处约 0.68 的同主题异义句。这是本机调试结果，尚未独立评估泛化能力。相似度和已采用记录均不授权合并、自动注入或删除。复核时需逐条确认结果支持结论，并说明独有信息的保留位置。

**项目方法如何精简**

1. 仅处理已结项或退役项目中由系统管理的 `procedure`。审阅必须绑定当前原文版本，有实际验证结果，且项目复盘和跨项目参考已发布并回读。普通笔记、检查点、未知字段、被固定或依赖的来源都不走这条流程。
2. 在 SQLite 审阅记录的 `scoped_consumer_evidence` 中，`current_spans` 和 `rule_roles` 标明保留的完整段落及顺序。`archive_discard_spans` 仅列经核实可删的完整过程段落。两者须覆盖全部正文且互不重叠。前端标记、Markdown 同名属性和新旧时间不能代替审阅。旧记录没有这项依据时保留原文。
3. 例行维护将符合条件的原件隔离 30 天。仅在项目内保留精简的验证依据，使用原审阅编号跟踪变化。到期重新检查来源版本、复盘、跨项目结论、冲突、依赖和工作区状态。重开项目、有人修改摘要、恢复原件或来源失效均能阻止原计划清除。恢复的同一版本不会再次自动隔离。
4. 主动撤销依据时，按项目和原审阅编号撤销。系统用剩余支持重新判断方法，无法支撑的自动参考会撤回，人工修改的内容留待核对。已明确撤销的依据不会因恢复原件而重新获批。原件清除只针对对应版本及本服务的相关审阅记录，不保证清除已有备份、外部索引或独立日志。

现有负责人 CLI 可单独预览某个已审核版本。下例的段落编号从正文第一段起算，使用空行分段。替换示例编号后，只有 `project-condense` 加 `--apply` 才会按指定段落进入隔离。恢复用 `project-restore` 加操作编号，撤销精简证据用 `project-revoke-evidence` 加同一项目和审阅编号。

```powershell
& $MemoryPython $MemoryCli project-coverage --detail
& $MemoryPython $MemoryCli project-learning --detail
& $MemoryPython $MemoryCli project-condense --scope '<project>' --review-id 17 --discard-paragraphs 5 6
```

**会话快照** 沿用上面的独立摘要审核和恢复流程。检查显式依赖时覆盖各类型笔记。旧版计划缺少原文版本凭据时需重新生成，旧隔离记录缺少原文或摘要凭据时暂停清除。

### 归档与提炼参考来源

本节按实际用途列出归档与提炼所参考的外部资料。调整方法时同步更新对应条目。项目内的私有案例、验证原文与快照编号只保存在本机。

| 用途 | 来源 | 在本项目中的作用 |
|---|---|---|
| 本机语义检索 | [多语 MiniLM 模型卡](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2) · [Sentence Transformers 相似句检索](https://www.sbert.net/examples/sentence_transformer/applications/paraphrase-mining/README.html) | 用多语句向量和余弦相似度筛选待复核的语句对。 |
| 经验提炼 | [Agent Workflow Memory](https://arxiv.org/pdf/2409.07429) | 借鉴从成功操作归纳流程的做法，分离实例参数，保留适用条件。 |
| 保留策略调研 | [MemoryBank](https://arxiv.org/pdf/2305.10250) · [Selective Forgetting](https://arxiv.org/html/2608.28978v1) | 仅对照时间衰减、访问频率和重要性排序，未套用实验阈值或按低频删除。 |
| 恢复机制调研 | [AWS AgentCore Memory](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory-create-a-memory-store.html) · [Google Memory Bank](https://docs.cloud.google.com/gemini/platform/scale/memory-bank/revisions?hl=en) | 对照原件与长期经验的独立保留策略、历史版本的恢复期限。 |
| 来源撤销 | [LEDGER](https://arxiv.org/html/2611.20927v1) · [Zep](https://help.getzep.com/v4/deleting-data-from-the-graph) | 参考旧版本重放的防护方式，检查共享摘要中是否仍有被撤销的内容。 |
| 依赖复核 | [Hindsight #5957](https://github.com/hindsightai/hindsight/pull/5957) · [Hindsight #7608](https://github.com/hindsightai/hindsight/pull/7608) | 参考用剩余证据重建结论及写入前重查新增依赖的做法。 |
| 遗忘评测对照 | [AfterDeleteBench](https://arxiv.org/html/2610.31366v1) · [MemCut](https://arxiv.org/html/2610.21405v1) | 对照从未接触过原文的情形，分别检查检索可见性和残留信息能否被恢复。 |
| 迁移评测对照 | [LongMemEval](https://arxiv.org/pdf/2410.10813) · [MemoryArena](https://arxiv.org/pdf/2602.16313) | 关注新结论能否取代旧结论，以及经验能否改善后续决策。两类评测仅供设计参考，本项目未报告这些基准的跑分。 |

## 验证与已知边界

最近一次实际完整回归：**87 项，87.040 秒，OK**，包含真实多语嵌入、重排与 stdio MCP。复现功能回归：

```powershell
$env:MEMORY_E2E_MODELS = 'true'
& $MemoryPython -m unittest discover -s tests -v
```

以下入口执行真实客户端业务，会创建专用验收数据、操作隔离并清理自己创建的测试记录；需要既有安装和本地写权限：

```powershell
& $MemoryPython accept_hook.py
& $MemoryPython accept_checkpoint_installed.py
```

两端实际 MCP、Hook、恢复和真实到期删除已通过；到期验收由原监听任务执行，不伪造时间。专用验收隔离期为 1 分钟，正式默认仍 60 分钟。完整证据见 [checkpoint 部署验收 JSON](docs/checkpoint-部署端到端验收.json)。

需要保留的限制：

- Claude Code 已接入且 MCP/Hook 验收通过。原生模型验收时，Claude 渠道有界重试返回 `503 all nodes exhausted`；待渠道恢复可用后补验该模型调用，保留该次验收缺口。
- 冻结中文指定来源检索为 **5/6**；未替换失败题的 gold，不据此宣称整体优于 Hindsight。
- 历史队列继续按既有预算渐进处理，未完成全部历史分类。
- 并发资源压力曾导致一次 ONNX 内存分配失败；该业务独立重跑及最后完整回归通过，任意并发负载下的容量未验证。
- 安装脚本和实际主机验收针对 Windows；其他操作系统的完整客户端部署未验证。
- 发布包不含模型缓存和现场评价私有输入。`evaluate_memory.py`、`evaluate_synthesis.py` 需要相应现场数据；`build_artifacts.py` 是原工作区的交付工具，依赖仓库外 `outputs/` 和本地评价 JSON。

## 项目结构

```text
app/                  记忆运行时、监听器、MCP 代理、模型综合与 checkpoint 生命周期
context-bridge/       任务连续性技能、交接脚本与工作流说明
engineering-memory/   工程记忆技能、检索及捕获流程
tests/                消费行为、边界、恢复及 MCP 功能回归
openspec/             已有需求、设计、规格与完成记录
docs/                 实施说明、现场评价及安装验收证据
deployment.py         既有配置变换、备份及恢复
install.py            默认运行时升级；显式历史全量迁移
runtime_deployment.py 运行时/SDK 回退，保留当前业务数据
install_checkpoint.py checkpoint 专项升级
accept_*.py           真实客户端业务验收入口
```

## 设计来源与文档

项目借鉴 Hindsight 的多路检索、事实观察、持续知识页和反思思路，适配现有个人工作流；尚未实现完整 Hindsight 服务、全部 SDK、连接器或其同语料研究基准。ContextRail 是账号下的另一独立 SDK 项目。

- [实施说明与历史验证](docs/记忆升级实施说明.md)
- [模型和安装验收](docs/真实模型与安装验收.json)
- [真实中文指定来源检索](docs/真实中文检索结果.json)
- [checkpoint 最新部署验收](docs/checkpoint-lifecycle验收.md)
- [增强记忆契约](engineering-memory/references/enhanced-memory.md)
- [第三方声明](THIRD_PARTY_NOTICES.md)

仓库保留 vendored watchdog 的原许可和版权文件。项目整体的开源许可尚未指定。
