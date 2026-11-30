# Context Bridge 优化 TODO

计划：[token-quality-plan.md](token-quality-plan.md)。

- [x] 基于 c399892 建立独立任务工作树，保留 Otari 和已安装服务。
- [ ] B01：服务、仓库、技能、Rail integration 的来源映射和语义合并；共享计费逻辑已合并，其他安装版能力仍待收敛。
- [ ] B02：增量目录/FTS/治理关系与 O(1) 修订。
- [x] B03：移除包装层全进程轮询及对其他 MCP 的工作集清理；继续由原 ResourceBroker 管理所属 worker 的 CPU/内存限额和空闲回收。
- [ ] B04：recall 前去重，复用 lexical-first/adaptive 候选。
- [ ] B05：可选 Hook 端到端期限、取消与短锁。
- [ ] B06：时间、当前事实、冲突与弃答。
- [ ] B07：紧凑接续和代际内 delta，区分交付状态。
- [ ] B08：已有监听器内事件合批和有界后台整理。
- [ ] 固定场景质量、注入 token、延迟和资源恢复对比。
- [ ] Windows Codex/Claude 安装入口和真实任务验收。

## B03 实施与实际启用

找到的实际入口是原 EngineeringMemoryListener 计划任务的 `engineering_memory_lifecycle_entry.py`。该外部包装脚本通过 `_on_memory_ready` 注入轮询线程，独立于 listener.py 更新。因此单独修改服务源码不会消除扫描。

修复将包装入口收敛为原 listener 的同进程执行，保留固定 listener 路径约束和原命令参数。原 ResourceBroker 仍管理自己创建的 worker，空闲回收会避开前台请求与执行锁；未增加第二个资源管理器。

TDD：受控 listener 完成实际队列任务的同时，旧包装入口触发了另一个应用的资源回收，1 项预期 RED；修复后工作结果、参数传递、无额外回收和错误目标拒绝两项通过。这里的外部资源效果由测试适配器记录，不是对真实其他应用执行 EmptyWorkingSet。

2026-11-30 11:15–11:16（Asia/Shanghai），通过既有 quiesce 协议等待 listener 字节锁，备份并替换唯一包装文件，再启动原计划任务。部署回执：`D:/ContextRail/.context-rail/b03-deployment.json`。回退备份：`C:/Users/wblxr/.codex/services/engineering-memory/backups/b03-listener-entry-20261130T031539Z`（原入口与计划任务 XML）。未运行旧全量安装器。

日志观察到旧 listener 11:15:57 停止、新 listener 11:16:01 开始，原 memory discovery 11:16:17 完成。随后通过既有 Basic Memory 工具读取了新保存的范围恢复结论，原文及证据完整；对应写入回执 `52329a9fae1b4df7a1066b0fe78498eb` 为 saved。该记录验证真实业务读写接续，不以启动探针替代功能验证。

尚未测得此修复对整体任务 P95/CPU/RSS 的因果收益；不能把去掉 8 秒超时路径直接宣称为任务提速 8 秒。B01、B02、B04 仍未完成。

## B01 共享计费能力合并

仓库保留 Otari operation_id 幂等与供应商费用；安装版保留 listener owner、额度释放、后台等待期限和实际/不确定/预留用量。两组能力现已汇合到同一个 `model_synthesis.py`，沿用原 SQLite 数据库与预算所有者。保留 positional usage 调用和安装版 owner 关键字，不另建模型服务。

确认未推理的失败释放调用次数和预留 token；传输结果不明确时继续记账。缺失任一用量字段不补零，完整零用量则明确结算为零；完整回执可修正不确定用量，包括旧安装版 settled/actual=NULL 记录。已完成操作重放不另预留；确定拒绝后的新尝试保留旧尝试记录。旧账本没有实际用量证据的记录继续计为未知，不能伪造实际 token。

TDD：初始 9 个行为场景 RED，合并后通过；补充旧安装版未知结算的回执恢复场景 RED→GREEN，合计 10 个新场景通过。检查了 9 个受影响的共享预算/Otari 消费者场景，其中未知用量的旧测试固定要求 12,000 预留，与安装版的完整请求保守预留不一致；更新为保留预留下限、未知用量和未知费用后通过。测试使用本机 SQLite 与受控 HTTP 供应商适配器，不是付费线上推理证据。

完整请求估算沿用安装版 UTF-8 bytes 加输入/输出余量；该数值仅用于保守准入，不是供应商 tokenizer 实测。尚未接入新成本汇总口径，也未将此模块覆盖到安装服务。B01 的其他模块、B02/B04 与完整任务收益仍待完成。没有新增依赖；未找到独立 build/type/lint CI，未执行全量套件或被禁止的探针。
