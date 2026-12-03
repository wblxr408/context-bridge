# ContextRail 和 Context Bridge 技术调研与首版交付

2026 年 12 月 3 日。两份作品的贡献可以各用一个可观察的动作来说明。Rail 在有限预算里选出本次任务仍然有效的原文，并让下一会话按坐标回读。Bridge 让团队发布一条有依据的规则，并且在规则改变时找回用它做过的交付和责任人。分别用模型任务结果、组织业务记录检验，不共享一份成绩。

**后续实现进度**见[Bridge TODO](../ORGANIZATION_TODO.md)和[Rail TODO](https://github.com/wblxr408/ContextRail/blob/feat/evidence-memory-consolidation/EVIDENCE_MEMORY_TODO.md)。以下缺口与实验数字记录的是首轮基线；间接复核、未来生效和双人试用工具已有后续实作。

## 从现有不足开始

| 先补的缺口 | 此前已有什么 | 本轮做到哪一步 | 余下的证据或实现 |
|---|---|---|---|
| Rail 找不到措辞不同的依据 | 主线已有 FTS5/BM25、语义规划接口、结构分块和依赖组，默认排序依赖词项和标签 | 可选本地多语向量与词项融合，交叉编码器重排；重新校验可读范围后交付 | 扩大到真实中英混合工单，固定候选 K 单独消融召回、重排和拒答 |
| Rail 在新会话重用过时经验 | 已有版本化原文、带来源的任务状态、摘要证据与历史简报 | 离线只接纳有唯一完整原文行支持的现行记录；装包再核对源版本、过期和替代关系 | 自然语言冲突、多来源例外、超过近期窗口的记录仍可能漏掉。没有自动从任意日志抽取、确认新规则的能力 |
| Rail 返回了正确资料，模型仍执行错 | 原评测包含结构化消融与模型脚手架 | 完成六题十二调用的成对实测，将“原文入包”和“按规则做对事”分开计分 | 有两题即使版本正确仍选择错误动作。需要业务终态评分、条件与例外共同装包，以及真实输入 token 用量对照 |
| Bridge 的个人经验缺少组织发布程序 | 独立仓库已有 Markdown 事实历史、知识页、混合检索和 checkpoint；Rail 中的 Bridge 面板已有要求版本浏览和交接回执 | 独立团队、成员、提案、不同成员审核、生效范围、版本与撤回；提供浏览器工作台、CLI 及受托代理入口 | 仍是回环服务与本机账户，跨机器 SSO、部门间授权、公开部署均未实现 |
| Bridge 查不到哪些交付需要复核 | 知识页陈旧标记与接收者回执已存在，回执说明接收者确认过哪些要求 | 精确关联规则版本、任务、执行者和结果；发布或撤回派生复核；结论依然成立时延续新版本依赖 | 未登记的使用无法自动找回，结果之间的间接影响、只对未来生效的修订、产物内容冻结尚未实现 |
| 组织协作收益没有真实用户证据 | 产品文档此前以个人任务连续性为主 | 双标签页回放完整流程，两名独立软件成员对本次真实调研交付各做了一次复核 | 尚无两位真人的计时、独立金标或对照结果。两名软件成员的使用记录在产物形成后补登记，不能据此估计漏记率 |

现状以 [Rail 主线 0ea94749](https://github.com/wblxr408/ContextRail/tree/0ea947498d0eec0ad80b2edfe4060e97a55f267c)、[Bridge 主线 02a549e](https://github.com/wblxr408/context-bridge/tree/02a549eb1c2b4c2874bde478d6b2821e097efc33) 为开发基线。本机另有个人记忆检索、token 质量优化、Otari 研究台等专项分支，主线结论不外推为所有本地实验都缺这些机制。未把旧专项记录计入本次分支验收。

## 查了哪些研究

- [Rail 的十篇正式论文和源码映射](https://github.com/wblxr408/ContextRail/blob/789b204e/research/context-memory-literature.md)覆盖双编码检索、列表重排、条件压缩、多跳检索、长期记忆更新、上下文充分性和交互评测。每条附正式来源、可接的代码位置及可独立验证的指标。
- [Bridge 的十篇正式论文和选型依据](bridge-papers.md)覆盖协作审议、规则治理、数据版本、使用溯源、权限和企业工作流。近期工作含 ACL 2026 的 COMPASS、EMNLP 2026 的 SOPBench 和 ICML 2026 的 EnterpriseOps-Gym。
- 对 2019–2026 年 [ACL Anthology](https://aclanthology.org/venues/acl/) 中 ACL、EMNLP、NAACL、EACL、AACL 的可识别主会长文、短文或合并主卷，对目录内条目进行了全量题名和可用摘要筛选。[44 卷清单](acl-screen-coverage.tsv)共 **23,591 篇**，其中 23,438 篇有摘要，两个主题词组命中 [200 个不同候选](acl-screen-hits.tsv)，Rail 179、Bridge 21。记录不含论文原文；[复跑脚本](screen_acl.py)列出了固定 XML 修订和实际检索词。
- 2024–2026 年的 ICLR、NeurIPS、ICML 从正式论文集按标题扫描，8 个可得卷共 **34,122 个条目**，Rail 命中 81 个不同题名，Bridge 命中 13 个。检索时 NeurIPS 2026 未在正式论文集索引列出，记为不可用。见[逐卷覆盖](ml-title-screen-coverage.tsv)、[候选](ml-title-screen-candidates.tsv)、[完整题录](ml-title-screen-all.tsv)和[复跑程序](screen_ml_titles.py)。
- 另逐卷扫了 [PVLDB](https://www.vldb.org/pvldb/) 第 9 至 19 卷的 3,513 条目录标题，有 21 条命中 Bridge、7 条命中 Rail；另一个 ACL 标题筛选与上一项存在重叠。[覆盖](conference-search-coverage.tsv)和[候选](conference-search-candidates.tsv)保留原数，不与前一项相加。
- 用会议出版页和作者正式稿核对入选项目，再用作者仓库确认软件入口与许可。主清单排除了 workshop、Findings、仅预印本和产品文章，PVLDB 使用会议对应的正式研究卷。目录全扫是指定卷的覆盖；标题、摘要关键词仍会漏掉同义写法，人工追溯补入领域奠基论文，不能证明全球研究已穷尽。

## Rail 怎样借鉴 Claude 和 JevRSI

截图来自 Anthropic 的 [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory)。可借鉴的是四个职责：保留可回放的原始日志，会话内记录带来源的笔记，会话间将材料整理成可查的结构，下个会话只预加载少量材料。[Claude Code 的产品说明](https://code.claude.com/docs/en/memory)另外说明，启动时读取自动记忆入口的前 200 行或 25 KB，以先达到者为准，细分文件按需读。原图没有证明所有 Claude Code 客户端默认自动运行图中的离线流程。

[JevRSI 固定提交](https://github.com/usail-hkust/JevRSI/tree/825a4e83e6c6805c7b7255d514e62b3668a20a76)提供另一种分工。它先判断适用场景和可用资格，再排序候选；其 BM25 排序并非直接乘以成功率。Rail 先做能确定性验证的部分：在离线阶段筛出处、在请求路径筛范围和现行版本，再用完整条目的真实字节成本做 0/1 背包选择。利用成功/失败结果改写经验仍待独立验证。即使单条原文准确，分散在其他段落的例外仍可能漏掉。

[实现与使用](https://github.com/wblxr408/ContextRail/blob/789b204e/EVIDENCE_MEMORY.md) · [六题模型实验](https://github.com/wblxr408/ContextRail/blob/789b204e/research/memory-consolidation-pilot/REPORT.md) · [多语检索实验](https://github.com/wblxr408/ContextRail/blob/789b204e/research/local-hybrid-retrieval.md)

## Bridge 怎样支撑多人和代理

先让人和代理有独立身份，确定谁能看到哪些规则、谁能发布、谁为某个结果负责。再保留“规则版本 → 任务 → 结果”的使用关系和不可覆盖的发布历史。基础关系已用 Python 与 SQLite 实现。没有为两人规模部署额外的知识图谱、工作流集群或组织身份平台。实际产物仍由原系统保存，当前账本信任宿主，不提供防管理员篡改的日志。

[十二个开源项目的源码、许可与接入代价](bridge-oss.md)中，最直接的三个参考是 Paperclip 的组织审批、Wagtail 的按修订重审和 Python PROV 的使用与派生表达。需要对接已有组织时，先补现有工单 ID、成员身份和成果定位，再据具体需求选择 Keycloak/OpenFGA、OpenLineage 或 Temporal。执行者和成果可追踪之后，多个代理才能对同一团队负责。[权限基线逐项判断](security-baseline.md)列出了已实现的控制和当前不涉及的协议特性。

[本机运行指南](../ORGANIZATION.md) · [软件成员实际复核账本](bridge-research-trial.json) · [工作台截图](bridge-workbench-example.png)

## 进一步优化，以及什么结果能说明值得做

| 顺序 | 动作 | 判定依据 |
|---|---|---|
| Rail 1 | 复盘六题里的包裹和印刷决策错误。在相同任务中只改变条件、例外与数据的排列和封装，执行器独立核查最终动作。 | 同一模型、预算、工具下分别报告最新要求遵从率与业务终态正确率；分开列出缺证据、错误选择和计算错误。 |
| Rail 2 | 固定较强基线和开发集，用中文改写、同名标识符、已撤回要求、无答案查询以及超预算证据组比较词项、向量、混合、重排。 | 冻结候选 K、报告 Recall@K、nDCG、完整证据组入包率、拒答误差、P95、离线成本和实付 token。预算曲线用固定 tokenizer 并等额分配输入上限。 |
| Rail 3 | 当能区分“材料已交付”和“确实用到”后，再试 JevRSI 式使用反馈，先让失败触发复核。 | 按项目和时间隔离未见任务，比较修订前后未来任务的净改善、误删有效经验次数和恢复成本。 |
| Bridge 1 | 请两位真实成员各完成一份会产生正式交付的任务，用共享文档与工作台交叉配对，独立标注哪些结果应复核。 | 查全率＝找对数/人工认定受影响数，查准率＝找对数/实际列出数。保留漏报、误报、未登记使用和计时，分母为零记不适用。 |
| Bridge 2 | 在真实漏报里区分“没登记直接使用”和“通过上游结果间接使用”。前者接交付事件，后者补结果到结果的显式派生边；同时支持仅向未来生效的修订。 | 比较拉取旧版直接使用、递归查派生和人工金标，返回完整路径。仅相似、没有使用证据的结果单列为候选。 |
| Bridge 3 | 当跨设备多人试用成为瓶颈，接组织身份系统，增加项目级 ACL、代理凭据到期、持久存储备份恢复，再考虑跨团队推广。 | 成员撤权在所有查询生效，旧凭据不能恢复；无授权代理无法跨项目读取；从备份恢复后复核队列、责任人和历史仍一致。 |

## 参赛时各演示什么

[2026 人工智能实践赛页面](https://jsjds.blcu.edu.cn/gsjs1/njd1jsq.htm)要求有可演示的实现。Rail 适合现场用一条新指令替代旧指令，让观众看到模型能获得哪些材料、漏了什么，再展示配对任务结果。[2026 管理信息系统页面](https://jsjds.blcu.edu.cn/gsjs1/jnjsq.htm)强调查询、统计和信息管理。Bridge 适合让两位成员现场提出、审核和使用规则，再修订并反查具体结果。这两个链接描述的是 2026 届；下一届的类别与提交要求须以届时公告为准。
