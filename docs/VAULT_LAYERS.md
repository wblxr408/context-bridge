# 工作台的分层知识库

成员进入工作台后可以选择项目常用、规则与偏好、项目知识、跨项目方法、案例与证据。另有历史版本和复看队列。主库保管笔记正文和作者声明；工作台现有 SQLite 账本保存按结论生成的版本、来源段落、原关系类型与个人使用记录。打开卡片可以核查原句、来源版本和关联方向。

## 构造和更新

工作台宿主使用 `app/vault_build.py`。参数是现有账本 `--db`、Basic Memory 索引 `--source-db`、团队 `--team`、Basic Memory 项目 `--source-project`、宿主维护的提炼设置 `--settings` 和现有 capture_sanitizer 所在目录 `--sanitizer`。导入在源数据库的只读快照上进行。目标事务同时发布结论、历史和关系；失败会回滚。成功绑定后，本机直连审核人可点击 **同步原库**。目录和源数据库路径由宿主设置。

原始观察被拆成带类型的结论。结论正文改变时创建版本；源库仅重排观察编号或更新段落位置时保留未变结论的采用记录。被替代的内容进历史，带缓存声明的知识页进入待核对。与项目资料都不吻合的作用域留作待定。设置中的 `projects`、`aliases`、`scope_tags` 可分别纠正具体来源、项目别名和有证据的目录误归类。原权限范围与归入的项目同时参与授权。

一条方法可由主库 Markdown 维护。把明确授权读取的笔记路径放进宿主设置 `method_notes`；笔记使用“判断方法”“适用边界”两个二级标题，`catalog_synthesis` 元数据声明稳定 id、检索词和由 **来源标识 + 原文引句** 组成的依据。重建会逐项核对。旧来源仅能作为明确指定的历史案例。新增第二个项目名称或复制同一笔记，不能替代独立的适用证据。机器可用 `schemas` 所列问题和机制条件在新项目中发现案例，结果以候选身份展示。正文、适用边界和证据状态都可从详情查看。成员阅读候选不会把它自动提升为硬规则。

## 20 项来源与实际接入边界

旧工作台的使用记录也标明来源。由笔记观察生成的条目显示“由笔记观察导入”，人工登记的任务显示“已登记任务使用”。能追溯至普通关联的间接复核标出原始关系类型，旧导入器生成的固定确认语也标明来源。原复核单据和结论正文保留。

GitHub REST API 于 2026-12-09 返回下列 star 数。每个数字链接到相应仓库的元数据。

