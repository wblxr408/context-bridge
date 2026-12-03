# Context Bridge 如何把个人经验变成组织规则

第一版值得借用三种成熟做法。Paperclip 把任务交给有身份、职责和上级的执行者，Wagtail 把人的批准绑定到一次具体修订，PROV 把“哪个活动使用了哪项材料、生成了哪个结果”写成可查询的关系。三者组合后，成员乙可以回答“我上周用的是哪一版、今天要复核哪份交付”。团队规模很小时，这些关系用现有 Python 进程和 SQLite 就能表达。

## 一手开源实现比较

检索截至 2026-12-03。分别沿组织工单、知识审核、身份权限、使用溯源、异步流程与协同编辑检索，选取能定位到维护者源码、文档和许可证的 12 项实现。以下代价是接入判断，未安装这些候选做性能或成本实测。许可证链接对应所列仓库；云服务和其他包单独判断。

| 组织需要 | 实现与许可证 | 已核实的机制 | Bridge 的接法与代价 |
|---|---|---|---|
| 有人负责每项工作 | Paperclip · [MIT](https://github.com/paperclipai/paperclip/blob/master/LICENSE) | [组织、授权、工单与 checkout](https://github.com/paperclipai/paperclip/blob/master/docs/start/core-concepts.md)；[审批服务](https://github.com/paperclipai/paperclip/blob/fc09515c7e0fd0fd8245d30055eb92ab23d499b2/server/src/services/approvals.ts)按公司过滤审批，维护决定及评论。 | 优先借用“工单 → 执行者 → 决策人 → 结果”关系。未来已有 Paperclip 的团队可从工单挂规则版本。整套引入会增加 Node 服务、数据库和 Agent 运行管理；上游的工单审批不等同于 Bridge 已记录使用了哪条规则。 |
| 谁能把修订发布给全组 | Wagtail · [BSD-3-Clause](https://github.com/wagtail/wagtail/blob/main/LICENSE) | [WorkflowState、TaskState 和 GroupApprovalTask](https://github.com/wagtail/wagtail/blob/bf14d6cb3fecb54a67d0602a8942f2e044b3c71b/wagtail/models/workflows.py)。[官方配置](https://docs.wagtail.org/en/6.4/reference/settings.html)可要求编辑后对新版本重新审批，该开关在所引用版本默认关闭。 | 提案附原文、基础版本与范围，审批存具体版本；在审核期间被改动时须重新确认。可独立实现这个行为，嵌入 CMS 会增加 Django 模型和另一个发布入口。 |
| 谁维护、谁复核、当前处于哪一步 | OpenMetadata · [Apache-2.0](https://github.com/open-metadata/OpenMetadata/blob/main/LICENSE) | [GlossaryTerm 模型](https://github.com/open-metadata/OpenMetadata/blob/main/openmetadata-spec/src/main/resources/json/schema/entity/data/glossaryTerm.json)分设 owners、reviewers、version 和变更记录。[官方工作流](https://docs.open-metadata.org/v1.12.x/releases/1.9-release)展示术语审核历史和失败环节。 | 借字段和规则详情页，显示负责人、原始证据、版本、审核、替代关系。已有企业目录时可登记相关资产；[全量部署](https://docs.open-metadata.org/v1.12.x/deployment/docker)增加元数据库、搜索服务和运维，暂缓。 |
| 可交换的使用证据 | Python PROV · [MIT](https://github.com/trungdong/prov/blob/main/LICENSE) | [ProvDocument、used、wasGeneratedBy、wasRevisionOf](https://github.com/trungdong/prov/blob/0e0cca76ae1545e62cf4cad03bcd1b51ddceb2c2/src/prov/model/bundle.py)对应 [W3C PROV-O](https://www.w3.org/TR/prov-o/) 的实体、活动、主体与派生关系。 | 规则版本和结果版本均为实体，结果制作是活动，成员/Agent 是主体。先在业务表记录，后按需用 Python 库导出 PROV-JSON；关系不完整时显式标记，不从文字相似度倒推使用。无需图数据库。 |
| 与已有工作流交换运行记录 | OpenLineage · [Apache-2.0](https://github.com/OpenLineage/OpenLineage/blob/main/LICENSE) | [事件模式](https://github.com/OpenLineage/OpenLineage/blob/main/spec/OpenLineage.json)和[对象模型](https://openlineage.io/docs/spec/object-model/)表达 run、job、输入、输出及版本，标准支持自定义 [facet](https://openlineage.io/docs/spec/facets/)。 | 批量执行时将具体规则版本作为输入、交付物作为输出，声明 Bridge 自定义字段的命名空间。适合连接已有流水线；多输入多输出时要有明确的逐结果关系，不能盲目把所有输入连到所有输出。接收器与重试去重增加维护成本。 |
| 从旧知识中发现修订候选 | Graphiti · [Apache-2.0](https://github.com/getzep/graphiti/blob/main/LICENSE) | [EntityEdge](https://github.com/getzep/graphiti/blob/main/graphiti_core/edges.py)保留 episodes、图分区及事实有效时间；[项目说明](https://github.com/getzep/graphiti)区分自建框架与 Zep 托管产品。 | 可在同团队的已授权来源中发现矛盾事实，显示证据后由人提案。事实生效时间、发现时间、组织批准时间分别记；推断失效的边不能自行撤回已发布规则。需图存储、抽取模型及嵌入服务，作为后续对照。 |
| 识别成员与所在组织 | Keycloak · [Apache-2.0](https://github.com/keycloak/keycloak/blob/main/LICENSE.txt) | [OrganizationProvider](https://github.com/keycloak/keycloak/blob/main/server-spi/src/main/java/org/keycloak/organization/OrganizationProvider.java)管理 realm 中的组织和成员。[管理指南](https://www.keycloak.org/docs/latest/server_admin/index.html)说明登录、组织与身份提供方。 | 已有组织 OIDC 时映射可信签发者及 subject 到 Bridge 成员；在 Bridge 继续决定某规则能否发布。另起身份服务需要账户同步和数据库运维，小组可先使用独立本地成员。 |
| 判断成员对某条规则的权限 | OpenFGA · [Apache-2.0](https://github.com/openfga/openfga/blob/main/LICENSE) | [Check 实现](https://github.com/openfga/openfga/blob/main/pkg/server/commands/check.go)与[关系模型](https://openfga.dev/docs/concepts)支持按主体、关系、对象计算授权。 | 角色继承或跨部门共享变复杂时引入；查询、提交审批和发布分别按操作检查。一次授权结果会随成员关系改变。增加服务、关系同步与授权模型版本管理。 |
| 可解释的机器判定 | Open Policy Agent · [Apache-2.0](https://github.com/open-policy-agent/opa/blob/main/LICENSE) | [决策日志实现](https://github.com/open-policy-agent/opa/blob/main/v1/plugins/logs/plugin.go)和[日志文档](https://www.openpolicyagent.org/docs/management-decision-logs)支持 decision_id、策略包修订、结果及脱敏。 | 对范围或阈值等可确定判断记录策略包版本；保留业务侧人工审批、最终动作及结果引用。适合多个执行系统共享同一策略；增加 Rego 维护与日志存储。 |
| 跨天等待审批、失败后恢复 | Temporal · [服务 MIT](https://github.com/temporalio/temporal/blob/main/LICENSE)，[示例 MIT](https://github.com/temporalio/samples-python/blob/main/LICENSE) | [Python 工作流](https://github.com/temporalio/samples-python/blob/main/message_passing/introduction/workflows.py)等待批准信号并提供更新接口。[官方说明](https://docs.temporal.io/encyclopedia/workflow-message-passing)区分读查询、异步信号和可返回处理结果的更新。 | 复核跨系统、需定时升级或有长时间中断时，以复核工单 ID 恢复，同一通知或决议按业务键去重。需工作流服务和 worker；普通双人审批先用持久化的待办表。 |
| 调用模型后邀请人核实 | LangGraph 开源 Python 核心 · [MIT](https://github.com/langchain-ai/langgraph/blob/main/LICENSE) | [interrupt 与 Command](https://github.com/langchain-ai/langgraph/blob/main/libs/langgraph/langgraph/types.py)及[恢复语义](https://docs.langchain.com/oss/python/langgraph/interrupts)表明同一 thread 恢复时会重新执行中断节点开头。 | 证据收集或草案生成可暂停；从 Bridge 读取当前版本和人审决定后再继续。发布操作要有唯一业务键以免重放。需要持久化检查点，与组织事实账本分工。 |
| 多人同时改草案 | Yjs · [MIT](https://github.com/yjs/yjs/blob/main/LICENSE) | [共享文档](https://docs.yjs.dev/)自动合并并发编辑，[UndoManager](https://github.com/yjs/yjs/blob/main/src/utils/UndoManager.js)按文档和来源跟踪撤销操作。 | 仅有多人同篇同时编辑时接入草稿。送审冻结内容；撤回生效规则应生成有权限的独立事件。编辑器/网络同步/持久化与授权带来额外工作。 |

### 三个优先模块的复核位置

按本次交付的新规则重新读取上游分支，取得具体提交，再用该提交重新读取对应文件。下列定位给出了表格中三项优先建议的代码依据，日期为 2026-12-03。

| 项目与分支 | 具体代码和能确认的行为 |
|---|---|
| Paperclip，`master` · `fc09515c` | [审批服务第 15–34 行](https://github.com/paperclipai/paperclip/blob/fc09515c7e0fd0fd8245d30055eb92ab23d499b2/server/src/services/approvals.ts#L15-L34)的列表查询以公司 ID 为条件，可附加审批状态和读取条件。 |
| Wagtail，`main` · `bf14d6cb` | [工作流第 413–433 行](https://github.com/wagtail/wagtail/blob/bf14d6cb3fecb54a67d0602a8942f2e044b3c71b/wagtail/models/workflows.py#L413-L433)按“编辑后重审”设置筛选与当前修订关联的任务状态。 |
| Python PROV，`main` · `0e0cca76` | [关系接口第 1832–1846 行](https://github.com/trungdong/prov/blob/0e0cca76ae1545e62cf4cad03bcd1b51ddceb2c2/src/prov/model/bundle.py#L1832-L1846)分别提供使用、生成、派生和修订关系。登记这些关系仍由调用方负责。 |

## 从个人笔记到团队复核

| 一次实际操作 | 由谁承担，系统记录什么 | 偏差与复核 |
|---|---|---|
| 提案 | 甲从一段有定位的原始材料提出经验，给出触发条件、适用团队、业务范围、建议和例外。Agent 可整理候选及冲突证据。 | 范围缺失、原文无法定位或冲突尚未说明时留在提案中。保留来源身份和原话，成员可自行核对。 |
| 发布 | 乙作为独立审核人审核指定修订；提交后保留修订号、审核人和生效范围；并发提案以基础版本检查。 | 同一基础版本上两份提案只有一份可先成为现行版，另一份需按新版本改提。新旧版本均能按时间查询。 |
| 使用 | 成员或获得授权的 Agent 开始任务时读取已发布的适用版本。交付时提交结果定位符、实际采用的版本及任务；保留结果责任人。 | 检索命中、已展示、接收人确认和实际使用最多是四级证据。人工声明与工具自动留痕也应可区分。缺少记录的任务，在覆盖率中标为未知。 |
| 修订或撤回 | 输入新依据。取出旧版本的直接使用结果，必要时沿已记录的结果派生关系扩展，给每项结果的负责人建复核待办。 | 同范围但未使用的结果不算直接命中；范围外的结果亦要作对照。若无法确认传播关系，列为候选，记录谁排除了它。 |
| 关闭复核 | 责任人给出“仍成立”或“已修正”的结论、理由及新证据。后续可加转派、异议和跨级升级。 | 撤回只停止新使用。历史应能恢复当时生效版本和依据。重新发布不自动关闭尚有疑问的旧交付。 |

建议将“规则及其版本、团队与成员、审批、使用记录、复核工单”留在同一组织业务事务中。Basic Memory 的个人原文依原有职责存放；规则发布留下来源引用和当时采用的证据。现有 [Bridge 基线](https://github.com/wblxr408/context-bridge/tree/02a549e)提供个人长期记忆与任务连续性，[Rail 的单向导入契约](https://github.com/wblxr408/ContextRail/blob/main/BRIDGE_USE.md)已区分版本与接收回执。Rail 可消费当前权威导出，Bridge 持有组织批准和责任记录。若要表示“具体用在哪份结果”，应通过新的业务接口提交，不复用接收回执充当证明。

## 先做什么，用什么比较

1. **直接实现双人闭环。** 同一服务创建两个独立成员身份，一人提出、一人审核。对一条采购材料核验规则产生两个使用旧版的结果，另备一个同项目未使用的结果；改版后检查复核清单、处理记录、旧版新使用是否被拒。示例的结果与使用数量是预设条件，不能写成实测成效。
2. **先用关联表查直接影响。** 将规则版本、任务和结果存为精确引用；如需表达跨任务派生，增设结果到结果的显式边，并用递归查询去重，保留命中路径。单条规则涉及多个结果时逐一复核。先拿到证据覆盖率和错漏名单，再决定是否接入 PROV 库和 OpenLineage。
3. **测试实际组织收益。** 两位真实成员交叉使用“共享文档＋改动历史”和 Bridge，任务材料配对、交换方法与顺序，事先由另一位标注需复核结果。分别报告每轮的命中数、误报、漏报、完成时间、无来源结果和待澄清事项。两人样本宜逐案展示；当前调研没有此实测。技术复演可证明可达，不能据此声称团队效率提高。
4. **有明确需求再增加组件。** 已有 SSO 时接 Keycloak/OIDC；出现跨部门关系继承再用 OpenFGA；多工具消费机器规则时选 OPA；跨天跨服务的复核且需要失败恢复时选 Temporal；大量非结构化材料需要发现候选修订时试 Graphiti。若团队实际使用 Paperclip，先做工单、成员及结果 ID 互链。每一项都能与直接实现单独比较，也能独立移除。

## 本次分支的证据

新工作台已实现上述直接使用关系的第一版。两个测试成员在 Chromium 的两个标签页中分别提案和审核。示例采购附件使用 v1，发布 v2 后生成一项待办。记录人据 v2 修正后，附件与 v2 建立使用关系；随后撤回 v2，同一附件再次进入复核，同时保留 v1 已关闭的记录。最后可以说明交付已独立核验、解除依赖，并按结果搜索审计历史。界面可筛选，还可退出一个标签页的成员而不影响另一个。

此证据来自自动化操作临时账户和示例材料。浏览器运行时只访问本机团队账本。[示例界面截图](bridge-workbench-example.png)保留了第二次待复核的状态，[复演脚本](replay-workbench.py)通过 `--repo` 指定分支工作区，需在已有 Playwright Python 与 Chromium 的环境中运行。尚待真人任务验证的包括记录使用关系时的遗漏、不同责任人的理解差异、与共享文档相比的净时间收益，以及跨任务派生结果的追踪。
