# Context Bridge 优化 TODO

计划：[token-quality-plan.md](token-quality-plan.md)。

2026-12-10，原工作台、企业账号和个人运行时已整合。Windows 在原有监听服务上启用包含 B07 的 `7020fd2`，伴随的 Rail 运行版本为 `589e92c7`。原账本的工作台检索与详情核对通过。下文 11 月的部署指针为历史记录。

2026-11-30，用户要求续做此前暂停的 11 组优化。Bridge 的 6 组代码现已收齐，最后生产提交为 `83dc6206dc28444d8365c97e9fcf482ceb47ee61`。Windows 运行指针仍为 `239193278a8c0b7587d1414d37604e8e86504e96`，尚不含最后的 Codex 压缩代际修复。现役 owner 已读回已审阅的项目原文；实际配置的 Hook 完整交付仍待验收。用户最新要求先收齐代码，暂停追加运行验收及收益测量。跨账号接续入口为 `D:/ContextRail/CONTINUE_OPTIMIZATION.md`。

- [x] 基于 c399892 建立独立任务工作树，保留 Otari 和已安装服务。
- [x] B01：共享计费、知识治理、MCP、listener、SDK、旧任务迁移、保留数据的升级/回退和 Rail adaptive 检索收敛已实现并在本机启用。
- [x] B02 候选在已启用的笔记目录中按来源及审阅变更局部更新关系。重名候选有歧义时不选任一目标。
- [x] B03：移除包装层全进程轮询及对其他 MCP 的工作集清理；继续由原 ResourceBroker 管理所属 worker 的 CPU/内存限额和空闲回收。
- [x] B04 候选通过既有 Rail Claude Hook 调用 Bridge 准备检索材料，从宿主取得可信 task_id，以原始压缩事件确定代际。完整正文随最终 stdout 成功 flush 后才确认交付。
- [x] B05 候选将可选 Hook 的冷启动、排队、管道和模型计入同一个两秒期限。超时只取消所属作业，模型在短锁之外运行，交付确认遇忙可以重试。
- [x] B06 候选支持指定时点、历史和当前审阅视图。返回可引用原文，冲突时列出依据并弃答。新事件保留原始 source_time；只有日期或时区未知时按已有精度回答，旧事件已经丢失的精度无法恢复。
- [x] B07 候选按已 flush 的原文范围发送增量。已准备结果遇到其他交付成功时重算差量，普通重复轮次不重发，新的压缩代际可重新交付。flush 表示已输出，对模型是否理解没有观测值。
- [x] B07 Codex 直连入口消费同 workspace/session 的原生 `context.compacted` 事件身份。仅在已登记源与已提交游标追平时复用交付回执；监听落后、未知会话或源文件替换时保守允许重新交付。原生 payload 不能自选 task/generation，SDK 的可信代际接口保留。修复提交 `83dc620`，尚未部署。
- [x] B08 候选按每事件最多 3 条笔记、12288 UTF-8 字节及供应商上限处理已返回批次。缺失或超预算的事件保留原文待处理，覆盖不全的材料进入 needs_review，同批有效结果可以发布。已保存响应可恢复发布，无须重复推理。知识页按 scope 跟踪输入，无关项目变更保留页版本，同 scope 仍保守失效。
- [x] B06 补查旧值。`e9c1425` 使旧值可检索到历史证据，争议答案同时保留双方原文，14 个时间查询场景通过。
- [x] B05 空写入队列轮询。`2391932` 将原生别名发现推迟到存在待处理写入时。新增两个消费者场景验证阻塞别名库时的 Hook 读取，以及有写入时的同目标顺序与重试。
- [x] Windows 运行指针切到 `239193278a8c`，兼容回退 `c8206c8c18e4cb227e546774d24ad24fbf0120fd` 通过 3 个跨版本场景。切换回执为 `C:/Users/wblxr/.codex/services/engineering-memory/backups/runtime-20261130T152711Z-09a41e3a/receipt.json`。
- [x] B07 的 `83dc620` 已随 `7020fd2` 部署到既有监听服务，保留运行数据与回退副本。
- [ ] 用真实生成模型评估 B08 多事件提取的覆盖、遗漏和原文一致性。
- [x] Windows 已配置的 Codex 和 Claude Hook 均完成压缩交付验收。通过原生事件重放，每端首次及压缩后各返回同一段 1080 字节的完整记忆，两次重复触发均为 0 字节。Claude 还在恢复事件返回了必需任务包，重复恢复未再交付。现场使用已就绪的监听服务；冷启动或繁忙时可选记忆仍受期限约束。
- [ ] 每项目 12 个固定真实场景，旧新版各跑 3 次，对照任务质量、供应商总 token、整体 P95 和资源恢复。用户已确认此项不阻止当前使用。

## 本轮续做与验收

首轮集成验收时 Bridge 候选为 `9a3c025`，当时运行指针为 `148845ff`。该轮共通过 71 个不同功能场景。Bridge 45 个，包含时间与冲突 12 个、目录关系 2 个、知识页 2 个、批次发布 4 个、Hook 15 个、可选期限 6 个及受影响的保留/偏好 4 个。Rail 单独计 23 个，跨项目 Hook 另计 3 个。

