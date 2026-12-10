# 四套检索器怎样找回一条经验

以“上一次核对发票金额失败在哪里”为例。四套入口的检索单位、排序依据和反馈信号各不相同。下表和示例记录合流前的实现，便于核对后续改动。

| 入口 | 搜索对象 | 排序信号 | 用户能拿到什么 |
|---|---|---|---|
| 个人记忆 recall | 准入后的笔记与段落 | 词面、段落语义、图邻居、交叉编码重排 | 笔记、段落、命中原因、来源 |
| WikiTrace recall | 同一团队和作用域的已编译任务 | 查询与任务标题的相似度 | 推荐任务及其成败，另附洞见；可沿轮次找原文 |
| MemEvolve provider / native_read | 由选定 provider 写入并维护的记忆 | 声明式字段权重，或指定原生 provider 自己的读取策略 | 声明式路径给出任务，原生路径可给 provider 生成的记忆正文 |
| CoEvo recall / begin | 当前作用域内的任务图 | 稠密、关键词、时间关系、学习出的路由和节点效用 | 暴露的任务、命中通道、路由；begin 还能接收事后反馈 |

## 个人记忆

先按项目、有效状态、准入、时间与元数据筛选，并在分页前按 permalink 去重。普通词查 FTS5；引号、布尔表达式以及自适应模式辨出的路径、标识符走精确词面分支。语义分支用多语言 MiniLM 检索段落。混合模式将两份排名按倒数排名融合，每路第 r 名贡献 1/(60+r)，再从前三个种子沿可见笔记关系扩展。可用时，BGE 对有限候选做交叉重排。自适应模式在词面证据充足时跳过模型，对弱查询才补语义候选。返回前重新校验来源版本。这套最适合从“金额核对”找回措辞不同、但内容相符的原文。[优化分支实现](D:/ContextRail/.context-rail/worktrees/context-bridge-optimization/app/memory_runtime.py)

## WikiTrace

输入是带 success 或 failure 的任务、结果和原始轨迹。compile 将分析和可选洞见定位到具体轮次，index 给洞见分配 ID。原实现默认比较查询与任务标题，使用词和字符二元组余弦；显式提供查询向量或配置外部嵌入后改用向量余弦。推荐列表取前三个任务。旧入口还会枚举整个已编译集合的洞见，所以“洞见出现在响应中”和“该任务排进前三”是两件事。能从洞见回到 compilation、原始轮次和文件位置，适合查明当时的失败依据。[编译与检索](../app/org_memory_runtime.py) · [三层证据渲染](../app/org_wikitrace_native.py)

## MemEvolve 的两个实现

声明式 provider 先由 write 选择 task、result、analysis、guideline、applicability、raw 等字段，再按 index 配置分词、取字元二元组或兼用。manage 控制去重与成败顺序，read 为各字段相似度加权，再按 limit 返回。相同查询可以因候选程序更重视 result 而把失败任务排到前面。evolve 对历史反馈中的相关任务评估、变异和选择程序。[声明式实现](../app/memory_evolution.py)

native_read 在隔离的 EvolveLab worker 中运行指定 provider。native_write 可保存其记忆库快照与已消费的轨迹数，以供下次接续；检索由该 provider 实现。all-MiniLM-L6-v2 是部分 worker 配置的模型，不能据此断定所有 provider 都进行了向量搜索。原生进化用前半反馈做诊断、候选生成和初评，后半做最终比较，同时记录质量、token 与用时。适合回答“更换写入或读取策略，对真实任务到底有没有帮助”。[原生 worker 与评估](../app/org_native_evolution.py)

## CoEvo

先由路由产生稠密查询、稀疏条件等检索输入，然后从任务图的稠密、稀疏和时间关系中选择候选。路由器计算稠密与稀疏的混合权重。recall 取当前估计，begin 在路由训练阶段会采样，并记录本次实际暴露的条目。finish 接受成败与奖励；路由阶段更新权重，记忆阶段按暴露与效用分配信用并更新图。一次查看本身没有成功标签。适合研究“哪种路线、哪些旧案例帮助完成了后续任务”。[组织入口](../app/org_coevo.py) · [该版本的检索与更新](https://github.com/wblxr408/ContextRail/blob/2b604157dc2240bce110bb5b7ac5824303f7f34a/contextrail/coevo.py)
