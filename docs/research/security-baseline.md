# 组织成员、代理与权限边界

依据本地 [A2ABreak 安全基线 v1.0](memory://main/engineering/security/a2abreak/a2-abreak-多-agent-安全基线与-11-项方案索引)逐项评估。各链接指向 Basic Memory 项目 main 的对应方案，采用其「工程解决方案」「验收办法」两节。编号对应[原论文](https://arxiv.org/abs/2609.10871)表 III。下表是本项目的具体适用性判断和已观察到的行为，不代表外部协议的官方修复或全面安全认证。

| 方案及条目（均为 v1.0） | 本次执行位置、范围 | 验证和未覆盖部分 |
|---|---|---|
| [A2AB-01 技能声明验证与委派准入](memory://main/engineering/security/a2abreak/solutions/a2-ab-01-技能声明验证与委派准入) | 本机管理员为代理分配责任成员和业务范围，代码检查有效授权。没有根据技能文本自动选择外部执行者。 | 已测受托代理只在指定范围使用。版本化技能证明与外部代理准入留待需要时实现。 |
| [A2AB-02 Agent Card可信密钥与身份绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-02-agent-card-可信密钥与身份绑定) | 没有外部 Agent Card、JWS 或跨组织密钥发现。 | 本版不适用。接入外部目录时验证签发者、端点和轮换。 |
| [A2AB-03 上下文归属与跨租户隔离](memory://main/engineering/security/a2abreak/solutions/a2-ab-03-上下文归属与跨租户隔离) | 组织服务从成员口令推导 team。规则、使用、复核、审计查询都约束 team。代理视图还按 scope、member 筛选，Rail 在排名前后核对 scope/session。 | 已测另一团队同名成员不可读取、批准本团队的版本。已测代理无法读到该团队的其他业务范围。成员之间的细粒度文档权限待实现。 |
| [A2AB-04 长连接撤权与事件出口鉴权](memory://main/engineering/security/a2abreak/solutions/a2-ab-04-长连接撤权与事件出口鉴权) | Bridge 每次 HTTP 请求校验身份，无 SSE、推送或持续订阅。 | 流式出口暂不适用。已送达浏览器的旧内容无法远程收回。 |
| [A2AB-05 产物分块校验与断流恢复](memory://main/engineering/security/a2abreak/solutions/a2-ab-05-产物分块校验与断流恢复) | 组织账本保存结果定位符，当前不传分块产物流。 | 本版不适用。增加跨节点分块上传和断点续传时重新评估。 |
| [A2AB-06 并发状态版本与审批绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-06-并发状态版本与审批绑定) | 规则版本内容不可经工作台覆盖，发布在 SQLite 写事务内校验状态与独立审核人。同一基础版本的另一提案失效。复核关闭绑定查看时的生效版本。 | 已测并发发布只有一个生效、过期复核未关闭工单、重复使用只有一条记录。这里只证明本机事务，未测分布式一致性。 |
| [A2AB-07 Webhook归属验证与受控出站](memory://main/engineering/security/a2abreak/solutions/a2-ab-07-webhook-归属验证与受控出站) | Bridge 不接受回调网址，也不会为填写的来源定位符发起网络请求。 | 本版不适用。新增外部回调时实施目标授权和出站控制。 |
| [A2AB-08 结构化授权请求与权限不放大](memory://main/engineering/security/a2abreak/solutions/a2-ab-08-结构化授权请求与权限不放大) | host 签发作用域和责任人，代理只能查看该范围生效规则、自己的使用记录及登记使用。动作和资源在服务端检查。 | 已测跨范围使用、撤回规则被拒，撤销责任人会废止原代理凭据，责任人重新签发后旧代理口令仍不可用。未实现跨服务凭据交换。 |
| [A2AB-09 多跳主体溯源与凭据防转用](memory://main/engineering/security/a2abreak/solutions/a2-ab-09-多跳主体溯源与凭据防转用) | 现有授权仅一跳，由管理员建立人到代理关系。使用行保存执行身份，签发事件保留责任人。代理不能再签发代理。 | 已核对本地授权设计；多跳 STS、PoP 和跨域传递暂不适用。 |
| [A2AB-10 委派环路检测与全链预算](memory://main/engineering/security/a2abreak/solutions/a2-ab-10-委派环路检测与全链预算) | 没有任务递归委派或子代理执行图。Rail 现有字节预算仅管入包。 | 本版不适用全链预算。未来受理代理转派之前引入任务图和统一运行预算。 |
| [A2AB-11 中断任务租约与有界资源回收](memory://main/engineering/security/a2abreak/solutions/a2-ab-11-中断任务租约与有界资源回收) | 待复核项是持久业务记录，不占用运行中的模型或任务线程。 | 当前没有需恢复的长时代理执行租约；待办超期提醒、归档和团队存储配额尚未实现。 |

组织账本、审核和访问决策在服务端执行。本机操作系统账户和数据库目录属于信任边界，本版没有开放面向公网的身份认证服务。模型产生的文字与引用证据都不授予权限。代码入口为 [org_rules.py](../../app/org_rules.py) 和 [org_web.py](../../app/org_web.py)，验收见 [CLI 业务测试](../../tests/test_org_rules.py)与 [HTTP 业务测试](../../tests/test_org_web.py)。

本轮将 A2AB-03 和 A2AB-06（v1.0 的「工程解决方案」「验收办法」）的执行点扩展到成果登记、同范围派生、变更时的路径快照及历史复核策略。[派生关系业务验收](../../tests/test_org_rules_lineage.py)覆盖跨范围/跨团队请求、重复登记、生效策略，以及复核后再次变更。本地成果图拒绝环路，它不是代理委派图。新组件不使用 SSE、外部回调、多跳凭据或异步模型租约，其余项目沿用上表适用性。
