# 智能组织工作流

组织账本沿用 SQLite。成员使用 `python app/memory_cli.py org --db ORG.db act 操作名`，通过标准输入传 JSON，宿主用环境变量 `BRIDGE_MEMBER_TOKEN` 提供凭据。工作台 `/api` 和 `/api/memory` 使用同一个注册表。以下命令从仓库根目录运行。

## 企业登录与团队管理

宿主为每个人建立组织内账号并绑定 Keycloak 主体。以下 PowerShell 示例为 `acme` 开通三个账号。接入已有账本时使用现有 team 标识和已开通账号。

```powershell
python app/memory_cli.py org --db ORG.db enroll acme chen | Out-Null
python app/memory_cli.py org --db ORG.db enroll acme lin | Out-Null
python app/memory_cli.py org --db ORG.db enroll acme zhou | Out-Null
'{"team":"acme","chair":"chen"}' | python app/memory_cli.py org --db ORG.db access enterprise-create
'{"team":"acme","member":"chen","issuer":"https://id.example/realms/work","subject":"实际的-Keycloak-用户ID"}' | python app/memory_cli.py org --db ORG.db access identity
python app/org_web.py --db ORG.db
```

在 Keycloak 注册保密客户端，启用 Standard Flow、S256 PKCE 及 Bridge 资源的 audience mapper。将实际回调地址完整登记，例如 `http://127.0.0.1:8764/auth/callback`。在服务端配置 `BRIDGE_OIDC_ISSUER`、`BRIDGE_OIDC_CLIENT_ID`、`BRIDGE_OIDC_CLIENT_SECRET` 和 `BRIDGE_OIDC_AUDIENCE`，为每位成员绑定其 issuer 和 subject。企业部署使用 HTTPS。本机独立验证可显式设置 `BRIDGE_OIDC_ALLOW_LOOPBACK_HTTP=1` 连接回环地址的 Keycloak。

成员在工作台输入企业标识，点击“使用企业账号登录”，在 Keycloak 登录后自动回到工作台。退出会结束本机工作台会话，下次登录会再次要求身份验证。董事长在“组织管理”任命个人董事和总经理。总经理创建团队、任命负责人并分配业务范围。每个团队创建后即有一个同名范围，负责人可任免本团队成员。规则提案选择 `@enterprise` 进入企业治理范围，在任董事一人即可批准其他人提出的版本。各团队可查阅企业治理范围，团队间的读写按任命及项目授权核定。身份级别从董事长的 5 到团队成员的 1，具体操作由职责和范围共同确定。

命令行登录时，在 `BRIDGE_MEMBER_TOKEN` 提供个人口令或已绑定的 `oidc:` 凭证，向 `act enterprise-login` 传入 `{"enterprise":"acme","account":"chen"}`。随后用返回的会话 token 调用 `act`；`act enterprise-logout` 接收空对象并结束该会话。会话最长八小时，调岗、撤权和口令轮换立即使旧会话失效。OIDC 会话在使用时复查上游身份，后台离线交付使用本地账号授权。

**接入旧账本**时，`enterprise-create` 立即启用企业边界。原有数据和每个人的登录凭证保留，员工取得任命、历史范围分配到团队后才能按权限访问。启用前已登记的外部身份随企业迁入。已有项目授权继续限制员工可执行的操作。

## 发起团队任务

宿主先 `enroll TEAM PERSON`，再为每个执行者运行 `assign-agent TEAM ACTOR --sponsor PERSON --scope SCOPE --version v1`。`configure-agent TEAM ACTOR v1 rule-read recall exposure_ack` 可以收窄该版本的能力。重新配置会撤销该 Actor 的已有任务租约。旧数据库的 Agent 可用此命令登记运行版本。

成员调用 `lease-issue`，例如为已登记的机器人签发以下任务。TTL 单位为秒。

```json
{"scope":"ops","task":"invoice-17","actor":"robot","version":"v1","capabilities":["rule-read","knowledge_evaluate","recall","record","exposure_ack"],"ttl":900,"calls":80,"tokens":100000}
```

