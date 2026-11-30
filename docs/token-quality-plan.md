# Context Bridge：Token、质量与性能优化

状态：执行中。2026-11-30。直接编辑，不创建 OpenSpec。与 ContextRail 的优化使用同一成本与质量口径，分别维护实施清单。

## 目标、版本与原因

目标是减少无效记忆检索、重复注入和前台等待，同时保留当前约束、时序、来源与交接可靠性。继续使用 Basic Memory main、既有监听器和单一模型资源所有者。

仓库基线 c399892（Otari 分支），任务分支 codex/token-quality-optimization；独立工作树开发。运行服务位于 C:/Users/wblxr/.codex/services/engineering-memory，源码比仓库 app 更完整；ContextRail 后续 integration 分支又有 adaptive recall 改进。先作语义收敛，不用旧仓库覆盖服务，也不回退 Otari 功能。

已观察到：

1. recall 在全局锁内扫描笔记、重建词频、枚举向量和关系。query_revision 本身也扫描内容，导致缓存命中仍可能昂贵。
2. Hook 先召回再比较最终 context；重复输入即使最终不注入，已经支付检索成本。
3. 计划任务的外部包装脚本 `C:/Users/wblxr/.codex/bin/engineering_memory_lifecycle_entry.py` 每约 30 秒用 PowerShell/CIM 扫描全进程，超时为 8 秒；当前 listener 源码本身没有这个调用。日志中反复记录 TimeoutExpired。它是已观察的维护故障，不能据此归因全部 UI 卡顿。B03 已移除包装层额外线程，保留原 ResourceBroker 的所属 worker 回收。
4. 空闲工作集清理和前台共享锁可能把低 RSS 换成后续恢复延迟；应按资源所有权和实际压力控制。
5. 保留优秀能力：source-grounded 记忆、scope、版本/冲突治理、延期写入、单模型资源限额、增量 checkpoint 到期处理和收据状态。旧笔记提及的 manifest-hash 问题已由 snapshot_id 路径修复，不重做。

## 实施顺序

| 阶段 | 任务 | 完成条件 |
| --- | --- | --- |
| P0 B01 | 版本收敛 | 对照 repo/app、安装服务、技能脚本与 Rail integration 的实际功能；建立可复现来源和可回退安装过程。 |
| P0 B02 | 增量目录 | 既有 SQLite 中建立派生笔记/FTS/治理/关系索引；监听事件更新，O(1) 单调修订号；返回选中源前验证新鲜度。 |
| P0 B03 | 维护开销 | 默认关闭全进程定时扫描和 blanket EmptyWorkingSet；按已拥有进程、事件与资源压力执行有界清理，不新增守护程序。 |
| P0 B04 | 提前去重与检索路由 | 在 recall 前按任务、源版本、会话代际和已交付范围判断；复用已完成的 lexical-first/adaptive 候选机制；重复请求不重复注入。 |
| P1 B05 | 前台总期限 | 可选 Hook 端到端 2 秒预算，晚到工作取消；字面检索与推理隔离，缩小锁作用域，不等待整个 worker 超时。 |
| P1 B06 | 时间与冲突 | 当前事实、历史事实、更新和弃答分明；保留原文及精确来源，复用已实现治理能力。 |
| P1 B07 | 紧凑接续 | 恢复包含目标、硬约束、当前要求、未完成动作和下一步；普通轮只发 delta，压缩后重置代际；区分 prepared/flushed/understood。 |
| P2 B08 | 后台整理 | 既有监听器合批和预算内整理，只更新受源变化影响的页面；不按每次提示词触发总结。 |

顺序：B01 → B03/B04 → B02 → B05/B06 → B07 → B08。对外 optional deadline/output budget/diagnostics 向后兼容。默认可选注入最多 4 条、约 800 tokens；无 tokenizer 时明确采用 3 KiB 字节上限。硬约束另行保持，不能混入可丢弃预算。

去重键至少包含任务/作用域、会话及 context generation、源事件/版本/范围；失败的交付不能永久屏蔽重试。修订号变化不能把其他任务的数据引入当前缓存。

## 方法来源与复用界限

