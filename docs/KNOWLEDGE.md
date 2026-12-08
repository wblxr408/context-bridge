# 组织规则的案例、来源与支持关系

## 把一次真实运行连到规则版本

在“提案与依据”登记选定轨迹中的原文，再提交带该依据和适用、范围外案例的草案。作者在发布前可将 WikiTrace 编译记录与一项依据绑定。若已有作者工具生成的 corpus，在持有成员凭据的本机调用：

```powershell
python app/memory_cli.py org --db rules.sqlite import-wikitrace --corpus D:/runs/trial-01 --step step-0004 --line 12 --rule R --version 1 --evidence original
```

该命令读取 `compilation/compilations.jsonl` 和同一步的 `raw/step-0004/solver.full.jsonl`。行号从 1 开始。其他 JSONL 轨迹可指定 `--raw-file`。选定行的某个文本值须包含该依据的已登记原文。单条 JSONL 记录上限为 1 MiB，Bridge 原文上限为 16,000 字符。成员可登记相关原文片段。绑定保存成功或失败、总结、经验、适用条件和相对行位置。引用同一步只表示经验来自该运行，成员仍需判断它是否支持条款。工作台也可粘贴编译记录手动关联；这种方式显示“成员关联”。

选择“查看规则原文、依赖与维护建议”，填写规则版本和能保留的依据条数。报告列出使用该版的直接及间接成果、复核记录、每种策略保留的依据与遗漏的案例。缺少使用记录时，空列表仅表示尚无登记。维护策略比较不提交或发布规则。

若已用 MemEvolve 的 `PhaseAnalyzer.run_analysis` 分析任务，把返回 JSON 作为项目原文登记。假设该来源名为 `analysis-1`，任务 `trial-1` 的人工归因指向草案证据 `waiver`，在“分析原文”填写 `{"source":"analysis-1","mapping":{"trial-1":"waiver"}}`。可另传 `[{"id":"new-waiver","evidence":"waiver"}]` 作为评估案例。系统根据已判断错误的任务生成维护方案，并在同一组评估案例上比较。指标衡量证据覆盖；案例独立性和归因质量由提交成员负责。

WikiTrace 采用作者的编译与轨迹格式，MemEvolve 采用作者的分析结果格式及候选评估方法。原论文和固定源码见[变更设计](../openspec/changes/paper-evidence-maintenance/design.md)。

这个工作区回答两件事。审核人能看见一项规则为何以当前措辞发布，成果负责人能看见一项依据变化后，自己的结果还有哪些支持。打开工作台的“提案与依据”页签，填写已获授权的项目范围，先用“查阅项目现有记录”查看当前提案、异议、来源冲突、决策和成果支持关系。未被授予此项目访问权的成员不能读取；受托代理不能行使这些成员审议操作。

## 从原始记录到正式条款

1. 录入原文时给它一个项目内标识及带时区的事实时间。正文和时间固定，相同内容重送不会重复生成冲突；修改原文须用新标识。系统自己记载录入时间。
2. 提案引用登记的原文和原句，可同时保存支持与反对证据。提案必须至少有一个适用案例及一个范围外案例，每个案例保存预期判定和证据指针。规则文字、案例、证据和策略封存在同一版本。正常项目的新提案均须附包。已有历史按迁移规定保留，无案例的教学演练仅限显式登记的独立演练库和范围。
3. 成员就明确的未发布版本提出异议，需要指回原文。独立审核人写下驳回理由或要求纳入修订。仍有异议或被要求修订的版本不能发布。作者发出带父版本及修订理由的新版，审核人独立发布。项目记录保留两份内容、原始异议、决定人、理由及发布人。
4. 可以在发布前比较旧版和新版对同一批案例的决定，或传入独立留出案例。系统分别列出本应禁止却放行、本应允许却拒绝，以及范围外误放行的例数。没有匹配条款时由冻结策略的默认结果作判定，文字争议可交人审。

## 两份材料看似冲突时

识别器从同一项目两份不可改写的原始材料中提出候选。有三种入口：逐行写明的“字段 = 值”，独立中英文句子中的定量上限或下限，以及同一主体同一行为的明确义务或禁止。例如“采购报销上限为 500 元。”与“采购报销上限为 800 元。”形成一条候选，保留两个原句、各自的元单位和事实时间；“Operators must sign the ledger.”与“Operators must not sign the ledger.”也形成候选。“必须做”与“可以做”能够同时成立，不触发该对立关系。

