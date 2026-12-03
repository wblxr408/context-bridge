# Context Bridge 的十篇正式会议论文与接入优先级

调研日期为 2026 年 12 月 3 日。Bridge 最值得先做的是把一项经验变成有证据、适用范围、负责人和生效版本的规则，并在它改变时找回曾经依据它完成的工作。先组合第 2、3、5 篇做出规则修订和影响复核的最小流程，然后用第 9、10 篇的方法判断流程和最终结果。

## 十篇研究如何进入作品

“可接入”指可复用的方法、数据结构或评估设计。表中后两列是针对 Bridge 的设计建议，还没有产生本项目实测成绩。所列均为各领域主要国际会议的正式研究论文，含 VLDB 对应的 PVLDB 研究卷。这里没有把不同学科的会议统一标成某个国内分级。

| # | 论文、场馆与论文证据 | 在 Bridge 中怎么做 | 与什么比较、看什么结果、哪里不能外推 |
|---|---|---|---|
| 1 | Amy X. Zhang 等，[Wikum: Bridging Discussion Forums and Wikis Using Recursive Summarization](https://dspace.mit.edu/entities/publication/89dc7684-ad12-4058-861a-fa9a229f4f1c)，CSCW 2017，系统与用户研究。参与者把讨论逐层整理成可以展开原文的摘要树。 | 成员甲从自己的任务摘取经验，并保留原事件指针；成员乙看到提案时可以展开依据和异议，再决定是否接受。 | 与直接读聊天记录比较，记录乙找对来源的时间和遗漏异议的次数。原研究评估讨论理解，不能说明摘出的内容足以成为团队规则。 |
| 2 | Tzu-Sheng Kuo 等，[PolicyCraft: Supporting Collaborative and Participatory Policy Design through Case-Grounded Deliberation](https://doi.org/10.1145/3706598.3713865)，CHI 2025，系统与两门大学课程的实地研究。[作者团队的研究说明](https://www.hcii.cmu.edu/project/policycraft)描述了用具体案例协商规则。 | 甲提交规则、适用的真实案例及一个范围外的例子。乙对案例独立判断，双方记录分歧，发布时保留哪句话因哪个案例发生变化。 | 对照只有文字评论的提案，收集留出案例上的判定分歧与修订用时。达成一致不等于规则正确，两人的结果也无法外推到整个机构。 |
| 3 | Amy X. Zhang 等，[PolicyKit: Building Governance in Online Communities](https://policykit.org/static/policyengine/pdf/policykit_uist2020.pdf)，UIST 2020，系统论文。它允许对操作及政策自身的变更设置治理程序。 | 把首次发布、扩大范围、修订和撤回分别列为受管理的操作。甲提议，指定审核人乙确认后产生生效记录；退回要留下理由。 | 对照共享文档直接改写，核查未确认提案是否成为可用规则、同一操作是否产生多次发布。论文验证表达能力，没有规定所有团队都必须双人审批。 |
| 4 | Michael Maddox 等，[Decibel: The Relational Dataset Branching System](https://www.vldb.org/pvldb/vol9/p624-maddox.pdf)，VLDB 2016，PVLDB 9(9) 研究论文。研究多人在不同数据版本上工作时的存储与查询。 | 规则标识保持稳定，每版另有不可变标识、父版本、适用范围和有效期。两人从同一版本并行修订时显示差异，在发布时处理冲突。 | 与只留最新正文的条目比较，回答“任务执行当天适用哪版”，并观察两份修改有无静默覆盖。原文比较的是数据集版本存储，首版可直接保留每次发布的完整快照。 |
| 5 | Fotis Psallidas、Eugene Wu，[SMOKE: Fine-grained Lineage at Interactive Speed](https://www.cs.columbia.edu/~fotis/pubs/papers/smoke-vldb18.pdf)，VLDB 2018，PVLDB 11(6) 研究论文。研究输入到输出的正向追踪以及从输出反查输入。 | 任务交付时记录“规则版本 → 任务 → 产物版本”的使用凭证。改规则时正向查受影响的结果，复核者从任一结果反查当时实际引用的版本。 | 对照全文搜规则名，在人工逐项核定的产物上报告直接与间接影响的查全率、查准率及查找用时。原文跟踪数据库执行，规则被放进提示词并不能证明它决定了输出。 |
| 6 | Todd J. Green 等，[Provenance Semirings](https://web.cs.ucdavis.edu/~green/papers/pods07.pdf)，PODS 2007，数据库理论论文。研究如何表示多个条件共同导出结论，以及同一结论存在不同推导。 | 对可以确定性判断的条款保留“必须同时满足”或“具备任一独立依据”的支持关系。删去一个依据后，区分失去全部支持、仍有其他依据、需要人工判断这三种情况。 | 对照“有边就判定失效”的遍历，在人工编写的双依据和联合依据案例中比较误判。只有明确登记的结构化关系才允许自动推断，自由文本和模型推理另行复核。 |
| 7 | Ruoming Pang 等，[Zanzibar: Google’s Consistent, Global Authorization System](https://www.usenix.org/conference/atc19/presentation/pang)，USENIX ATC 2019，系统论文。关系式权限模型处理对象访问与权限变更的一致性。 | 将人或代理与项目、规则、产物之间的成员、维护和审核关系分开。每次读证据、使用规则及批准发布时重新核对授权，确保撤权后的结果页和检索入口都遵守新权限。 | 对照只有页面角色限制的做法，用两名成员变更项目关系前后的业务操作验证；撤权后不能从旧的待办引用读取原文，有权成员仍可复核。论文的 Google 性能数字不适用于本系统。 |
| 8 | Dasol Choi 等，[COMPASS: A Framework for Evaluating Organization-Specific Policy Alignment in LLMs](https://aclanthology.org/2026.acl-long.2139/)，ACL 2026 长文，组织政策评估框架。分别评估允许与禁止的请求。 | 给每次发布的规则保留成对案例，覆盖允许、禁止、范围外和例外情况，标记适用团队及版本。在发布前生成 v1/v2 判定差异，交给审核人确认。 | 对照只测正常任务，分别报告该允许却拒绝和该拒绝却允许的比例。论文评价模型应答，本地权限仍应由服务端强制执行。 |
| 9 | Zekun Li 等，[SOPBench: Evaluating Language Agents at Following Standard Operating Procedures and Constraints](https://aclanthology.org/2026.emnlp-main.936/)，EMNLP 2026 主会，评估论文。用程序分别核对结果、步骤和轨迹。 | 把“甲提议 → 乙确认 → 发布 → 使用 → 变更 → 复核关闭”登记为可检查的状态转换，并保留缺确认、过期使用、复核未闭环的案例。 | 对照只检查最终输出，分别统计任务成功和流程违规，尤其关注“答案正确却使用旧版”。论文测试客服程序；组织何时需要确认仍由团队决定。 |
| 10 | Shiva Krishna Reddy Malay 等，[EnterpriseOps-Gym: Environments and Evaluations for Stateful Agentic Planning and Tool Use in Enterprise Settings](https://proceedings.mlr.press/v306/malay26a.html)，ICML 2026，实验环境与基准论文。以持久化企业状态和可核对的业务结果验证代理。 | 用去标识化的真实工单与交付记录设置两条业务流。每人轮流做提议者与执行者；除了评估回答，还核对结果绑定的规则版本、复核结论和责任人。 | 对照同一批工单用共享文档和表格流转。报告业务终态正确率、未闭环复核数与耗时。论文环境的规模并非参赛原型的最低要求，真实双人试用仍需单独采集。 |

## 检索覆盖与筛选

按“个人经验 → 团队审议 → 发布 → 使用 → 变更影响 → 复核”分解问题后，分别检索了会议和出版者目录（ACL Anthology、PMLR、PVLDB、USENIX、ACM）以及作者机构存档。查询包括 *collaborative / participatory policy design*, *community governance*, *recursive summarization*, *relational dataset branching*, *data lineage*, *provenance semirings*, *consistent authorization*, *organization-specific policy alignment*, *standard operating procedures* 和 *enterprise workflows*。每个入选条目以会议原文、出版社题录或作者正式稿复核。年份表示正式出版年。新旧兼顾的原因是权限和数据溯源的奠基工作仍能解决具体问题，单搜最近的智能体论文会漏掉它们。

另做了有明确边界的会议目录标题筛选，检索结果与覆盖数见同目录的 [目录清单](conference-search-coverage.tsv) 和 [命中条目](conference-search-candidates.tsv)。该部分是可计算数量的候选来源，表内人工检索可以补入标题未命中或未在这些卷中发表的条目。预印本、演示、短评与 workshop 不占十篇名额。VLDB 目录中的非研究条目即使命中也只属于候选，须复核出版类型。未覆盖所有数据源、所有语言与未索引论文，因此不能据此声称找全了全球相关研究。

其他值得后续阅读的材料包括 [Pika（CHI 2024，作者团队）](https://social.cs.washington.edu/pub_details.html?id=pika)，适合规则模板稳定后为非程序员制作表单。与已有三项协作研究的功能重叠，未占精选名额。[Analyzing and Internalizing Complex Policy Documents for LLM Agents（ACL 2026）](https://aclanthology.org/2026.acl-long.767/)适合独立研究规则文档复杂度，首版应先建立使用凭证。[Policy Loopholes in Agent Evaluation（REALM workshop 2026）](https://aclanthology.org/2026.realm-1.98/)对“同一条文允许多解”有启发，发表类型不满足主清单的要求。

## 一次可以真正判断成败的双人实验

选择两位成员各自有权限处理、能留存最终结果的真实任务。让他们各带来一个常见规则和一个容易判断错误的例外，先用现有共享文档做一批，再用 Bridge 做同难度的另一批，两人交换顺序及角色。预先记录每次变更是否追溯既往、适用对象和生效时间。增加一个只影响未来、一个需复核既有结果的变更，避免把所有历史结果一律判错。

由两人先独立标注每件产物是否受影响，分歧保留理由并协商成参考集。系统输出按“已确认使用、仅检索到、来源未登记”区分，另列仍有有效替代依据的结果。计算查全率时用全部人工认定受影响产物作分母，查准率以系统列出的待复核产物作分母，分母为零时记为不适用。报告原始计数、定位耗时、复核完成耗时和未关闭事项，附一条从规则修订追到结果并有人关闭的记录。两名成员的演示能验证通路和暴露遗漏，不能证明大规模组织的平均效率提升。
本次独立目录扫描读取 ACL、EMNLP 2020–2026 的官方 XML（main、long、short 卷）和 [PVLDB 卷目录](https://www.vldb.org/pvldb/volumes/19/)第 9 至 19 卷，PVLDB 去掉 Front Matter 和 Table of Contents。目录共 20,965 条，其中 PVLDB 为 3,513 条。Bridge 标题命中 43 条，Rail 标题命中 201 条；二者是各自的字符匹配结果，不等于最终相关论文数。与总报告其他扫描有范围重叠，不能相加。Bridge 匹配词包括 enterprise、organization-specific（兼容英式拼写与 organization/organizational）、business workflow/process、standard operating procedure、procedural compliance、policy adherence/compliance/alignment/documents、dataset/data versioning、data/query/database provenance、data lineage、collaborative governance、participatory policy、governance、recursive summarization、lineage、versioned data、version control。均按标题大小写不敏感匹配，不限制出版者返回的语言。
