# 协作草稿和外部作业

本模块把多人草稿留在同一规则账本，并为需要隔天继续的外部交付保存进度。普通团队使用现有浏览器工作台或 `org act`。只有需要与远端服务交换时才配置工作器。

## 多人编辑与送审

在界面建立带范围、规则编号、正文和来源的草稿。两个成员从同一修订开始，一人改正文、一人改来源时，保存会合并两个字段。若两人都改了同一个字段且内容不同，返回该字段的旧值、当前值、第二人拟提交的值以及新的修订号。第二位编辑者核对后以当前修订号提交组合后的内容。没有冲突的修改才进入新修订，数据库保留提交者和每版原文。正文作为一个整体字段处理，系统不会替成员自动合并同段文字。

| 在 `org act` 后使用的动作 | 数据与结果 |
|---|---|
| `draft-create` | 传 `draft, rule, scope, base, text, source`，可加 `gov`。草稿 ID 在团队中唯一。返回修订号、编辑者、正文和来源。 |
| `draft-edit` | 传 `draft, revision, changes`。changes 可包含 text、source、base、gov。返回新修订或 `conflict:true` 与冲突字段，重送相同修改不新增无效版本。 |
| `draft-submit` | 传 `draft, revision`，修订待审治理版时传 `reason`。可先存没有治理材料的草稿，正式送审前须在 gov 填入已登记的原文证据、适用案例、范围外案例和判定政策。只可送审当前修订，重复送审同一冻结版返回同一规则版本。审核仍走同一 `publish` 入口。 |
| `view` | 草稿列表展示当前修订、冻结的规则版本及编辑者。查看当前项目的权限在每次操作时核对。 |

在首次送审后继续改写，旧冻结文本保留，不能以旧版审批发布本次的新文案。治理草稿的 `gov` 包含登记过的证据、案例和判定政策，按[组织工作台](ORGANIZATION.md)的治理入口解释。旧治理版有待裁决的异议时，可继续编辑草稿，异议须由有权的独立审核人处理；重新送审时原提案人填写修改理由，再以新冻结版重新审核。编辑一名成员已生效的版本时，在新版本发布前仍按旧版工作。

## 把一个外部服务绑定到一个本地项目

以下命令从仓库根目录运行。先按[组织工作台指南](ORGANIZATION.md)准备本机账本并登录成员。真实作业会在你指定的服务产生写入。仅访问本地工作台不会启动工作器。

```powershell
$db = Join-Path $env:LOCALAPPDATA 'ContextBridgeOrg/team.sqlite3'
python app/org_workflow_worker.py --db $db bind design release paperclip https://paperclip.example.org <company-uuid> --token-env BRIDGE_DESIGN_PAPERCLIP_TOKEN
python app/org_workflow_worker.py --db $db bind design release openlineage https://lineage.example.org design.release --token-env BRIDGE_DESIGN_LINEAGE_TOKEN
```

用实际主机名、Paperclip 公司 UUID 和指定的 OpenLineage namespace 替换示例。只有宿主能设置绑定，HTTP 调用者不能传递目标网址。每个有凭据的绑定使用专用环境变量名，运行工作器的进程从自己的环境取得实际密钥。按团队、项目、提供方、端点和外部空间锁定变量名；将先前的同一个变量指派给不同空间会被拒绝。更换端点时另设变量，原绑定版本的未执行作业不能自动改投新地址。

单端点运行时 Paperclip 可使用 `BRIDGE_PAPERCLIP_TOKEN`。指定变量为 `BRIDGE_DESIGN_PAPERCLIP_TOKEN` 时，若上游代理身份需要当前运行的 `X-Paperclip-Run-Id`，使用配套的 `BRIDGE_DESIGN_PAPERCLIP_RUN_ID`。OpenLineage 可显式 `--anonymous`；未指定凭据槽时，它在绑定当下选择已设置的默认槽或匿名模式。固定 HTTPS 端点不跟随重定向，HTTP 明文仅限回环地址。不同数据库或不同主机上的服务还需分别隔离宿主进程环境。

## 接收并保留来源

**Paperclip。** 给本机工作器 `BRIDGE_MEMBER_TOKEN`，用 `pull release <issue-uuid>` 读取固定端点的 `GET /api/issues/{id}`。核对请求的工单 ID、本地项目与远程公司，保留原 JSON、远端更新时间及接收身份。同一版重复读取不生成第二条证据，版本标识相同但内容不同会提示冲突。随后收到 404 时，仅把曾观察到的工单标为不可取得，仍能从工作台打开此前保存的版本。404 本身不能区分删除与可见权限改变。

**OpenLineage。** 本地接收器可以直接接受原生 OpenLineage HTTP transport。运行：

```powershell
python app/org_workflow_worker.py --db $db receive design release --port 8766
```

将有权生产者的 HTTP transport 指向 `http://127.0.0.1:8766/api/v1/lineage`，以 Bridge 本机成员 Bearer 认证，发送不加包装的 RunEvent。程序只接受同团队、拥有该范围写权限的成员和配置的 job/dataset namespace。标准事件的首次接收返回 201，重复内容返回 200；一次运行的开始和完成各留一笔。生产者如果需要投递跨 namespace 的数据集，需先设计相应授权，当前受限接收器不会自行放宽范围。

