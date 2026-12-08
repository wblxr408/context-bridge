## Context

成员可以从原始任务与完整轨迹生成成功或失败编译，沿洞见查回原始轮次。演进以当前代为父代，生成可执行维护机制，用成员记录的反馈筛选并在后续读取与写入采用胜者。原生 provider 可独立读写。


WikiTrace 将 insight_items 的 guideline、applicability 绑定编译步骤与原始轨迹。Bridge 接收成员选择的单步编译记录、现有轨迹来源、逐字摘录和规则依据 ID。采用作者公开数据契约，本地独立实现。[原论文](https://arxiv.org/abs/2611.14320) · [Apache-2.0 作者实现](https://github.com/yukyeongleee/wikitrace/blob/dc06570f2fc69e20d36fede62128a806e35edfcd/src/wikitrace/memory/compiler.py)

MemEvolve 的正式出版信息采用 ICML 2026 的 PMLR 作者记录。[会议论文](https://proceedings.mlr.press/v306/zhang26fa.html)

## 轨迹、递归进化与记忆图

运行时在项目范围保存原始轨迹、衍生洞见、成员反馈、可执行维护程序及每代谱系。原生 WikiTrace 编译器和渲染器、EvolveLab 的 provider 映射、MemEvolve 生成器和创建器均有固定版本。Bridge 在隔离容器执行原生 provider，并在提交时复核项目授权和语料版本。CoEvo 使用 Rail 的同一版本内核，节点引用组织任务。接口及宿主依赖见 [操作说明](../../../docs/PAPER_MEMORY.md)。

## Decisions

同一项目内按冻结版本与证据项绑定；同时保留总结、原始证据、案例和已登记使用。候选维护策略包括按证据登记顺序选择与按案例关联选择。在成员指定的证据条数预算下，以相同冻结案例比较能否保留其依据，报告收益、遗漏和复核工单。使用记录与已关闭的复核结论为成员提供维护背景。成员可用原有入口提出修订，由审核人发布。[MemEvolve 原论文](https://arxiv.org/abs/2512.18746) · [作者的维护策略评价循环，Apache-2.0](https://github.com/bingreeky/MemEvolve/tree/6035d5659d7a092dbfa6a87b1a32a3cee652ba54/Flash-Searcher-main/MemEvolve) · [CoEvo-Mem §3](https://arxiv.org/html/2608.01739v2)

原生 corpus 导入从与编译记录相同的步骤读取指定轨迹行，核对登记原文。PhaseAnalyzer 的 task_summaries 提供 is_correct；run_analysis 成功和任务执行成功均不等价于回答正确。成员先将任务与规则证据配对，由失败记录形成第三个候选，再与冻结案例覆盖和登记顺序比较。保留相同预算，平分时沿用登记顺序或原有候选，留出案例由调用者独立提供。[WikiTrace 构建产物](https://github.com/yukyeongleee/wikitrace/blob/dc06570f2fc69e20d36fede62128a806e35edfcd/src/wikitrace/run/build.py) · [MemEvolve 分析阶段](https://github.com/bingreeky/MemEvolve/blob/6035d5659d7a092dbfa6a87b1a32a3cee652ba54/Flash-Searcher-main/MemEvolve/phases/phase_analyzer.py)

## Verification

在本机 Edge 的实际成员工作台，由作者固定提交的 Compilation 与 EnvInsightItem 序列化样例，经过表单关联后能读回失败结果、经验及适用条件。样例使用临时团队账本。

项目用例在一条依据的预算下，将执行成功但答案错误的任务关联至例外条款，独立案例所需依据由遗漏变为覆盖。另测同一步错引被拒绝、失败运行的原文回读、同一绑定重送、绑定冲突、规则版本审议与直接及间接成果。实际使用入口见[组织知识工作台说明](../../../docs/KNOWLEDGE.md)。

通过成员 API 登记失败经历、精确读取原文并比较案例覆盖，拒绝修改旧绑定和越权。成员继续通过组织知识工作台审议。本增量沿用项目既有的十一项适用性评估。采用 A2ABreak v1.0 的「工程解决方案」「验收办法」：[A2AB-03 上下文归属与跨租户隔离](memory://main/engineering/security/a2abreak/solutions/a2-ab-03-上下文归属与跨租户隔离)、[A2AB-06 并发状态版本与审批绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-06-并发状态版本与审批绑定)、[A2AB-08 结构化授权请求与权限不放大](memory://main/engineering/security/a2abreak/solutions/a2-ab-08-结构化授权请求与权限不放大)。其余方案涉及技能委派、Card、多跳身份、SSE、分块传输、Webhook、委派环路或中断租约，本次沿用现有边界。
