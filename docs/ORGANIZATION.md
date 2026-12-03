# 组织规则工作台

这条分支将组织规则的发布和复核保存在独立的 SQLite 业务账本。个人知识库仍可用 Markdown 维护原始经验。成员把可以回读的原文位置填入提案，经另一名审核人确认后才有可用的版本。一条检索命中不产生使用凭证，成员或受托代理需要明确登记任务与结果。

新建正式提案须绑定原文、适用与范围外案例。升级前已存在的版本按具体版本保留。高级提案、异议、发布依据和成果支持登记见[知识治理](KNOWLEDGE.md)。

使用[实施清单](ORGANIZATION_TODO.md)核对状态，参考[双人试用工具](study/README.md)准备未来的真人对照。

## 两人使用

在仓库根目录打开 PowerShell。以下使用 Python 3.11+ 标准库，在本机启动，不需配置个人 MCP、模型服务或 Basic Memory 知识库。将数据库置于仅宿主管理员可读写的目录。持有数据库文件者能够改变账本，因此宿主不是普通成员的权限边界。

```powershell
$db = Join-Path $env:LOCALAPPDATA 'ContextBridgeOrg/team.sqlite3'
$alice = python app/memory_cli.py org --db $db enroll design alice --role member | ConvertFrom-Json
$bob = python app/memory_cli.py org --db $db enroll design bob --role reviewer | ConvertFrom-Json
python app/org_web.py --db $db --port 8764
```

在两个标签页打开 [本机工作台](http://127.0.0.1:8764/)，分别以各自口令进入。示例中的口令位于 PowerShell 的 `$alice.token`、`$bob.token`；新建成员的命令只需执行一次。浏览器口令随标签页刷新或退出而清除。遗失口令由操作者在本机运行 `rotate design alice` 重新签发。工作台监听回环地址。[组织身份和项目授权](PROJECT_ACCESS.md)说明如何接入 Keycloak 与可选 OpenFGA。

| 操作 | 可以检查的结果 |
|---|---|
| Alice 新建采购凭证规则，范围写“设备报销”，填写原文编号、支持原句、适用及范围外案例和判定；新原文还需正文与事实时间 | 得到待审 v1。Bob 可查看原始位置并审核发布。 |
| Alice 在交付记录 042 的附件二使用 v1，登记同一项目中另一份实际使用不同规则的附件 | 两条使用记录各自指向精确版本。结果字段建议填稳定链接和交付版本，或仓库提交与相对路径。 |
| Alice 修订凭证要求，Bob 发布 v2 | 选择追溯时直接成果及其已登记的下游进入复核。并行旧提案失效，旧版不能再登记新使用。 |
| 复核者写“已修正”、指出补了哪项材料并提交 | 旧工单保留结论，该结果关联 v2。如果 v2 再被撤回，该结果会再次进入复核。 |
| 复核者确认结果已解除对规则的依赖并说明原因 | 此工单关闭，无新版本使用关系。旧规则和使用历史继续可查。 |

## 代理作为成员接入

宿主为代理绑定一位未被撤销的本团队成员以及一个确切的业务范围。代理只能读取该范围的生效规则、自己的使用记录，并登记实际使用。组织审批留给审核人。撤销责任成员会一并吊销其代理的现有口令。

```powershell
$agent = python app/memory_cli.py org --db $db assign-agent design procurement-bot --sponsor alice --scope '设备报销' | ConvertFrom-Json
$env:BRIDGE_MEMBER_TOKEN = $agent.token
'{}' | python app/memory_cli.py org --db $db act view
# 对应用接口的 JSON 应使用 UTF-8；适用于 Windows PowerShell 5.1 和 PowerShell 7。
$OutputEncoding = [Text.UTF8Encoding]::new($false)
@{rule='采购凭证核验';version=1;scope='设备报销';task='采购单042';result='交付042/附件二@1'} | ConvertTo-Json -Compress | python app/memory_cli.py org --db $db act use
Remove-Item Env:BRIDGE_MEMBER_TOKEN
```

示例中规则名、范围和版本需与实际已发布记录相同。程序返回的数据带团队与主体归属。另可从同源页面向 `POST /api` 提交 `{action, data}` 并携带成员 Bearer 凭据。本机管理员的开户、签发代理和撤销操作不对 HTTP 开放。业务统计、规则历史和复核均可通过工作台查询。未受保护范围沿用团队成员权限。受保护范围的读写、审批及导出按成员或部门授权，代理还受其责任人的当前权限制约。成果文件由原系统保存，工作台保存定位符和人工声明，不能证明用户在外部系统阅读或修改过文件。

## 验证与当前边界

[本次实际研究的复核账本](research/bridge-research-trial.json)记录了两位软件成员对论文附录和开源附录的实际复核，另有一份适用其他规则的计数表。论文附录确认仍成立，开源附录修改了三个源码引用，两项均已结案。这里验证了直接使用关系和结论留存。[双标签页复演](research/replay-workbench.py)另覆盖撤回后的二次复核。[界面截图](research/bridge-workbench-example.png)来自自动化浏览器。

旧截图和复演数据对应当时的表单。新版的[两成员协作复演](research/replay-shared-draft.py)使用带案例的正式提案，[规则治理复演](research/replay-knowledge.py)展示来源冲突和判定结果。

工作台同时覆盖直接使用和明确登记的同范围派生关系。在“成果与派生”登记不同版本的交付，为下游版本选择实际使用的上游成果；变更时复核单会显示影响类别、责任人和一条可回查的证据路径。发布或撤回时可选“仅对未来生效”，历史成果不会新增复核单。[实际浏览器画面](research/indirect-impact-workbench.png)展示了两种影响。未登记的口头转述、跨范围衍生和自由文本的间接影响仍无法自动判断。真人验收采用两份难度配对的真实工单，两名成员交换使用共享文档和工作台的次序，记录找出的结果、漏报、误报、复核时间及未登记使用。将人工金标准与系统清单逐项比较。两个软件账户的运行数据不能代替真人效率实验。

[论文选型](research/bridge-papers.md) · [12 项开源实现](research/bridge-oss.md) · [权限设计与验收范围](research/security-baseline.md)