机器人用自己的登记凭据调用 `lease-claim`，提交 `{"scope":"ops","task":"invoice-17"}`，将返回的短期 token 交给宿主启动的客户端。再次领取会轮换该凭据。赞助人、Actor 的凭据轮换或撤销会使相关租约失效。宿主应隔离数据库与各执行者的凭据；任务凭据属于 bearer 凭据。

持有 `delegate` 的 Actor 可用相同字段委派，另可传 `child_task` 命名子任务。子 Actor 自行领证。父子可以在各自的任务名下使用同一个根任务黑板。全链共享调用和 token 预算，每个后代也有自己的上限。服务按 UTF-8 请求字节保守计费，模型请求在发出前预留输出额度；配额用尽返回 429。根租约最多一天、链深最多八层。工作台每 30 秒回收到期资源，独立 CLI 也会在签发和维护时回收。

## MCP 与任务完成 Hook

把 `python /绝对路径/app/org_mcp.py` 配成 stdio MCP 服务。宿主为该进程设置 `BRIDGE_ORG_DB`、`BRIDGE_ORG_SCOPE`、`BRIDGE_ORG_TASK`、`BRIDGE_MEMBER_TOKEN`。OPA 操作另需把 `BRIDGE_OPA_BINARY` 指向宿主的 OPA v1 可执行文件。对受管高风险工具，宿主的 PreToolUse 命令使用 `python /绝对路径/app/org_mcp.py guard`。环境变量 `BRIDGE_ORG_POLICY_MAP` 指向宿主只读 JSON，例如 `{"ReleasePayment":{"rule":"payment","version":1,"facts":{"operation":"pay"}}}`。Hook 以宿主绑定的工具名和事实调用 OPA。只有 allow 放行，缺少绑定、凭据失效、OPA 出错、deny 或 review 都以退出码 2 阻止工具执行。

| 工具 | 输入与业务结果 |
|---|---|
| `org_read_rule` | 传规则和版本，活动规则返回正文与签名曝光凭证。 |
| `org_recall_memory` | 传 query，推荐轨迹与洞见各带一条凭证。 |
| `org_policy_check` | 传 rule、version、facts，返回与活动规则绑定的 OPA 判定及决定编号。 |
| `org_record_trace` | 传 step、task、turns、result、outcome。可用 receipts 声明此次执行实际采用的规则或记忆来源。 |
| `org_register_use` | 传 result 和实际使用的 receipts，写入待确认记录。同一结果重送只记一次。 |

同一 MCP 也提供原生读取、CoEvo 交互、任务黑板和委派工具。配置客户端的 Stop 或 TaskCompleted 命令为 `python /绝对路径/app/org_mcp.py complete`，传入同一组环境变量；Claude Hook 从标准输入传事件，Codex 的 agent-turn-complete 通知也可将整段 JSON 作为最后一个参数。完成消息以 `[[org-cite:曝光凭证]]` 标出实际引用，结构化完成事件可直接传 `citations` 和 `result_id`。短期 token 只交给宿主进程。成员查看 `pending-citations`，赞助人或审核者用 `confirm-citations` 传 scope、actor、task 和 result 确认。规则在确认前撤回时，确认会同时建立复核事项。

## 从个人经验到规则

`promote_candidate` 接收 scope、anchor、excerpt，以及可选的 tool 和 error。例如 anchor 可用不含凭据的笔记 permalink 和段落号。后端只保存选择的脱敏片段、工具类别和归一化错误。成员通过 `candidate-inbox` 查看候选，并用 `candidate-accept` 传 member、anchor、step、task、outcome 和 scope，建立保留来源的团队轨迹。脱敏器复用优化分支的已知模式规则，不能识别所有业务敏感信息。

`experience-draft` 接收 scope、steps、draft 和 rule。重复失败或已多次实际引用的轨迹可生成草案；operation 和 outside_operation 可覆盖预填案例。草案引用原始轮次，支持编辑和 `draft-submit`，提交后沿用独立审核流程。

## 记忆失效和进化

规则替换或撤回后，关联步骤会退出 WikiTrace、CoEvo 和训练语料。旧快照在 `generation-status` 中显示为 `needs_reeval`。同范围内较早开始的记忆计算遇到语料版本变化会返回 409。人工仍可精确读取原始轨迹。审核者可对长期零引用或低奖励轨迹调用 `memory-decay` 降权，用 `memory-archive` 归档；两项操作都接收 scope、steps 和 idle_days。默认团队记忆配额 256 MiB，可通过 `BRIDGE_ORG_MEMORY_BYTES` 设置。七天未关闭的复核事项由 `lease-maintain` 返回。

