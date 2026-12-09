# 部门授权、组织身份与指定版本读取

组织账本始终用经认证的身份确定团队。每个受保护的业务范围是一项项目资源。管理员可以把成员加入部门，给成员或部门授予读取、写入、审核权限。在一个团队中，部门对某项目有审核授权时，普通成员仍然只能写，只有原本就是审核人的成员可以审核。独立审批的要求继续生效。两个独立团队即便使用了相同名称，授权也不互通。

## 给现有团队启用项目授权

在仓库根目录的 PowerShell 窗口运行。下面假定团队 `design` 已有普通成员 `ada` 和审核人 `ben`。管理员操作直接访问本地数据库文件，成员不能通过 HTTP 给自己授权。请使用自己的数据库路径。

```powershell
$db = 'D:/work/bridge/team.sqlite'
function Set-BridgeAccess($op, $data) {
  $data | ConvertTo-Json -Compress | python app/memory_cli.py org --db $db access $op
}
Set-BridgeAccess 'project' @{team='design'; scope='release'}
Set-BridgeAccess 'department-member' @{team='design'; department='quality'; member='ada'; enabled=$true}
Set-BridgeAccess 'grant' @{team='design'; scope='release'; subject_type='department'; subject='quality'; level='write'}
Set-BridgeAccess 'grant' @{team='design'; scope='release'; subject_type='member'; subject='ben'; level='review'}
```

启用保护后，未获授权的人不能读取已有规则、成果、工单、导出或审计内容。未启用保护的旧范围继续使用原团队权限。把 `enabled` 改为 `$false` 即可移除部门成员，给某项直接授权设置 `level='none'` 即可撤掉该项授权。其余仍有效的授权可以独立生效。受托代理不能越过责任人的现有权限。已经送到浏览器、文件或外部系统的内容需要按各自的保留策略处理。

### 已有 Keycloak 的团队

Bridge 使用 [Keycloak introspection 端点](https://www.keycloak.org/securing-apps/oidc-layers)和 [OAuth 2.0 Token Introspection](https://www.rfc-editor.org/rfc/rfc7662)。管理员从受信任的 realm 绑定稳定的用户 subject。同名、邮件地址、客户端自报的部门都不能充当身份依据。工作台读取以下主机环境设置。

| 环境设置 | 含义 |
|---|---|
| `BRIDGE_OIDC_ISSUER` | 配置好的 HTTPS realm，例如 `https://id.example/realms/work` |
| `BRIDGE_OIDC_AUDIENCE` | Bridge 资源的 audience。签发方需要配置 audience 映射 |
| `BRIDGE_OIDC_CLIENT_ID`、`BRIDGE_OIDC_CLIENT_SECRET` | 有权查询令牌状态的保密客户端。通过主机密钥配置注入 |

```powershell
Set-BridgeAccess 'identity' @{team='design'; member='ada'; issuer='https://id.example/realms/work'; subject='受信任目录中的不可变用户ID'}
```

浏览器从工作台跳转至所选企业的 Keycloak realm 登录；当前部署使用服务端配置的单一 realm，企业按主体绑定隔离。CLI 可以在 `BRIDGE_MEMBER_TOKEN` 提供 `oidc:<access_token>`。服务逐次验证 active、issuer、audience、过期时间、可选的生效时间和 subject，再核对本地身份及项目授权。停用成员或使用 `unbind-identity` 解除绑定后，旧引用无法继续读取。外部登录会话不能直接安排离线发件；跨天同步使用管理员签发的可单独撤销的本地成员凭据，由 worker 再次检查授权。工作台服务在内存中保留已登录会话的上游令牌以便复验。数据库只记录会话摘要，浏览器只持有 HttpOnly 会话标识。

已用隔离的 Keycloak 26.8.2、临时 realm 和 TLS 访问令牌完成真实登录与 introspection，核对了不同 audience 及已撤权主体的拒绝。[重放程序](research/replay-keycloak-project.py)仅配置新建的本机容器。

### 接入已有 OpenFGA

默认部署只使用 SQLite，适合同一台工作台内的部门与项目。需要让多个应用共同执行组织关系时，可以导出原生 [OpenFGA](https://openfga.dev/docs/modeling/organization-context-authorization) 模型和关系，并在指定团队启用实时 Check。两端都允许时，Bridge 才放行。外部服务不可用会拒绝该次受保护操作。未受保护的范围沿用既有逻辑。

```powershell
$snapshot = '{"team":"design"}' | python app/memory_cli.py org --db $db access export-relations | ConvertFrom-Json
```

`authorization_model` 可提交至 OpenFGA 的 `POST /stores/{id}/authorization-models`，`tuples` 是 `writes.tuple_keys`，`ids` 可反查经编码的团队、成员和项目名称。导出只涵盖受保护项目和当前有效的人类成员。主机在 OpenFGA 中应用增删后，用下面的配置启用读取；更新已有 store 需要对旧快照做删减，单纯追加不能代表撤权。

```powershell
$env:BRIDGE_FGA_CONFIG = '{"design":{"endpoint":"https://fga.example","store":"替换为26位store ID","model":"替换为26位模型ID","token_env":"BRIDGE_FGA_DESIGN_TOKEN"}}'
```

受保护项目在读取、写入、审核时向固定服务请求相应的 `can_read`、`can_write`、`can_review`，指定授权模型并使用较高一致性读取。工作台启动不会把本地组织成员表上传到外部服务。单机用户无需部署 OpenFGA。已用 [OpenFGA v1.23.0](https://github.com/openfga/openfga/releases/tag/v1.23.0) 实际写入模型及关系，核对了部门继承、普通成员审核上限、外部撤权后的下一次读取、本地撤权。[可复现过程](research/replay-project-relations.py)。

## 在另一任务读取权威规则

`act rule-read` 的请求为 `{"scope":"release","rule":"发布检查","version":3}`。生效版本返回完整正文、来源和版本。历史版本只返回状态。提案和无权范围不提供可用正文。仅显式登记实际使用会增加使用记录。[Rail 的任务绑定、SDK、MCP 命令和真实跨库验证](https://github.com/wblxr408/ContextRail/blob/feat/evidence-memory-consolidation/ORG_BRIDGE.md)。

`act lineage-export` 接受 `scope` 和 `format`，可选 `prov-json` 或 `openlineage`。人类成员也可从“协作与同步 → 导出来源关系”下载。没有登记上游的成果保留为未知。个人 Basic Memory 的原始笔记不经该接口发布。