| 开源来源 | GitHub stars | 工作台里的实际行为 | 使用方式 |
|---|---:|---|---|
| [OPA](https://github.com/open-policy-agent/opa/blob/main/v1/rego/rego.go) | [12,577](https://api.github.com/repos/open-policy-agent/opa) | 配有触发条件的规则在已匹配的项目和操作输入上求值，独立于热度；复用工作台发布规则已用的 `org_knowledge.judge`。 | 复用宿主确定性求值。此路径没有启动外部 OPA 服务。 |
| [Backstage](https://github.com/backstage/backstage/blob/master/packages/catalog-model/src/entity/Entity.ts) | [35,003](https://api.github.com/repos/backstage/backstage) | 详情生成带 apiVersion、kind、metadata、spec、owner 的 Resource 文档。导出成员作为目录资源负责人。 | 可复制的目录实体格式；需要使用者自行导入对应目录。 |
| [Caffeine](https://github.com/ben-manes/caffeine/blob/master/caffeine/src/main/java/com/github/benmanes/caffeine/cache/FrequencySketch.java) | [17,959](https://api.github.com/repos/ben-manes/caffeine) | 近 90 天按不同任务计算采用频率，排序权重每 30 天衰减，饱和上限 15。读取、历史导入和复核都不会产生采用。 | 本地精确事件计数与老化，未部署 Java 缓存。 |
| [Logseq](https://github.com/logseq/logseq/blob/master/src/main/frontend/components/reference.cljs) | [45,836](https://api.github.com/repos/logseq/logseq) | 每条结论可导出含 `id::` 与 `((UUID))` 的块；详情同时显示笔记的入向、出向关系。 | 可复制的 Markdown 块格式。 |
| [DataHub](https://github.com/datahub-project/datahub/blob/master/metadata-models/src/main/pegasus/com/linkedin/dataset/UpstreamLineage.pdl) | [13,062](https://api.github.com/repos/datahub-project/datahub) | 一张方法卡的每个支持项指向一份来源的具体观察或段落。普通 `relates_to` 只用于浏览；失去必需引句后方法退出当前视图。 | 适配细粒度来源关系，保存在本机 SQLite。 |
| [Joplin](https://github.com/laurent22/joplin/blob/dev/packages/lib/services/RevisionService.ts) | [57,536](https://api.github.com/repos/laurent22/joplin) | 当前结论与历史修订分开，重查能看到指定版本当时依据。 | 本地修订表和当前版本唯一索引。 |
| [LlamaIndex](https://github.com/run-llama/llama_index/blob/main/llama-index-core/llama_index/core/node_parser/relational/hierarchical.py) | [53,204](https://api.github.com/repos/run-llama/llama_index) | 结论带来源文档、子段落和原句。可从方法下钻到原段落，再按来源找回其他结论。 | 适配父子节点关系；以原始 observation 和 Markdown 段落作为叶节点。 |
| [Graphiti](https://github.com/getzep/graphiti/blob/main/graphiti_core/edges.py) | [33,412](https://api.github.com/repos/getzep/graphiti) | 记录入库与替代时间，保留有方向的来源关系；区分来源更新时间与本机版本时间。 | 本地时序版本；历史卡的时间表示工作台观察时间。 |
| [Mem0](https://github.com/mem0ai/mem0/blob/main/mem0/memory/main.py) | [70,245](https://api.github.com/repos/mem0ai/mem0) | 成员、项目、真实任务分别绑定。跨项目候选及其来源按每个来源的项目权限过滤。 | 适配显式作用域过滤，沿用宿主成员授权。 |
| [Anki](https://github.com/ankitects/anki/blob/main/rslib/src/scheduler/fsrs/memory_state.rs) | [33,373](https://api.github.com/repos/ankitects/anki) | 成员可选“需再看”或“已掌握”；独立维护复习日期与稳定度，用 FSRS-4.5/5 的保持率曲线排序过期复习。 | 采用保持率公式与个人复习状态；间隔更新是本地简化策略，未训练 FSRS 参数。 |

| 论文 | 落到本次功能的部分 |
|---|---|
| [Stuff I’ve Seen，SIGIR 2003](https://www.microsoft.com/en-us/research/publication/stuff-ive-seen-a-system-for-personal-information-retrieval-and-re-use/) | 结合项目、原文、任务采用记录重找知识。 |
| [GrayArea，CHI 2009](https://www.microsoft.com/en-us/research/wp-content/uploads/2016/02/CHI2009-Bergman-GrayArea.pdf) | 日常视图折叠历史，证据与版本仍可找回。 |
| [ARC，FAST 2003](https://www.usenix.org/conference/fast-03/arc-self-tuning-low-overhead-replacement-cache) | 普通知识排序区分近期和多次采用；此处没有实现 ARC 缓存置换。 |
| [Accelerating Innovation Through Analogy Mining，KDD 2017](https://www.kdd.org/kdd2017/papers/view/accelerating-innovation-through-analogy-mining) | 用共同问题和判断机制在跨项目案例中找对应，条件须在同一句内满足。 |
| [ExpeL，AAAI 2024](https://ojs.aaai.org/index.php/AAAI/article/download/29936/31635) | 把案例与可复用的判断步骤拆开，保留适用边界与每个案例的证据类型。 |
| [Provenance Semirings，PODS 2007](https://www.cs.ucdavis.edu/~green/papers/pods07.pdf) | 支持项须联合成立。相关关系可导航，没有被当作使用或影响证据。 |
| [Generative Agents，UIST 2023](https://doi.org/10.1145/3586183.3606763) | 经历、提炼结论、近期采用和任务相关性各自有表达。 |
| [RAPTOR，ICLR 2024](https://proceedings.iclr.cc/paper_files/paper/2024/hash/8a2acd174940dbca361a6398a4f9df91-Abstract-Conference.html) | 可在方法、项目结论和原段落之间切换抽象层次，不依赖模型递归摘要。 |
| [HippoRAG，NeurIPS 2024](https://proceedings.neurips.cc/paper_files/paper/2024/hash/6ddc001d07ca4f319af96a3024f6dbd1-Abstract-Conference.html) | 跨项目保留并沿有类型的实际关系导航；本次实现一跳导航，不声称复现个性化 PageRank。 |
| [LongMemEval，ICLR 2025](https://proceedings.iclr.cc/paper_files/paper/2025/hash/d813d324dbf0598bbdc9c8e79740ed01-Abstract-Conference.html) | 用知识修订、证据缺失、跨项目支持和无法确定使用频率等业务场景检验行为。 |

执行入口为 [来源同步](../app/vault_build.py)、[检索与采用](../app/vault_catalog.py) 和 [工作台操作](../app/org_vault_ui.js)。行为用例在 [分层知识库用例](../tests/test_vault_layers.py)。工作台导出格式已通过本地生成验证，外部 Backstage 和 Logseq 实例未参与端到端验收。