两个提供方也都可由成员向工作台的 `workflow-import` 提交 `{adapter,scope,record}`。这种记录标为 `member_submission`；通过 Paperclip 拉取的是 `authenticated_pull`，通过 OpenLineage 接收器的是 `authenticated_push`。外部资料仅作为来源，未自动替人发布规则、登记实际使用或给成果构造依赖边。

## 发出作业并在中断后恢复

1. 在本项目的成果中实际登记使用某条生效规则。提交 `workflow-enqueue`，字段为 `key, adapter, rule, version, scope, task, result, external_id`。Paperclip 的 external_id 填工单 UUID，OpenLineage 填外部 job 名。key 由业务方命名，例如 `report042-v2-send`，相同操作重送复用同一 ID，同 key 不同操作拒绝。
2. 由宿主执行 `python app/org_workflow_worker.py --db $db run <ID>`。也可执行 `drain --limit 20`，本次最多处理 20 项已到时间的作业，随后退出。若须在运行中自动接收新作业，显式运行 `python app/org_workflow_worker.py --db $db work --limit 20 --interval 30`。它在前台等待，每批最多 20 件，空闲或批次结束时等待 30 秒，Ctrl+C 可停止。重新启动会按账本状态继续，跨天不必手动逐批执行。没有注册后台服务或系统计划任务。
3. 每次实际发送前检查成员仍有效、项目写权限、所需代办审核权限、原签发凭据、当前规则版本、实际使用凭证、绑定版本和作业期限。即使绑定/规则名称没变，重签成员口令或撤销项目授权也会使旧作业变为 blocked。审批和本地写权限与网络发送在同一账本写事务内顺序处理，这适合同机低并发工作器。
4. 连接未建立、尚未发送请求时可按退避时间重试；最多 8 次尝试，默认作业 7 天后过期，入队可指定未来 30 天内的 Unix 秒数 `expires_at`。正在发送会留下 30 秒的领取记录。如果工作器在远端可能已接收后退出、租约过期、写请求返回不确定的 5xx 或丢失响应，系统转为 `uncertain`，不会盲目重发。
5. 核对远端评论 ID 或 OpenLineage run 的具体阶段。确认已有远端业务效果时执行 `reconcile <ID> accepted --evidence "<回执或检查记录>"`；确认该阶段确实没有到达时使用 `verified_absent` 并再次运行。非不确定状态不能用此命令覆盖。已被禁止或过期的作业如需再发，应由有权限的成员按最新版本另建业务作业。

Paperclip 出站在发评论前会从已绑定端点再读一次目标工单，检查公司及 ID，随后提交评论正文和稳定的 `clientRequestId`。上游会为符合条件的 board 用户查找既有回执，不能假定所有代理身份或服务版本都提供相同保证。Bridge 自身的领取、回执和业务键负责本地去重。OpenLineage 出站将这次资料交付表达为一个 job run，同一个 run ID 先发 START、保存其回执、重新验权，再发 COMPLETE、保留结果数据集。两步分别可恢复；若第二步前授权失效，远端可能只留有 START，须由有权操作者处理。本地数据库和任意第三方服务之间没有共享事务。

## 一手接口与已观察到的行为

- [Paperclip 工单及评论文档](https://docs.paperclip.ing/reference/api/issues/)与[固定提交的实际评论路由](https://github.com/paperclipai/paperclip/blob/fc09515c7e0fd0fd8245d30055eb92ab23d499b2/server/src/routes/issues.ts#L20069-L20080)说明发送位置。其[同一用户的请求 ID 回执](https://github.com/paperclipai/paperclip/blob/fc09515c7e0fd0fd8245d30055eb92ab23d499b2/server/src/routes/issues.ts#L20190-L20205)和[201 评论响应](https://github.com/paperclipai/paperclip/blob/fc09515c7e0fd0fd8245d30055eb92ab23d499b2/server/src/routes/issues.ts#L21206-L21212)可直接核对。Bridge 使用普通评论操作。
- [OpenLineage 官方 HTTP 交互示例](https://openlineage.io/getting-started/)展示 START、COMPLETE 和接收路径。[固定提交的 1-0-5 正式 Schema](https://github.com/OpenLineage/OpenLineage/blob/7c35f47fd95a95692e8877502276d39b8c48f1a5/website/static/spec/1-0-5/OpenLineage.json)实际用 `$defs/RunEvent`。本次捕获的两条出站消息都已通过该 JSON Schema 的 Draft 2020-12 校验。
- [本轮业务测试](../tests/test_org_workflow.py)使用临时 SQLite 和真实本机 HTTP 连接，覆盖草稿合并与冲突、冻结后重新审批、治理异议不能绕过、双向消息、外部资料消失、两团队密钥隔离、许可变更、隔天重试、重试上限、崩溃后不重复写入和分阶段核对。附有[官方客户端复演](research/replay-openlineage-sdk.py)：openlineage-python 1.53.0 和 Bridge 工作器分别向隔离的本机接收器送达 START/COMPLETE，共保存四条 RunEvent，未产生任何推断的使用记录。测试中的 Paperclip 收端模拟公开接口，未用企业凭据向线上平台发评论。实际平台部署需用相应版本、凭据与网络联调。
