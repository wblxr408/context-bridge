# 从任务经验维护组织记忆

组织工作台的“使用轨迹记忆与递归进化”和 CLI 的 `org act knowledge_memory` 使用同一套操作。成员通过项目授权访问记忆。每条请求含 `scope`、`op` 和操作参数。研究机制产生的是可用的记忆或维护程序，规则仍由原有的成员审议流程发布。

## WikiTrace

`record` 保存任务、完整轮次、终局输出和成功或失败标记。`compile` 用作者的 `compile_trajectory` 将成功决策或失败原因编译成洞见，保留作者的结构化结果，再将每条洞见定位到原始轮次。也可提交已有的结构化 `compilation`。`recall` 支持 `none`、`kinj`、`wikitrace` 和演进后的 `provider`。`wikitrace` 给出全库洞见和最相似的三个任务。传 `render: true` 使用作者的注入文本、洞见索引和可浏览文档。`read` 支持 `index`、`insight`、`compilation` 和 `raw`，原始轮次按一开始计数。`cite` 登记实际使用的来源，`bind` 将经过原文核对的轮次绑定到具体的规则草案依据。

可用 `import-wikitrace-corpus --scope ops --corpus PATH` 导入原生语料库，或用 `export-wikitrace-corpus` 导出到新目录。导出保留洞见、编译、raw 三层和原始文件。已有 WikiTrace 运行的 `import-wikitrace` 命令仍可单独绑定一条规则依据。[论文](https://arxiv.org/abs/2611.14320) · [固定版本的作者实现](https://github.com/yukyeongleee/wikitrace/tree/dc06570f2fc69e20d36fede62128a806e35edfcd/src/wikitrace/memory)

原生引用可按 `citations` 提交 `R`（原始运行）、`C`（编译）和 `I`（洞见）编号数组。`read` 支持按 `insight-0001` 这样的稳定编号查阅一条洞见，也支持 `layer: actions` 列出运行中的动作与原始轮次。

`layer: files` 可列出和读取某步的原始文件。带原版 `turn` 字段的日志也可按 `native_start`、`native_end` 和可选 `file` 读取，结果保留文件名和行号。

## MemEvolve 与递归自我改进

`native_catalog` 列出作者 EvolveLab 的 13 个 provider 和活动代。`native_write` 将新轨迹通过 `take_in_memory` 写入所选 provider，保存它的存储快照。`native_read` 通过 `provide_memory` 支持任务开始时的 `begin` 与执行中的 `in`。`native_tool` 可按已检索的 API 记忆编号在同一类隔离环境内调用它。`provider` 选择原生系统，`generation` 选择已激活的代。新增候选需要独立验证、影子比较和人工激活，默认读取当前活动代。[组织工作流与运行示例](INTELLIGENT_ORG_WORKFLOW.md)

用 `feedback` 登记后续检索实际有用的来源，包含独立的 `event`、`query` 和 `relevant` 步骤列表。`native_evolve` 使用记录的轨迹、作者的反馈聚合器以及成员反馈诊断当前 provider。作者的 `PhaseGenerator` 和 `MemorySystemCreator` 生成并注册新的 Python provider。Bridge 让候选实际写入轨迹、返回记忆，以成员记录的相关来源、模型 token 和耗时进行两轮筛选，保存选中代码、竞争候选、比较记录和父代。新候选从当前活动代派生。独立的 `evolve` 操作让不调用模型的宿主也能演进字段写入、索引、保留和排序程序，读取时选用 `mode: provider`。它可以通过 `model_generate: true` 追加模型设计的程序。

```json
{"scope":"ops","op":"native_evolve","generation":0,"rounds":2,"run":"invoice-maintenance","candidates":3}
```

`generation` 是起始代号。同一 `run` 和参数重送时复用已提交的代，从下一代继续。至少需要两条独立反馈，以便在初筛后使用另外的记录选胜者。工作台可以查看当前父代、候选和最终选中代。[ICML 论文](https://proceedings.mlr.press/v306/zhang26fa.html) · [作者实现](https://github.com/bingreeky/MemEvolve/tree/6035d5659d7a092dbfa6a87b1a32a3cee652ba54/Flash-Searcher-main)

原生比较也支持任务结果。给 `feedback` 提交 `expected_answers` 和可选 `context`，候选会用自身取回的记忆回答任务。宿主在回答之后与成员接受的答案比较，将成败、回答和模型消耗计入选代。

当生成的 provider 在实际轨迹上执行失败时，系统可以按错误修复其代码，并在原来的案例上重试一次，保存修复前后的编号和结果。可用 `repair: false` 关闭本轮修复。

## CoEvo-Mem

Bridge 和 Rail 共用同一个检索、图更新和路由学习内核。Bridge 的节点直接引用不可改写的 `step`。用 `coevo_begin` 以事件 ID 和查询取得这次实际曝光的记忆，结束后用 `coevo_finish` 登记该事件的 `step`、数值奖励及终局成功标记。`coevo_advance` 交替训练路由和更新记忆，`coevo_recall` 用确定性策略只读检索。`coevo_history` 可用按时间排列的步骤初始化历史图，并可选 `fixed` 固定图。`coevo_cancel` 释放未完成事件。该内核按作者附录 A 实现。[论文与算法](https://arxiv.org/html/2608.01739v2) · [Rail 调用说明](https://github.com/wblxr408/ContextRail/blob/2b604157dc2240bce110bb5b7ac5824303f7f34a/COEVO_MEMORY.md)

## 宿主配置

安装仓库的 `requirements.txt` 可得到固定版本的 WikiTrace 和 CoEvo 内核。原生 MemEvolve worker 使用本地 Docker 镜像。构建命令为 `docker build -t context-bridge-memevolve:6035d56 native-memory`。运行时可用 `BRIDGE_MEMORY_IMAGE` 指定宿主预先构建的镜像。

WikiTrace 编译和 MemEvolve 生成使用宿主配置的 OpenAI 兼容地址 `BRIDGE_MEMORY_MODEL_URL`、模型名 `BRIDGE_MEMORY_MODEL`，按需配置 `BRIDGE_MEMORY_MODEL_KEY`。设置 `BRIDGE_MEMORY_EMBEDDING_MODEL` 会对任务和新查询计算向量，宿主也可直接提供 `embedding`。两者均未提供时用本地词项相似度给出推荐。CoEvo 的模型和嵌入使用 Rail 的 `CONTEXTRAIL_COEVO_*` 配置。原生 provider 在无网络、无宿主目录挂载的临时容器运行，通过限定的消息接口向宿主请求模型输出。宿主提交每代结果前复核成员、项目授权和语料版本。