后续空队列修复在独立业务环境中验证。原生别名数据库持有排他锁、后台轮询已开始时，实际 CLI Hook 仍在两秒内读回已审阅的 “one credit”。同一条笔记先按标题排队、再按永久标识追加，两次写入保持提交顺序，重试后一项只追加一次。

末次代码完备性核对发现 Codex 直连 Hook 未读取已有压缩事件，补齐为 `83dc620`。新消费者实际复现了已索引压缩、JSONL 已追加但监听尚未提交时原文被吞，以及 payload 自选 task/generation 绕过去重的问题。修复后 5 项相关功能检查通过（14.635 秒），覆盖完整 CLI 交付/重复/压缩/异作用域/异会话/未知会话序列、最终 stdout 失败重试、SDK 代际兼容及到期推理后同问题恢复。仅查询现有事件索引并检查已登记来源的状态，不扫描 transcript 正文；未知状态可能多次注入，以保留压缩后的原文可用性。

B08 的五事件样例中，五条独立偏好从旧路径保留 0/5 提升为候选保留 5/5。受控模型替身返回一次，测试账本记录 639 tokens。这个对照验证发布路径保留已返回内容的能力。真实生成模型能从输入中提取多少有效信息，仍需单独测量。

功能的 RED/GREEN 和续做交接记录见 `D:/ContextRail/.context-rail/work/token-quality-resume-receipt-20261130.md`。云配置 `runnable=false`，实际使用本机 Windows。未新增依赖，项目未提供独立 CI、type 或 lint 命令，本轮仅执行相关功能检查。

现场运行记录：新监听器在主机内存紧张时长时间停留于模块加载；同一进程临时恢复普通 CPU、内存和 I/O 调度后，23:41:39 发布资源入口，23:42:05 完成 discovery，23:42:52 完成启动协调。现有计划任务配置、worker 资源限额及业务数据库保留。此操作与用户释放内存同时发生，不能把恢复因果完全归于调度调整。最新实际原文读取和 Hook 未交付结果见 `D:/ContextRail/.context-rail/token-quality-live-evidence.json`；进程调整回执见 `D:/ContextRail/.context-rail/work/token-quality-listener-priority.json`。没有为追加验收修改 Hook 的两秒可选期限。

## 历史阶段记录

以下各节保留此前候选和已启用版本的阶段性结论。文末的保留决定是本轮恢复之前的交接点。

### B03 实施与实际启用

找到的实际入口是原 EngineeringMemoryListener 计划任务的 `engineering_memory_lifecycle_entry.py`。该外部包装脚本通过 `_on_memory_ready` 注入轮询线程，独立于 listener.py 更新。因此单独修改服务源码不会消除扫描。

修复将包装入口收敛为原 listener 的同进程执行，保留固定 listener 路径约束和原命令参数。原 ResourceBroker 仍管理自己创建的 worker，空闲回收会避开前台请求与执行锁；未增加第二个资源管理器。

TDD：受控 listener 完成实际队列任务的同时，旧包装入口触发了另一个应用的资源回收，1 项预期 RED；修复后工作结果、参数传递、无额外回收和错误目标拒绝两项通过。这里的外部资源效果由测试适配器记录，不是对真实其他应用执行 EmptyWorkingSet。

2026-11-30 11:15–11:16（Asia/Shanghai），通过既有 quiesce 协议等待 listener 字节锁，备份并替换唯一包装文件，再启动原计划任务。部署回执：`D:/ContextRail/.context-rail/b03-deployment.json`。回退备份：`C:/Users/wblxr/.codex/services/engineering-memory/backups/b03-listener-entry-20261130T031539Z`（原入口与计划任务 XML）。未运行旧全量安装器。

日志观察到旧 listener 11:15:57 停止、新 listener 11:16:01 开始，原 memory discovery 11:16:17 完成。随后通过既有 Basic Memory 工具读取了新保存的范围恢复结论，原文及证据完整；对应写入回执 `52329a9fae1b4df7a1066b0fe78498eb` 为 saved。该记录验证真实业务读写接续，不以启动探针替代功能验证。

尚未测得此修复对整体任务 P95/CPU/RSS 的因果收益；不能把去掉 8 秒超时路径直接宣称为任务提速 8 秒。B01、B02、B04 仍未完成。

### B01 共享计费能力合并

仓库保留 Otari operation_id 幂等与供应商费用；安装版保留 listener owner、额度释放、后台等待期限和实际/不确定/预留用量。两组能力现已汇合到同一个 `model_synthesis.py`，沿用原 SQLite 数据库与预算所有者。保留 positional usage 调用和安装版 owner 关键字，不另建模型服务。

确认未推理的失败释放调用次数和预留 token；传输结果不明确时继续记账。缺失任一用量字段不补零，完整零用量则明确结算为零；完整回执可修正不确定用量，包括旧安装版 settled/actual=NULL 记录。已完成操作重放不另预留；确定拒绝后的新尝试保留旧尝试记录。旧账本没有实际用量证据的记录继续计为未知，不能伪造实际 token。