识别范围是同一主题写法、同一计量维度的显式条款。常见中英货币、人数、时长及百分比可识别。不会换算汇率、跨语言对齐主体、解读隐喻或推断复杂条件逻辑。不同事实时间可能都正确。成员可以只登记原文，不征求机器改写；未识别的分歧仍可通过带原句的人工异议记录。

只有获得项目审核权的审核人可以将候选处置为不同时期、确有矛盾、无冲突或证据不足，并说明理由。若关联本范围的一项现行规则，**组织生效时间取该版本的实际发布事件**。原文中的事实时间、系统录入时间和组织生效时间分别展示。未关联生效规则时最后一项为空。候选自身不改变任何规则。系统记录候选产生至关闭的墙上时间，包括等待，不能据此推算人均劳动时间。

## 读取现有 Graphiti 图的证据

审核人从已获授权的图中取项目的 episode，在工作台选择“绑定”操作。也可调用 `knowledge_graphiti_bind`，传 `scope`、已在该范围登记的原文 `source`、以及带 `uuid, group_id, content, valid_at, created_at` 的原始 `episode`。只有项目审核人可以确认这项绑定。首次绑定确定本团队内此项目的图分组。episode 的完整正文和事实时间须和登记记录相同。旧绑定不能被覆盖。

使用方可在既有 Graphiti 服务上调用 [POST /search 和 GET /episodes/{group_id}](https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/server/graph_service/routers/retrieve.py#L15-L37)，搜索请求显式指定 `group_ids`。将上游返回的 [SearchResults](https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/server/graph_service/dto/retrieve.py#L14-L31) 置于 `knowledge_graphiti_read` 的 `response`，附上 `scope` 和逐条核实的 `citations`。每项引证给出 `edge`、`episode` 两个 UUID 及原件中的完整条款 `quote`。也可将已序列化的 EntityEdge 放进同一 `facts` 数组。上游搜索响应的 FactResult 不含分组字段，因此服务会逐个检查每个 episode 的授权绑定；EntityEdge 若带分组也必须匹配。

图边只参与定位。图的生效起点须与当地原件相符，缺原件、缺证据、有效时间未知或倒置时拒收。上游的生成、失效与过期时间按字段保留；这些是图自己的时间记录。两份不同原件、两条不同边、原件中确实出现的相斥条款三者齐全，才在返回的 `candidate_ids` 中列出已有来源候选。已识别的本地原文冲突可先独立出现。每次图结果只附加来源。空结果及同一批重放不产生新观测。审核人仍须亲自处置候选。项目侧无 Graphiti 凭据、写图客户端或自动发布动作。

[官方响应类型复演](research/replay-graphiti-response.py)使用固定提交中的 `server/graph_service/dto/{retrieve,common}.py` 与 `graphiti_core/utils/datetime_utils.py` 及 Pydantic 2。保持相对路径存放这三个上游文件后可运行 `python docs/research/replay-graphiti-response.py --upstream <本地目录> --out <新回执.json>`。[去口令回执](research/graphiti-response-trial.json)显示先读一边、再读另一边、最后两边重放的业务结果。该回执使用合成材料，未连接实际在线图服务。

## 固定版本的确定性判定与 OPA

规则策略由有序条件列表和默认结果构成。每条条件是业务属性的精确匹配，首个满足者决定结果。可选择允许、禁止、范围外或需人审。条件可使用 operation、kind、region、channel、clearance、exception、unit、classification、urgency、category；不接受邮箱、姓名等额外字段。业务方应使用枚举值，避免把敏感信息写进自由标签。显式政策只表达已约定的判断，不能由它推断所有自然语言规则。

工作台“导出冻结策略”或 API 的 `knowledge_policy_export` 返回 `rego`、`data` 与入口 `data.bridge.policy.decision`。将前两项分别写为 policy.rego 和 data.json。两者可直接交给 [OPA v1 的 eval 命令](https://www.openpolicyagent.org/docs/cli)，输入包括业务属性 facts 和由调用端分配的 decision_id。这是一组可执行的 Rego 模块和配套数据文件；未生成 OPA 远程分发服务的签名 tar 包。

宿主可将 `BRIDGE_OPA_BINARY` 设为受信任 OPA v1 的绝对路径，选择 engine=opa。路径、外部 Rego 和任意查询均不能由请求指定。服务端先按允许字段验证、产生决定编号、写入临时模块和策略数据，然后以标准输入与固定查询调用本地 OPA 并校验其返回的规则、版本和决定编号。默认 engine=builtin 用同一策略的内置解释器。只有现行规则可给出线上决定；待审版本通过案例比较预览。审计记录保留版本、编号、命中条款、决定、成员、后端和时间，不复制求值时的原始业务属性。本机回执使用[官方 OPA v1.23.0](https://github.com/open-policy-agent/opa/releases/tag/v1.23.0) Windows 可执行程序，权重或二进制未随仓库分发。

## 哪份成果仍有依据

先登记成果和确切版本，再声明支持它的依据。同行的规则版本用“且”连接，表示必须同时满足；每个替代方案单列一行，不同方案用“或”连接。例子：`A@1 + B@1` 是联合依据，下一行单列 `C@1` 意味着 C 是替代依据。在登记时必须指定当前有效的同范围规则，结果所有者或项目审核人可为结果作声明。版本修订使用基础版本控制，保留历次声明。登记同时产生对应的规则使用凭证，因此真实发布或撤回能触发既有复核机制。

每次读取成果状态都会重新核对所引确切版本。不受变化影响的替代路径保持“仍有有效依据”；所有结构化路径均失效时，显示“已失去登记的结构化依据”。在涉及自然语言理解的依据后加问号，如 `A@1?`，该条件需要人工解释。明确失效的联合前提已足以让该组失效；仍有另一条完整替代路径时，整个结果依然有依据。“失去登记支持”并不证明人写的结论错误。成员替其他负责人变更依据时，须同时具有审核人角色与该项目的审核权。新声明完全移除某条规则后，未来该规则变更不再据旧使用为此成果开新工单；已开的工单继续留给负责人处理。历史使用凭证和所有声明版本均保留，重新登记使用会恢复后续追溯。

## 接口与实际证据

所有成员操作使用同一鉴权 HTTP 入口 `POST /api`，继续使用现有的 token/项目授权和独立审批。项目页的表单可办理下列动作。完整输入和输出可从[真实 HTTP 复演程序](research/replay-knowledge.py)及其[去口令回执](research/knowledge-http-trial.json)查看。

| 用户动作 | 接口动作 |
|---|---|
| 登记原文、处置来源候选 | knowledge_sources、knowledge_conflict |
| 绑定获准的图 episode、读入查询结果 | knowledge_graphiti_bind、knowledge_graphiti_read |
| 提案、提出异议、记录独立决定 | knowledge_propose、knowledge_object、knowledge_decide |
| 正式发布或撤回，选择是否追溯 | 原有 publish、withdraw |
| 比较案例判定、导出 Rego、用现行版本作决定 | knowledge_policy_diff、knowledge_policy_export、knowledge_evaluate |
| 声明支持结构、读取某一成果或整个项目的状态 | knowledge_support、knowledge_support_status、knowledge_view |

复演中，两份中文原文自动产生一条带来源和单位的冲突。审核人要求将一个例外纳入提案后，旧版和新版分别在四个案例上产生 1 和 0 次误拒。相同生效版本在内置解释器和真实 OPA 中均允许该例外。随后撤回一条依据，三个成果分别归为仍有支持、失去支持、需要人工解释。它是受控软件工作流，不含真人参与，也不是对政策识别准确率或组织效率的独立评估。

[浏览器复演](research/replay-knowledge-browser.py)从登录页进入“提案与依据”，登记采购原文、提交规则，再展开已保存的原句及两条案例。[Chromium 回执](research/knowledge-browser-trial.json)列出合成成员和页面读回的版本。可选宿主环境变量 `BRIDGE_BROWSER_BINARY` 指向已安装 Chromium 的绝对路径。

[业务用例](../tests/test_org_knowledge.py)还覆盖原句引用、受限项目、异议阻断、兼容义务不误报及原始求值输入不进入日志。A2ABreak v1.0 中 A2AB-03「上下文归属与跨租户隔离」、A2AB-08「结构化授权请求与权限不放大」的“工程解决方案 / 验收办法”对应本模块的逐资源组织范围检查及角色拒绝；代理分权和其他条目沿用[主系统逐项说明](ORGANIZATION.md)。这里给出具体控制，不把这些工程方案视为官方协议修复。