- [LongMemEval，ICLR 2025 §5.2](https://proceedings.iclr.cc/paper_files/paper/2025/file/d813d324dbf0598bbdc9c8e79740ed01-Paper-Conference.pdf)：保留原文、增加检索键、利用时间信息，分别测索引、检索和阅读错误。
- [A-MEM，NeurIPS 2025](https://papers.nips.cc/paper_files/paper/2025/hash/19909c36f51abc4856b4560aff3d36d6-Abstract-Conference.html)：结构化属性与关联演化放到已有后台事件处理，不新增逐提示词模型调用。
- [Hindsight](https://github.com/vectorize-io/hindsight)：参考 retain/recall/reflect 和多路径召回的边界；复用已有 BM25/向量/关系治理，不引入第二个默认存储服务。
- [SQLite FTS5](https://www3.sqlite.org/fts5.html)：增量全文索引与 bm25；保留现有中文分词/双字特征，不能直接假设默认 tokenizer 等价。

## 安全与验收

应用 A2AB 基线 v1.0 的来源已核对方案，项目效果仍需验证；引用各方案“工程解决方案”“验收办法”：A2AB-03《上下文归属与跨租户隔离》（索引/缓存/返回时的 scope）、A2AB-06《并发状态版本与审批绑定》（源修订与交付 CAS）、A2AB-10《委派环路检测与全链预算》（Hook/队列/模型共用期限）、A2AB-11《中断任务租约与有界资源回收》（取消、锁与已有进程清理）。验证拒绝越界、版本变化、重试一次业务效果、期限耗尽和中断释放。没有新增远程 card/SSE/webhook/多跳委派，其余既有评估继续适用。

行为改动先 RED 再 GREEN，测试消费者效果、拒绝边界和状态转换。运行受影响功能检查；不运行烟雾、文件存在/导入/启动探针、哈希比较、措辞/镜像实现测试。

验收目标不是已有结果：每项目 12 个固定真实场景，旧/新各 3 次；原先正确任务不能新增失败，硬约束覆盖 100%，错 scope/版本和重复业务效果为 0。可选注入 token 至少减少 40%；warm lexical P95 ≤ 1 秒，Hook 可选总期限 2 秒；总体任务 P95 ≤ 基线 1.1 倍。同时记录 CPU、工作集恢复、队列和锁等待，避免只优化单一 RSS 数字。

源码测试、服务启用和实际收益分别记录；安装前保留旧入口/配置，迁移可重建派生索引，主库原文不作为可丢弃缓存。下一步见 [TODO](token-quality-todo.md)。

2026-11-30 B02 候选进度：增量目录、FTS5、来源正文复核、时效驱动的紧凑修订和有界治理缓存已实现。固定合成语料对照及 51 项功能结果见 [B02 评估](b02-catalog-evaluation.json)；安装服务未切换，事件接线、关系局部更新及完整任务目标仍未完成。缓存新鲜度不能仅依据 Windows mtime/size，知识页与 Hook 重放必须保留选中来源的实际版本。

2026-11-30 B01 候选进度：已合并原生查询治理、共享 RPC 和既有受限资源 worker。实际原生写入/读取、未知回执恢复及本地模型的两条检索路径通过；当前阶段共 44 项不同业务场景通过，详见 TODO。A2AB-03 的执行点补充 bank 身份优先于相对路径，A2AB-06 补充原生响应版本与审阅片段绑定；A2AB-10/11 复用原队列和 Windows Job Object，不新增资源所有者。listener/SDK/部署接线与整体收益仍待完成。

后续 B01/B08 候选已合并安装 listener 的来源/游标/交付流程并实现持久批次：冻结成员、检索证据、模型/指令与操作 ID；已返回结果本地恢复，未知派发显式回执核对；取消与当前模型额度分开处理。37 项业务场景通过，含真实受限 worker 和本地 HTTP 网关；细节、命令、失败与边界见 TODO。SDK 宿主实际接线、原 watchdog 笔记事件、部署和 12 场景全任务对照仍待完成。全批最多 3 条笔记的保留率必须纳入后续 B08 质量评估，尚不能声称整体 token 或性能达标。

后续候选已补齐原 watchdog 的目录事件、完整原生发布与索引、SDK 服务归属及保留业务数据的升级/回退入口。旧未知派发不会在升级后自动重新加入新付费批次，旧保存响应直接恢复本地发布；逐条审计与新任务继续处理均已覆盖。SDK/升级阶段共 34 个不同功能场景通过，详细环境、失败修复和实际启用边界持续记录于 TODO。B01 仍需完成实际启用和 Rail 检索能力收敛，B02 仍需关系局部更新；此进度不改变整体任务验收目标。

2026-11-30 后续已在本机启用 e5b3ec8，兼容 fallback 为 ff464b8；当前 MCP 与实际 SDK 原文回读、旧发布自动恢复 saved、旧未知派发不重发的现场结果见 TODO。B01 下一步是 Rail adaptive 检索能力的治理兼容移植；不因启用成功关闭剩余计划或收益验收。
