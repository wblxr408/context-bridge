## Context

组织账本位于同一 SQLite 数据库。现有记忆操作从只读快照计算，提交前复查成员和记录数量。原生 provider 默认选最后一次生成的程序，规则变更不改变记忆记录数量。既有规则草案支持附原文和案例的治理对象。

## Goals / Non-Goals

阶段 A 覆盖团队内晋升、授权、引用与生命周期。阶段 B 提供 SSE、跨域复核通知和节点间产物同步。业务规则的发表仍由组织的人工审议流程决定。

## Decisions

1. 所有接口先在注册表校验真实身份和项目。派生凭据仅用于注册时的能力和任务，共用祖先的配额。数据库事务同时处理撤权、过期与预算扣减。黑板限于根任务。
2. 使用独立 stdio MCP，宿主注入凭据。服务签发绑定主体和任务的曝光记录，完成事件仅回传实际引用并等待确认。OPA 请求沿用现有固定策略服务。个人晋升只接受主动选择的来源片段；原文和两个案例沿用现有草案提交入口。
3. 规则版本到轨迹的索引与失效记录同事务更新。检索、路由、训练读取有效语料；原始轨迹供人工审计。旧快照与进化代依据语料变更失效，计算结果提交前复查。候选、验证、影子比较、激活与回滚分开记录。
4. 事件出口按范围重授权。跨域契约仅暴露不透明标识与复核事件。通过宿主预绑定的节点读取已显式共享产物，客户端按不可变版本补齐缺块，确认长度与完整性后原子交付。

## A2ABreak 控制与验收

以下各项采用基线 v1.0 的“工程解决方案”章节。具体执行证据见[运行与验收](../../../docs/INTELLIGENT_ORG_WORKFLOW.md#验收范围)，方案来源为 [知识库索引](memory://main/engineering/security/a2abreak/a2-abreak-多-agent-安全基线与-11-项方案索引)。

| 方案 | 执行位置与验收对象 |
|---|---|
| [A2AB-01 技能声明验证与委派准入](memory://main/engineering/security/a2abreak/solutions/a2-ab-01-技能声明验证与委派准入) | 宿主登记版本和许可能力，任务入口核对能力 |
| [A2AB-02 Agent Card可信密钥与身份绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-02-agent-card-可信密钥与身份绑定) | 本部署使用宿主登记的身份、短期令牌与轮换，不处理外部 Card |
| [A2AB-03 上下文归属与跨租户隔离](memory://main/engineering/security/a2abreak/solutions/a2-ab-03-上下文归属与跨租户隔离) | 各入口由认证身份确定团队，资源按 scope 查询 |
| [A2AB-04 长连接撤权与事件出口鉴权](memory://main/engineering/security/a2abreak/solutions/a2-ab-04-长连接撤权与事件出口鉴权) | SSE 发送前重新鉴权，轮询与连接时限限制撤权延迟 |
| [A2AB-05 产物分块校验与断流恢复](memory://main/engineering/security/a2abreak/solutions/a2-ab-05-产物分块校验与断流恢复) | 不可变清单、分块序号与摘要、补取缺块、完整后交付 |
| [A2AB-06 并发状态版本与审批绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-06-并发状态版本与审批绑定) | 写事务中检查预期状态、父代及独立审核人 |
| [A2AB-07 Webhook归属验证与受控出站](memory://main/engineering/security/a2abreak/solutions/a2-ab-07-webhook-归属验证与受控出站) | 仅宿主登记传输端点和专用凭据；客户端拉取，无动态回调 |
| [A2AB-08 结构化授权请求与权限不放大](memory://main/engineering/security/a2abreak/solutions/a2-ab-08-结构化授权请求与权限不放大) | 允许的操作、根任务、父代和项目权限同时约束执行 |
| [A2AB-09 多跳主体溯源与凭据防转用](memory://main/engineering/security/a2abreak/solutions/a2-ab-09-多跳主体溯源与凭据防转用) | 逐跳签发，由服务端绑定原始赞助人、父代、实际 Actor 和任务 |
| [A2AB-10 委派环路检测与全链预算](memory://main/engineering/security/a2abreak/solutions/a2-ab-10-委派环路检测与全链预算) | 沿活动祖先检查环路，共享根预算并限制深度 |
| [A2AB-11 中断任务租约与有界资源回收](memory://main/engineering/security/a2abreak/solutions/a2-ab-11-中断任务租约与有界资源回收) | 有界截止、过期租约回收、团队配额及复核到期查询 |

## 方案验收记录

- A2AB-01：能力注册与子级收窄已测。
- A2AB-02：本机 bearer 登记与租约有效期已测；外部 Card、公钥发现和持钥证明未启用。
- A2AB-03：子任务跨 scope/跨任务拒绝及收件箱隔离已测。
- A2AB-04：SSE 收到规则事件后撤销订阅凭据，连接关闭已测。
- A2AB-05：双节点首块落盘后重开接收账本，完整交付已测。
- A2AB-06：撤回期间拒绝旧检索结果，候选独立激活及回滚已测。
- A2AB-07：宿主预绑的回环 HTTP 端点已测，分机 HTTPS 待部署验收。
- A2AB-08：子级越权拒绝及真实 OPA PreToolUse 放行、阻止已测。
- A2AB-09：父级撤权传播至子级已测；跨进程 bearer 依赖宿主保密。
- A2AB-10：不同 Actor 的任务回边及子级消耗父预算已测。
- A2AB-11：过期任务释放黑板、复核逾期查询已测。

## Risks / Trade-offs

内置执行节点共用本机数据库和系统权限。持有宿主文件权限的操作者属于信任边界。联网验收区分本机双节点、真实组织端点和第三方模型。历史未声明规则依赖的轨迹无法精确补推来源。

## Migration Plan

在启动时增量建表，从已登记的绑定回填；旧授权沿用原有能力，新能力由宿主签发。已有原始记忆和治理历史可继续审计。