TDD：初始 9 个行为场景 RED，合并后通过；补充旧安装版未知结算的回执恢复场景 RED→GREEN，合计 10 个新场景通过。检查了 9 个受影响的共享预算/Otari 消费者场景，其中未知用量的旧测试固定要求 12,000 预留，与安装版的完整请求保守预留不一致；更新为保留预留下限、未知用量和未知费用后通过。测试使用本机 SQLite 与受控 HTTP 供应商适配器，不是付费线上推理证据。

完整请求估算沿用安装版 UTF-8 bytes 加输入/输出余量；该数值仅用于保守准入，不是供应商 tokenizer 实测。尚未接入新成本汇总口径，也未将此模块覆盖到安装服务。B01 的其他模块、B02/B04 与完整任务收益仍待完成。没有新增依赖；未找到独立 build/type/lint CI，未执行全量套件或被禁止的探针。

### B01 保留安装版知识治理

来源映射 `D:/ContextRail/.context-rail/bridge-source-map.json` 比较了候选仓库、安装 app 和 Rail integration 的源码。发现 Rail integration 虽有 adaptive retrieval、关系与时间查询，却没有安装版的 source-bound admission；不能把整个较长文件视为能力超集。当前先采用 2026-11-30 安装版的 `memory_runtime.py` / `memory_integration.py` 及其 8 个支持模块，再按行为单独移植优化。MIT sanitizer 的完整许可与专属来源说明一并保留。

6 个新增消费者场景全部经历 RED→GREEN：前置元数据不能自行准入、审阅仅绑定原文版本与 scope、未知 scope 不成为 global、过期资料只作历史、明确冲突不能选出当前赢家、MCP 文本/结构化结果保留相同日期。合并使用原 SQLite admission_reviews、原 Markdown 和原资源客户端，没有新服务或模型所有者。

13 个受影响的 Otari 引用、恢复、预算和 MCP/Hook 消费者通过。旧测试资料原先仅写 Markdown，未附当前知识审阅，因此出现无证据分支和空结果；测试资料现经真实 admission.review 明确审阅后验证原业务结果。没有放宽生产准入以迎合旧测试。安装服务原文与进程本阶段未改。

待办依赖：先把安装版 listener 的写入后准入/派生时序、资源路由与原生来源接入同一候选，再移植 Rail adaptive 检索。该 B01 阶段的 query_revision 仍会枚举来源和治理状态；下述 B02 候选已替换这一实现，实际服务接线仍待完成。

### B04 / B07 Hook 交付与提前去重（候选源码）

新增 `hook_delivery.py`，在同一个 SQLite 中记录 session、cwd scope、task、context generation、query、来源 revision 与输出预算。已确认交付的同一请求在 recall 前返回空输出；新问题召回出同一批已交付正文时也不再注入。任务、代际或来源修订变化允许重新准备；缺失 cwd 时不做无作用域自动召回。

准备结果只标为 prepared。`memory_cli.py` 输出 JSON 并成功 flush 后才确认 flushed；断流、召回失败与准备后重试不会永久屏蔽证据，也不把 flushed 宣称为模型理解。兼容 `hook_context` 只负责准备，真实输出所有者使用 prepare/acknowledge。既有 checkpoint 生命周期清理同时覆盖新派生交付表，没有新监听器或独立缓存服务。

可选历史上下文最多 4 条、3 KiB UTF-8，保留完整标题/引用，按合法字符截断 excerpt。TDD 初始 6 场景中 5 RED；另复现新问题重复正文和极小剩余空间下省略号越界，分别修复。当前 11 场景通过，含真实 CLI 连续交付、stdout 断流重试、版本更新、任务/代际隔离、缺失 scope 与字节边界；9 个受影响治理、跨项目 Hook 和历史隔离场景通过。

这里仅证明重复请求从两次 recall 降为一次，以及输出/状态边界。此阶段的 `query_revision` 仍扫描来源，首次准备还会重查版本；当时尚未证明整体提速或 token 降幅。B05 的 2 秒总期限、原生压缩事件到 generation 的接线、按具体证据版本的细粒度复用和安装服务启用仍未完成。候选 RemoteRuntime 已增加 query_revision 调用，完整 MCP 资源入口合并仍属 B01。

### B02 增量目录与词法检索（候选源码）

`note_catalog.py` 复用原 SQLite 状态库，保留 Markdown 和来源审阅的权威。源事件更新解析结果和 FTS 待处理路径；准入与 scope alias 的数据库事务同时递增修订。热修订只读取一行；首次扫描、准入/来源变化后的治理重算及时间边界处理仍需要实际工作。`catalog_events=True` 只用于由现有监听器提供事件的运行时；默认直接调用继续核对文件系统，启动及显式 reconciliation 会重读原文。