`evolve` 和 `native_evolve` 生成候选。独立审核者调用 `generation-review`，指定 scope、kind、generation 和 transition。可用的 kind 为 `generation` 和 `native_generation`。先 `validate` 检查程序和冻结留出集，再记录新的 feedback，执行 `shadow` 比较父代和候选；都通过后才能 `activate`。`rollback` 在 SQLite 事务中将活动指针切回父代。原生程序仍在已有的断网限权 Docker 容器内运行。历史生成记录保留，升级时未经新流程复核的程序标为 `needs_reeval`；用当前有效语料重新生成候选后送审。

## 事件、契约和节点间传输

本地 SSE 订阅使用 `GET /events?scope=ops` 和 Authorization bearer 头。重连可带 `Last-Event-ID`。单连接最长 60 秒；空闲时每 250 毫秒复查，发事件前在短事务中再次鉴权。普通成员可订阅获准的范围，Agent 需要 events 能力。

跨范围契约由宿主登记。下面的命令让接收方仅收到契约标识和复核信号。

```text
python app/org_federation.py --db ORG.db contract teamA source-scope source-rule teamB receiving-scope contract-77
```

跨节点采用拉取。发送方用 `bind-export` 签发专用凭据，只向指定 peer 开放规则变更信号和显式交付的产物。接收方的宿主将该凭据放入独立的环境变量槽并绑定固定端点。工作台默认只监听回环地址；分机部署需用已配置的 HTTPS 入口转发至本机工作台并保留工作台认可的 Host。命令只登记配置；业务请求无法选择 URL、重定向或凭据槽。

```text
python app/org_federation.py --db SOURCE.db bind-export teamA ops consumer contract-77 source-rule
python app/org_federation.py --db DEST.db bind-import teamB review origin https://source.example.org BRIDGE_SOURCE_PEER_TOKEN
python app/org_federation.py --db DEST.db signals review origin
python app/org_federation.py --db DEST.db pull review origin manual 1
```

发送方成员先通过注册表 `artifact-offer` 提交 scope、peer、artifact、generation 和 base64 的 content。单个版本最多 16 MiB，每块 32 KiB。接收端持久化完整清单与已收块，断线后重复 pull 即可补收缺块；`artifact-read` 只返回完整交付的内容。宿主可用 `revoke-export TEAM SCOPE PEER` 取消后续读取。已经交付到另一组织的数据由该组织管理。

## 验收范围

企业治理在 Windows 本机通过 32 个行为测试，覆盖企业身份、旧账本接入、董事独立审批、调岗撤权、项目授权和原有组织工作流。另用 Playwright 驱动 Edge，实际完成董事长任命总经理、切换账号和总经理创建团队。企业身份映射用例模拟上游主体，OpenFGA 用例核对导出关系。2026-12-09 另用独立 Keycloak 26.8.2 与 Edge 完成浏览器授权码登录、刷新、退出、切换账号和岗位操作。`python docs/research/replay-enterprise-workbench.py` 复现该流程，需要 Docker、Playwright 及 Chromium 或 `BRIDGE_BROWSER_BINARY` 指定的 Edge。客户企业的身份源及远程关系服务属于部署验收。

2026-12-08 在 Windows 本机验证了本次新增的 18 个行为用例。OpenSpec 严格校验与 Ruff 的 F/E9 检查通过。行为用例在 `tests/test_intelligent_org.py` 和 `tests/test_org_node_exchange.py`。验收使用临时 SQLite 账本、实际 MCP stdio、OPA v1.23.0、本机两个独立 HTTP 节点、固定版本的 CoEvo 和本机 EvolveLab 镜像。原生快照用例固定模型返回，验证容器写入、撤回后的快照状态和下一次读取。进化治理用例在可执行检索程序上验证独立审核、新反馈影子比较与父代回滚。真实组织间 TLS、真实模型生成的下一代 provider，以及各客户端安装后的 Hook 属于部署验收。
