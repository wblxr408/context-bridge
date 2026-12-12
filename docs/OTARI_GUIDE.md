# Bridge · Otari 参赛工作台

这个分支实现一个有出处的个人记忆研究流程：对话提取 → 当前记忆检索 →
官方资料核对 → 引用回答 → 调用账本与代码分析 → 中断后继续。
它使用已有 Python、Markdown 记忆库和 SQLite，不安装第二个长期记忆服务。

**当前状态：真实托管提取、综合、网页搜索、代码执行、远程 MCP 和预算拒绝/恢复已取得证据；
真实 DeepInfra 404 后转至 Nebius 成功，回答发布新增来源范围与语义核对。
累计已报告费用 USD 0.115487。见 [补充验收与限制](OTARI_FOLLOWUP_ACCEPTANCE.md)，
不能据此声称获得比赛分数或奖金资格。**

工作台已按用户指定的 Maple Ridge House 适配为暖奶油色浮雕界面，采用 Poppins /
Roboto Mono、卡片任务网格和右侧实际状态仪表。映射与验收见 [设计说明](OTARI_DESIGN.md)。

比赛分支：[`codex/otari-devs-wilding`](https://github.com/wblxr408/context-bridge/tree/codex/otari-devs-wilding)。
首次引入 Otari 的提交：[`2177c03`](https://github.com/wblxr408/context-bridge/commit/2177c03)。
[完整 TODO 与实际验收记录](OTARI_TODO.md) · [演示与提交材料](OTARI_SUBMISSION.md)。

## 启动独立演示

Python 3.12；命令从仓库根目录运行。以下新建独立演示目录，不修改已安装的个人监听器。
原项目依赖体积较大，复用现有 Basic Memory Python 环境也可。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item docs/otari-config.example.json config.local.json
New-Item -ItemType Directory -Force local-vault | Out-Null
Copy-Item docs/demo/vault/*.md local-vault/
```

编辑 `config.local.json`：

- `vault` 指向演示 Markdown 库；状态默认写入 `local-state/otari.sqlite`。
- `otari.models.extract` 使用一个实际可用的开放权重模型。
- `otari.models.reflect` 使用另一个开放权重模型，承担证据综合职责。
- `research`、`analysis` 可复用其中一个支持工具的模型或 Otari 路由策略。
  示例采用本轮实际可用的两个 Qwen 模型；复制前须核对自己工作区的当前目录。
- `reasoning_effort` 按角色配置；示例禁用 reasoning，给结构化正文留出输出空间。
- `tool_transport: messages` 为代码和 MCP 使用 Messages 原生结果；网页搜索与
  结构化模型调用仍走 Chat Completions。仅收到实际结果时才显示工具已验证。
- `otari.models.review` 启用发布前的独立调用审查。候选须先通过本地 schema /
  精确引用校验，再通过语义核对；拒绝后最多修订一次，再被拒绝则不发布。
  示例采用已实际调用的 Qwen3.5-397B 作综合与审查，工具仍可用 Qwen3-30B。
- `response_modes.reflect: json_object` 避免本轮 Nebius 的 schema 解码空白循环。
  采用此模式时仍在应用内执行完整 JSON Schema 校验，不接受任意 JSON。
- `base_url` 默认 `https://otari.ai/api/v1`；密钥只通过环境变量提供。
- `research.official_domains` 是精确域名允许列表。网页检索由 Otari 执行；
  只有允许列表中的公开 HTTPS 文本会由应用独立取回并保存为可核对快照。
  这个独立取回步骤本身不算一次 Otari web-fetch 使用。
- `max_calls_per_day/hour` 与 `max_tokens_per_day` 是共享的本地模型预算。
  **比赛的 Otari 花费限额必须另在 Otari 工作区配置并实际触发验证。**

**复制示例会启用超大证据请求。** 示例将 `otari.max_request_bytes` 保持在
524,288 B，另用 `research.oversize_max_request_bytes` 授权研究台在需要时发送
最多 1,048,576 B 的单次请求。仅对已配置 `otari.models.review` 的新研究任务生效。
超大请求的字节上限须为大于通用上限且不超过 4,194,304 的整数。
删除 `research.oversize_max_request_bytes` 或将它设为 `0` 即可关闭。
原有配置没有该项时仍使用原先的通用上限。

在启动进程的安全环境中设置 `OTARI_API_KEY`。不要把密钥写入配置、命令示例、
截图、聊天或仓库；本指南不提供带真实值的命令。然后：

```powershell
.\.venv\Scripts\python.exe app/otari_app.py workbench --config config.local.json --port 8765
```

打开日志显示的本机地址。此主机上部分固定端口返回 Windows 10013；可改用
`--port 0`，让系统分配端口，再打开日志里的实际地址。

不提供密钥时仍可浏览已保存任务；需要模型的任务会保存状态并明确暂停。
工作台显示“凭据已配置”只表示环境变量存在，不能证明认证或托管请求成功。

## 使用与恢复

“填入示例”只填充输入，不会直接发送请求。点击“开始研究”后，任务保留问题、
对话、原始证据、准备好的模型请求和工具返回结果。点击回答引用即可回读原句。
“执行过程”展示网关实际返回的工具记录；未返回记录时保留未验证状态。

“执行过程”按步骤显示普通请求或超大证据请求的编码字节数和上限。
生成、复核、修订和再次复核分别计算请求大小。完整原文超出普通上限时，
程序先去掉 JSON 中多余的空白。仍超限且已授权时才使用更大的请求容量。
复核需要容纳同一份完整证据及候选回答。任一步容量不足时保留原件，
返回证据不足。网页搜索、远程工具和费用分析仍按通用上限执行。

两类请求共用每小时和每日调用次数及每日 token 预算。字节数与 token 数分别计算。
若超大请求的单步预留超过可用日上限，工作台会列出预估值与可用上限。
当系统为其他任务保留额度时，可用上限会低于页面同时列出的共享日总额。
可缩小检索范围后新建任务，
或调整日上限并重新加载配置，再沿用已保存的完整来源提问。若只是当前可用额度不足，
等额度恢复后继续原任务。已完成的生成步骤可直接复用，仍需完成复核才能发布。

选择“仅远程发布原文”时，应用在发送模型前排除本地来源与观察；缺少远程原文
就返回证据不足。模型不能用措辞覆盖这个来源边界。已完成任务可点“沿用来源重新提问”，
复用原始 scope 下保存的不可变快照，修改问题和引用范围，无须再次搜索或重新开放 MCP。
复用时不能同时追加新对话或更改原始记忆范围。API 对应 `source_policy` 和
`evidence_task_id`，请求不会重新采集来源，除非另行选择网页或远程采集。

综合前快照由应用计算，明确调用数、已报告小计、未知费用调用数和排除范围。
模型生成、审查及后续分析的费用以当前调用账本为准；规范性记忆不能决定本次费用状态。

示例输入见 [conversations.json](demo/conversations.json)。先演示对话提取和最新
修正，再核对 Python 官方 `lru_cache` 文档，最后运行代码分析和恢复流程。
新任务会重新读取来源；继续旧任务则保留原快照，不偷偷替换已发送的证据。

预算、认证、限流和不确定的网络结果会暂停。修复当前配置/预算后点“继续任务”。
一个任务的模型、网关地址和已准备请求被冻结；更换模型/网关或刷新来源需要新建任务。
进程异常退出后，工作租约最长 15 分钟，过期后允许继续；关闭网页不会取消后台执行。
非流式请求用稳定的 `Idempotency-Key`，本地操作与预算预留在同一事务中绑定。
本轮取得过真实非流式缓存重放；超过 23 小时的未确认请求仍停止重发并要求核对。
Messages 流式工具请求不假定享有此缓存：结果未知时禁止再次派发，需人工核对 Otari。
预算、认证等明确拒绝后仍可修复继续；不能承诺无限期只计费一次。

来源不足时不调用综合模型。无效结构或缺少精确支持原句的结果不会成为回答。
精确原句校验只证明引用存在，不能自动证明每个推论都成立；演示者应检查回答语义。
网页快照记录的是有界提取文本，非完整网页归档，最多四个来源，每个最多 60,000 字符。
应用不跟随重定向；失败或不允许的来源会列出警告。

命令行也能运行与继续：

```powershell
.\.venv\Scripts\python.exe app/otari_app.py run --config config.local.json --query '退款重试的幂等约定是什么？'
.\.venv\Scripts\python.exe app/otari_app.py run --config config.local.json --resume YOUR_TASK_ID
```

## 只读 HTTP MCP

MCP 使用独立端口和独立应用；公开端点不会顺带暴露工作台 API。
`remote_mcp.scope` 必须明确，`permalinks` 只列允许公开给 Otari 的来源。
笔记同时满足精确 scope 和 permalink 才能被读取；网页快照须列出具体版本 citation。
默认为演示笔记 `main/demo/refund-policy`。不应将整个个人库加入发布列表。

在运行环境安全设置独立的 `BRIDGE_MCP_TOKEN`，至少 12 字符。它与 Otari 密钥不同。

```powershell
.\.venv\Scripts\python.exe app/otari_app.py mcp --config config.local.json --port 8766
```

提供三项只读工具：`search_memory`、`read_source`、`source_revision`。
支持 Streamable HTTP `/mcp`，要求 `Authorization: Bearer …`；无写入、反思或刷新工具。
`read_source` 可携带 revision，来源变化时拒绝旧 revision，避免悄悄替换证据。

Otari 托管服务无法访问本机地址。后续须选择经授权的 HTTPS 反向代理或受控部署，
仅转发 MCP 应用，配置证书和 `allowed_hosts` 精确主机名，保留 bearer 认证。
在 Otari 添加服务器并只允许上述三项工具，将保存的服务器 ID 写入
`research.mcp_server_ids`，然后从工作台实际读取。本轮已授权的临时入口已完成验收并关闭，
服务器在 Otari 中禁用且令牌已清除；当前配置不再选择该服务器。
应用只把已完成 `read_source` 的实际 JSON 原文纳入回答，搜索摘要或模型声称不算。

## 评分证据与交付边界

| 目标 | 应用中的证据 | 真实托管状态 |
| --- | --- | --- |
| 至少一个开放权重模型 20；不同用途的第二个再 10 | 提取与综合角色、实际模型名称和请求编号 | 两个 Qwen 实际调用、官方 Apache-2.0 模型卡已核对 |
| 路由与回退 10 | 网关实际模型、fallback、attempt count 及吸收失败记录 | 受控 DeepInfra 404 → Nebius 成功，第二次尝试；非宕机测试 |
| MCP 10 | 远程搜索/原文/版本调用及原文参与回答 | Otari 远程搜索、读取和版本原文引用已记录；临时入口已关闭 |
| Web 10 | Otari 完成的搜索记录、官方来源快照与引用 | 托管搜索与官方网页 r2 精确引文通过 |
| 代码执行 10 | 实际 code/stdout/exit_code 与账本分析 | 托管沙箱退出码 0，与收到的任务账本一致 |
| 预算 10 | Otari 预算拒绝及保存任务后继续 | 实际服务端拒绝，恢复额度后同一任务完成 |
| 多模型分工 10 | 不同角色实际模型调用与用途 | 提取与综合/工具使用不同模型，实际请求已保存 |
| 项目与演示 10 | 可操作工作台 + 参赛者亲自录制的演示 | 本地界面通过；真人视频待录 |

Otari 功能类别最多 60 分；上表是理论覆盖，不是已得分。
护栏与按用户预算不在本分支的六项主目标中。启用开关、本地预算或本地 MCP
都不能独自证明相应 Otari 功能已在应用中使用。

本轮按阶段只运行新增功能契约，没有重跑旧回归套件；未运行安装器或替换个人服务。
本轮真实托管证据记录了任务 ID、模型、请求 ID、实际工具结果、费用和失败探索，
见验收报告；未把配置或合成记录当成实际执行。仍需参赛者真人连贯演示。

## 依赖与来源

官方接口与工具：[API reference](https://github.com/mozilla-ai/otari/blob/main/docs/api-reference.md)、
[tools](https://github.com/mozilla-ai/otari/blob/main/docs/tools.md)、
[MCP](https://github.com/mozilla-ai/otari/blob/main/docs/mcp.md)。
官方 MCP Python SDK 2.2 提供 HTTP 协议；Starlette/Uvicorn 提供本机服务。
Fraunces 字体以 SIL OFL 分发，见 [字体许可证](FRAUNCES-OFL.txt)。
项目整体许可证仍沿用仓库原状态，未擅自替作者选择。