FTS5 同时保存历史正文与已审阅投影，沿用现有 NFKC、中文双字和同义词处理；保留 `._-` 标识符。scope、准入、时间与元数据先于候选排序/分页生效，Boolean 字面查询保留原行为。以笔记 rowid 定位更新，避免单篇变化再次扫描全文表。依据是 [SQLite FTS5 §4.3.1](https://www.sqlite.org/fts5.html#unicode61_tokenizer)，没有增加依赖、模型调用或后台所有者。

治理结果最多缓存 4 个筛选视图、8 MiB；原始解析缓存 16 MiB。修订变化立即失效，实际共享对象只计量一次，过大的结果不会驱逐已有可用的小缓存。时间失效使用下一次明确的 valid/review 边界，跨越边界会更新修订并撤下当前知识。

输出前重读所有被引用的原文，包括重复证据的每个来源；文件统计只作发现提示。实测复现 Windows 上等长修改并恢复 mtime 后仍命中旧审阅的问题，现以原文版本重新绑定，未审阅替换只可作为历史。知识页、prepared Hook 重放也核对来源绑定。不断变化的来源最多重取一次，然后弃答；返回对象不能修改后续缓存的引用。已有事件在派生数据库重建后仍保护同一业务身份，完全相同的 retain 重试不再次变更来源版本。

新增 20 项目录行为覆盖，关键失败经过 RED→GREEN；6 项索引检索契约在优化前后通过，另有 25 项受影响的 Hook、治理与 Otari 功能通过，总计 51 项。覆盖审批撤回、时效、跨连接更新、重启、原文修改、目录外事件拒绝、重复证据删除、知识页和交付缓存、非法查询提前拒绝。未运行探针、全量套件或哈希比较；仓库未提供独立 build/type/lint CI。

固定本地语料 1,004 篇、4 种有预期来源的查询，各 12 次热读。基线从已提交 `bdb8d8f` 导出，候选使用事件模式，同一无模型评估脚本执行；原始与候选均无这四种检索结果失败。

| 测量 | bdb8d8f | B02 候选 |
| --- | ---: | ---: |
| 词法召回 P95 | 1,321.8678 ms | 3.8984 ms |
| 修订查询 P95 | 2,351.1753 ms | 0.0864 ms |
| 修订响应 UTF-8 字节 | 172,650 | 188 |

数据与边界见 [评估记录](b02-catalog-evaluation.json)，脚本为 `tests/evaluate_catalog.py`，可用 `--app-root` 指向导出的基线 app。中间版本的 326 ms→182 ms→3 ms 只用于定位，不作为原始基线。字节不是供应商 token；此处未测模型效果、CPU/RSS、真实完整任务或安装服务的收益。

下一步由 B01 接入安装版 listener 的原有 watchdog，处理创建/移动/删除及漏事件的 reconciliation；资源 MCP allowlist 和 `source_bindings`/`validate_sources` 已在下述阶段接入候选。随后移植 adaptive 检索与 B05 总期限。不能在事件尚未接线时给服务开启 `catalog_events=True`。关系治理目前按修订失效后重算，逐关系局部更新仍待实现；B02、B04 和总体验收继续保持未完成。

### B01 原生治理与共享 MCP 资源入口（候选源码）

合并安装服务的 `native_lifecycle.py`、`project_identity.py` 和既有资源所有者六个模块：`resource_broker.py`、`resource_worker.py`、`resource_limits.py`、`shared_inference.py`、`native_memory.py`、`deferred_writes.py`。没有引入第二个默认监听器、数据库或模型所有者。公开 stdio 入口现调用轻量 `resource_client`，`mcp_proxy` 由受限 worker 使用；原生子进程复用本地数值推理及 Windows Job Object 预算。

共享 RPC 只允许已有业务操作及 `query_revision`、`source_bindings`、`validate_sources`，拒绝 `close` 等私有方法。旧工具名转换成当前 Basic Memory 1.0.0 的原生入口，保留原生 Boolean 查询；来源资格在客户端分页前过滤。来自索引的正文不作为当前知识权威，返回内容重新绑定实际审阅原文。

新增并修复的具体问题：

- 私有原生子进程误进入已安装 SDK 的延期队列，写入只返回 queued。恢复原有 `ENGINEERING_MEMORY_NATIVE_RAW=1` 私有子进程契约，公开入口仍由原 ResourceBroker 持久化写入。
- 项目 A 与项目 B 的同名相对路径不能互相继承正文或审批；混合库检索优先尊重原生响应的明确 bank 身份，去重包含 bank。
- 原生响应到达前发生正文替换、scope alias 改向、重新审阅时，旧检索资格必须复核。旧原生正文不能继承新版审批。
- 明确读取保留完整原文，但切片、旧版本及只审阅了部分片段的原文不能整体标为当前知识；自动查询只返回已审阅片段。
- 原生 registry 跟随 `BASIC_MEMORY_CONFIG_DIR` / `XDG_CONFIG_HOME`，隔离配置中的 external project ID 不再绕过治理。

16 项 MCP 治理场景、1 项真实原生 stdio 读写/召回、1 项公开 stdio 到既有 owner 的召回、3 项真实 Windows ResourceBroker 业务场景及 23 项受影响功能验证，合计 44 项不同场景通过。治理与入口错误先复现失败断言，再修复。旧历史上下文测试的“当前”行原先没有真实来源；现加入原文和真实 admission，并额外验证未知来源被排除，没有放宽生产准入。

资源所有者的两项业务契约先在安装版基线上通过，再在候选中通过：queued 不等于 saved，明确审阅前不进入当前召回；相同传输身份只产生一个写入，原生保存成功后丢失回执可通过原文读回确认，attempts 保持 1。另用本机已有多语 MiniLM / BGE 权重执行增强与原生 hybrid 查询，两条路径均找到退款幂等来源，排除其他 scope。配置、笔记和状态库位于临时目录；没有付费供应商调用。这些结果不构成完整任务 token、模型通用质量、CPU/RSS 或 P95 收益证明。

`requirements.txt` 依据实际验收环境更新 Basic Memory 1.0.0、NumPy 2.5.4、tokenizers 0.23.3、MCP 2.3.0；其余已记录依赖沿用。未在全新环境安装依赖。没有运行全量旧套件、烟雾/导入/启动/存在性/哈希/措辞探针；仓库没有独立 build/type/lint CI。

本阶段仍是本地候选。实际安装 listener、SDK adapter_reconcile、持久批次判断、目录事件和部署脚本尚未合并，不能用旧全量安装器交付本候选。B01 保持未完成。下一步先合并这些既有所有者路径，保留 Otari operation_id、未知用量及延期重试语义，再接 B02 原 watchdog；安装前要保留来源审批、延期写入与现有资源限额。

### B01/B08 listener 来源收敛与冻结批次（后续候选进度）

合并安装版的来源身份、原生事件流、分代文件游标、历史投影排除、捕获规则、延期交付、取消、知识复核与 SDK adapter 源码。原 JSONL listener、SQLite 和 ResourceBroker 继续拥有各自的队列与资源；没有新默认服务。明确的窄范围语言偏好直接按原文准入，其他可复用信号进入语义判断。不同 workspace 的同一会话/turn 不再互相吞掉事件，自动注入的历史不再触发下一轮学习。

新增 `capture_batches.py` 在原数据库冻结事件成员、来源快照、检索证据、模型路由、schema、指令和 operation_id。Codex 默认模型在冻结时解析，Otari 路由按允许字段保存，环境密钥仍由现有网关读取。已返回结果先持久化再保存知识；本地保存中断只恢复结果发布，不再次推理。明确未发送/拒绝释放预留；传输不明或进程在发送后退出进入 reconciliation_required，不依赖幂等请求头自动重发。

批次保留每个事件的独立原文/作用域，跨事件错配引文被拒绝。已取消成员不复活；全体成员在发送前取消则不调用模型。已返回结果的发布不受新模型工作的额度阻塞。无效输出进入 needs_review，已报告的实际用量保留；未知用量仍是未知。真实共享 worker 验证发现网关拒绝状态原来在 RPC 中丢失，现由受控 judge 错误信封保留派发状态、供应商元数据与用量，账本可正确释放并重试原操作。

运行中的 listener 可通过现有命令入口接收人工核对后的供应商回执。`batch-status --home <service-home>` 返回批次/成员/回执状态；`batch-reconcile --home <service-home> --input <receipt.json>` 接收最多 1 MiB JSON，字段为 `batch_id`、`operation_id`、`result`、`usage`、`evidence`。必须来自对应原操作，结果与保留原文/schema 一致；冲突结果或已有实际用量冲突被拒绝。命令仅持久化 pending 回执，原 listener 在下一处理轮应用；重复回执返回同一记录，applied 不等于原生索引已验证。没有供应商回执时保持待核对，不自行填入零用量或重新生成答案。

本阶段 37 项不同业务场景通过：4 项来源收敛、14 项批次/恢复、1 项真实 Windows ResourceBroker→worker→本地 HTTP 网关、1 项历史补录、7 项网关与 10 项共享预算。旧 listener 的语言偏好额外调用、历史再次学习及跨项目事件丢失先复现失败；批次的重试/结果恢复、取消、异常输出、RPC 拒绝状态、额度阻塞与默认模型漂移也经过 RED→GREEN。最后修复 HTTP 拒绝响应未及时关闭的资源泄漏，实际 HTTP 场景先失败、修复后通过。没有付费模型调用。

本轮主要命令为 `python -X utf8 -m unittest -q test_listener_batches test_listener_convergence test_batch_resource test_history_report test_otari_gateway test_budget_convergence`（cwd 为 tests，使用本机 Basic Memory Python）；资源关闭修复后只重跑受影响的 7 项网关、1 项 HTTP 冻结重试与 1 项真实 worker 场景。没有运行探针或全量旧套件。`git diff --check` 是改动审阅，不作为业务验收。`THIRD_PARTY_NOTICES.md` 补齐 context-mode 固定版本的 ELv2 和 ai-memory MIT 来源；没有把 source-available 文件改标为宽松开源。

这里验证的是队列/原文/费用边界，不是整体 token 降幅、真实模型提取质量或 P95 收益。批次仍沿用最多 8 个事件、约 8,000 输入字符、全批最多 3 条笔记的已有契约；需要在 B08 多事件质量评估中验证遗漏率，再决定分批/输出预算，不能把较少输出直接当作质量提升。SDK adapter 的实际宿主改写、原生索引完成、B02 watchdog 接线、受控部署和完整任务对照尚未在本阶段完成；保持 B01/B02/B08 未勾选，下一步接原 watcher 的笔记变更与漏事件恢复，再进行隔离的 listener→owner→原生索引完整业务验收。

继续应用 A2AB 基线 v1.0 的“工程解决方案”“验收办法”：A2AB-03《上下文归属与跨租户隔离》在批次成员/原文校验执行，A2AB-06《并发状态版本与审批绑定》在冻结快照、持久结果和回执冲突拒绝执行，A2AB-10《委派环路检测与全链预算》沿用统一调用账本，A2AB-11《中断任务租约与有界资源回收》覆盖取消、进程中断与 HTTP 响应关闭。其余既有 11 项评估仍适用；未新增远程委派协议，不能据此宣称通用安全证明。

### B02 既有 watcher 接线及 Windows 原生发布修复

2026-11-30：原 listener 的同一个 watchdog Observer 现同时覆盖去重后的 transcript/vault 根目录。创建、修改、移动、删除通知写入原 SQLite 的有界路径队列；目录事件或超过上限转为一次完整 reconciliation。通知应用与确认在同一事务中完成，前台 reader 可在 listener 处理较长任务时消费通知。启动、离线恢复和漏事件继续从原文恢复；选中来源仍在返回前核对实际版本。

仅有活动 watcher 的 listener 显式给所属 worker 开启事件模式。直接 ResourceBroker 会去掉父进程继承的事件标志，避免没有监听器的进程永久漏掉新文件。未增加 observer、服务或模型所有者。定期治理复用同一个无模型目录运行时。

真实 Windows watcher 的 5 个场景覆盖单文件变化、目录移入/移出、离线恢复、listener 忙时队列溢出及漏事件恢复。创建/目录移动/繁忙通知三项先复现旧代码失败，再通过；20 项受影响目录行为也通过。真实 Service→ResourceBroker→worker 验证新来源、修改后撤下旧审批、重新审阅、删除和 scope 隔离；独立无 watcher owner 的继承标志用例先失败、修复后通过。

完整 Codex JSONL→自动笔记→原生 Basic Memory 索引→按项目召回场景额外发现 Windows 发布缺陷：带冒号的 `source-event-v1:` ID 被直接截取为文件名，形成 NTFS alternate data stream；写入成功但普通 Markdown 枚举和原生索引无法找到。截断后还只保留很短的事件区分部分，两个不同完整身份会冲突。

`capture_publication.py` 对 namespaced ID 从完整身份生成安全稳定的普通文件名，原始 ID 仍保留在元数据。旧 plain SHA-256 ID 的文件名兼容保留。旧 `awaiting_index` / `verification_failed` 发布只有在所属路径、完整保留响应、当前准入策略和原文均一致时才能恢复；新原文再次准入并等待真实索引读回，保留旧文件和恢复审计，不重新调用模型。两个发布消费者先失败后通过：不同完整事件原文可独立发现；旧流发布恢复后成为 saved 且原文不丢失。

最终 6 项来源收敛/发布行为和 1 项完整原生流通过（21.716s）；15 项受影响批次与实际 worker 网关行为通过（13.730s）。完整原生流确认原始引文与 source_event 可读、跨项目召回为空、模型计费次数为零。未运行全量旧套件或浅层探针。宿主 SDK 自动改写只在隔离用例的明确边界替换为无操作；不能据此宣称实际宿主安装已验证。

同一隔离实际 listener/owner/worker、1,004 篇固定语料、4 个预期查询、每项 12 次热读的对照如下。基线 app 从 `1ebb7369fc3bedda7926475e706d56f6d31afa8b` 导出，候选为此阶段 watcher 接线；两边检索场景均无失败。

| 实际 RPC 测量 | 基线 | watcher 候选 |
| --- | ---: | ---: |
| 热词法召回 P95 | 300.5971 ms | 30.0132 ms |
| 热修订查询 P95 | 308.7675 ms | 20.1209 ms |
| 修订响应 UTF-8 bytes | 188 | 188 |

脚本 `tests/evaluate_watched_catalog.py`，记录 [b02-watched-catalog-evaluation.json](b02-watched-catalog-evaluation.json)。这是固定语料的本地 RPC 证据，不包含整体任务 token、模型提取质量、CPU/RSS 或整体任务 P95。本候选尚未覆盖实际安装服务。B01/B02/B04/B08 继续保留未完成，下一步处理 SDK/安装入口收敛，随后推进剩余检索、Hook 和接续能力。

实现进度口径：不计整体 token/延迟收益验收，两个项目共 16 个主项，完成 4 个、尚未闭环 12 个（Rail 5、Bridge 7）。未闭环项含已完成的子能力，不能把 12/16 解释为剩余代码量或工时比例；本次状态询问未取消原计划的最终收益验收。

### B01 SDK 归属、运行时升级与旧任务迁移

SDK 适配桥现绑定安装时选择的 service home，并继续支持明确的 `ENGINEERING_MEMORY_HOME` 覆盖。listener 自己的 home 同时拥有索引确认，不要求配置文件重复声明该路径。SDK 参数契约每次 reconciliation 都重新判定；旧 `@governed` 标记不能绕过已改变的原生参数约束。

真实 Basic Memory 1.0.0 SDK 的隔离副本已完成写入→原 owner 保存→原生读取→审阅后限定 scope 搜索；没有改写真实用户包。初始发现 SDK 写入进入默认服务的另一个队列，及旧 decorator 放行不兼容的历史查询，两项均先 RED 后 GREEN。另一个来源消费者先复现自定义 home 把索引确认发给无关 owner，修复后成为 saved，未调用模型。

`install.py` 默认走新的 `runtime_deployment.py`：在原 listener OS 锁下整目录切换 app，按回执保留原版本；兼容 SDK 和 stdio 入口使用同一可恢复备份。不重置模型/资源/用户配置，不复制旧 SQLite 覆盖现有业务库，不重写原计划任务 action/B03 包装入口，也不作全量向量重建。可选择已验证的兼容 fallback source。自定义已停服务仍必须取得真实锁，且不会接触全局 SDK/计划任务。

运行时消费者覆盖新普通文件发布、原有配置与排队工作、升级后的新审阅/新写入经代码回退仍可用、活跃 writer 拒绝、旧回执拒绝、SDK 回退回执丢失后续接，以及旧安装模式不能忽略显式的其他目标。初始新入口不接受升级请求；后续真实失败注入发现部分回退仍会重启服务，及旧模式静默操作默认服务，两者先 RED 后 GREEN。当前 6 项部署消费者通过。这里的 scheduled-task 操作在失败注入案例中由记录副作用的宿主适配器代替，尚不构成本机实际安装结果。

SDK/部署/来源/原生/批次共有 32 项不同场景先通过：组合执行时 Git 临时环境字段不完整导致部署 fixture 的本地基线导出失败；修正仅该只读导出的环境后，6 项部署场景单独通过，其余 26 项已通过，没有把 setup 错误记为业务 RED。随后真实库只读核对发现一条旧 retry：超时、无保存响应、没有新协议的冻结凭据。新增两项迁移消费者复现旧重试被加入新付费批次、已有旧响应仍重新分类的问题。

迁移由原串行 listener 一次执行，保留逐条旧状态审计。有保存响应的旧任务进入本地发布；无法确认旧派发结果的旧 retry/processing/failed 保留原文、尝试次数和原费用，进入 `reconciliation_required`。确认未推理的显式证据沿用现有判断；新事件正常合批，旧未知调用不会自动重派。`batch-status` 现同时列出 legacy 审计，缺少原操作凭据时不伪造批次 ID、用量或回执。两项新增迁移与受影响来源/批次/实际 worker 合计 24 项通过（18.005s）；本阶段不同场景总数为 34，重复执行不重复计数。

以上仍是本机候选源码与隔离业务证据；实际升级及真实任务收益另行记录。继续沿用 A2AB v1.0 的适用方案：03《上下文归属与跨租户隔离》在 SDK/索引确认 owner 处执行，06《并发状态版本与审批绑定》在回退代际、SDK 后续修改和旧结果绑定处执行，10《委派环路检测与全链预算》保留旧未知费用，11《中断任务租约与有界资源回收》通过既有字节锁和中断恢复状态执行。其余既有评估未变。

### B01/B02 实际启用（2026-11-30 后续）

在本机执行已提交候选 `e5b3ec89baf15fc97d44ad5da4b8952f40b0b815` 的运行时升级。原 listener 字节锁负责停写；既有 Windows 计划任务重新启动，action 和 B03 包装入口保留。回执：`C:/Users/wblxr/.codex/services/engineering-memory/backups/runtime-20261130T124239Z-5ad0b18c/receipt.json`。兼容回退来源为已验证 `ff464b8cd3e9cc580553f9b32789f725d64c9eaa`，导出目录 `D:/ContextRail/.context-rail/bridge-releases/ff464b8-20261130T124134Z`；原安装 app 也保留于本次备份，不以旧 SQLite 覆盖新业务数据。

启用后经当前聊天 MCP 及实际已安装 SDK 的 `bm_read` 分别读回既有“Windows 自动捕获须使用可索引普通文件并保留恢复原文”，正文和 reference 治理状态完整。这里完成的是实际原文消费，没有用启动或导入探针替代。

启用后新增的 SDK 归属工程结论通过当前 MCP 写入，`write_id=2d4a6f0d501c42a3bb596565a352e7b3` 已确认 saved（attempts=1），随后按实际 permalink 读回完整正文及 reference 治理状态。这补齐了新运行时的真实持久写入→原生保存→原文消费链路，未将保存状态当成当前知识准入。

真实队列的 `source-event-v1:a406e3e8d5f75e91974b346febe49381` 已经由旧发布修复进入 saved，当前无 awaiting_index / verification_failed 记录。旧超时事件 `source-event-v1:e950064d8ead55498688a40768638b38` 的迁移审计保留 prior_state=retry、prior_attempts=1，当前 reconciliation_required，未进入新冻结批次。缺少原操作回执时继续保留不确定性，不自动重新推理。

本阶段完整原生捕获流在最终迁移代码上再次通过（26.572s）。运行时启用不等于全部计划完成：B01 的 Rail adaptive 能力收敛、B02 的关系局部更新、B04/B05/B06/B07/B08 的剩余功能及整体任务收益目标继续推进。现场记录见根 workspace `.context-rail/b01-runtime-live-evidence.json`。

### B01/B04 adaptive 检索与跨修订交付（后续候选）

从 Rail `132f74b5` 的 `integrations/engineering_memory/memory_runtime.py` 复用 lexical-first/adaptive 方法，保留本项目增量 FTS、审阅片段、scope、事实投影和返回前的来源校验。精确路径/错误码、充分字面命中及空作用域不执行模型；不足时复用当前字面候选并有限补充，最多 16 条笔记、64 个片段、每笔记 6 个片段、8 条重排。新语义证据未进入返回页或模型失败时保留字面结果。局部前缀不会污染完整向量缓存；不足覆盖通过 routing 明确返回。

原 Hook 已改用此路线；超过 1,024 字符的提示保留完整 text 检索。公共 `memory_recall` 的 schema 开放 adaptive 与 allow_semantic，保持旧模式默认行为。移植没有覆盖 Bridge 的治理、数据归属或当前来源索引，也没有新模型或守护程序。模型阶段 6 秒只是软检查；B05 的 2 秒总期限、正在执行的推理取消与锁缩减仍未完成。

额外修复两类实际复现的问题：检索策略更新后，旧 prepared Hook 不能直接复用，所以检索修订包含新策略版本；不相关项目改变目录修订时，相同任务/代际中同一来源版本的已交付正文不重复注入。旧完整交付凭据保留在原表中，新尝试使用新 receipt；仅有相同显示文本而来源版本不同仍会重新交付。这里只控制完整候选重复，部分重叠内容的 delta 属于 B07。

功能证据：首批 9 个 adaptive 消费者场景先失败再通过；公共工具参数被 schema 拒绝、升级后误用旧候选、无关目录变化造成重复注入均各自先复现再修复。70 项组合执行中 69 项通过，原生 stdio 场景的隔离 fixture 缺少所选服务 app，被新 SDK 归属绑定拒绝；在临时目录复制候选 app 后，该完整原生保存/审阅/公共召回/原文读取场景通过（10.026s）。真实受限 worker 使用本机已有 MiniLM/BGE，完成精确查询跳过模型、中文问题召回英文退款证据、原 hybrid 与原生 hybrid 路径（12.359s），排除其他 scope。Hook 后续 14 项受影响功能通过（2.395s）；重复执行不重复计数，本阶段共 72 个不同功能测试已通过。

执行使用已安装 Basic Memory Python，测试位于临时 vault/队列，实际模型只读取已选本地权重；没有付费模型调用。未运行全量旧套件或被禁止的浅层探针；无独立 build/type/lint CI。整体 token、任务 P95 和真实多事件提取质量尚未验收。实际运行时启用和两个客户端配置的 Hook 消费证据另行追加后才关闭 B01/B04。

继续应用 A2AB v1.0 的 A2AB-03《上下文归属与跨租户隔离》、A2AB-06《并发状态版本与审批绑定》、A2AB-10《委派环路检测与全链预算》和 A2AB-11《中断任务租约与有界资源回收》的“工程解决方案”“验收办法”：执行点分别为模型前已审阅 scope/片段筛选、选中原文复核与策略修订、显式候选/片段预算、既有 ResourceBroker。实际模型不能被软检查立即中断是已保留的 B05 差项；其余既有 11 项评估继续适用。

### 历史部署与当时的保留决定（2026-11-30）

运行中的 Bridge 已升级至 `148845ff2de50f8bc8051076e40f88ffa5385a18`。当前指针：`C:/Users/wblxr/.codex/services/engineering-memory/runtime-deployment.json`；启用回执：`backups/runtime-20261130T131329Z-c0bc33c5/receipt.json`（相对该 service home）。兼容回退代码为 `e5b3ec89baf15fc97d44ad5da4b8952f40b0b815`，保留源位于 `D:/ContextRail/.context-rail/bridge-releases/e5b3ec8-20261130T131250Z`。既有 listener、队列、模型、资源配置和业务数据库继续使用。

实际 owner 的 adaptive 查询读到已审阅的 ContextRail 项目偏好，路由 lexical_sufficient，model_attempted=false；按 Codex 已配置的 Hook 命令实际调用，首轮返回该原文，第二轮返回空对象，完成重复抑制。证据：`D:/ContextRail/.context-rail/b04-live-evidence.json`。这是配置命令的业务消费证据，未将其称为 GUI 事件端到端验收。

Claude 全局配置没有独立 Bridge Hook；本项目已有 Rail 的 UserPromptSubmit 等 Hook。继续使用这一归属，不因缺少直接 Hook 增加第二份注入。该路径的 Bridge 检索/去重衔接保留在 B04，不是已观测到的普通读写故障。B01 的版本收敛与 B04 的客户端集成分开计数，前文阶段性的“两个客户端完成才关闭 B01”条件由此更新。

当时用户决定保留已验证改善，剩余优化以后继续。该交接点记录 Bridge 六组（B02/B04/B05/B06/B07/B08）和 Rail 五组，共 11 组，按组计数。随后恢复实施的结果见本文开头；完整收益指标和真实模型提取质量仍待测。
