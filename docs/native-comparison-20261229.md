# Context Bridge 与 Claude Code 原生对照 · 2026-12-29

**Bridge 在这组任务上减少了无关资料，但速度和内存仍落后于原生。** 只有少量固定规则时，原生 CLAUDE.md 已能满足本轮任务。需要按问题和文件选择资料、提供引用或避免把所有规则送进每个请求时，Bridge 有额外价值。以下测量不能给出模型答题胜率或线上费用。

## 真实客户端与本地回放

[逐次数据](native-claude-20261229.json) · [运行器](../tests/measure_claude_native.py) · [Codex 双项目对照和 LongMemEval-S](https://github.com/wblxr408/ContextRail/blob/codex/integrated-context-runtime/research/native-comparison-20261229/README.md)

Windows，Ryzen 9 7940HX，16 核 32 线程，15.2 GiB 可见物理内存。Claude Code CLI 2.1.288，旧版 `6c8a468`，新版为 `codex/unified-bridge-delivery` 的本次提交。每轮四组顺序轮换，5 种场景各 8 轮。每次使用独立配置和临时工作区。真实客户端连接本地 Messages 回放端点，发送查询、读取给定文件、完成工具结果回传。检查实际请求中的所需资料、外项目资料以及客户端最终返回。没有使用付费模型。Bridge 的临时记忆库在冷进程中打开，未启用生产常驻共享推理服务。

| 组别 | 所需命中 | 多带的无关资料 | 完成 P50 / P95 ms | CPU 中位 ms | 进程树峰值提交量中位 MiB | 串行次/秒 |
|---|---:|---:|---:|---:|---:|---:|
| 原生空配置 | 0/16 | 0 | 635 / 749 | 758 | 306.1 | 1.52 |
| 项目 CLAUDE.md | 16/16 | 48 | 633 / 729 | 734 | 307.3 | 1.58 |
| Bridge 旧版 | 16/16 | 0 | 1309 / 1968 | 1344 | 336.8 | 0.74 |
| Bridge 新版 | 16/16 | 0 | 1272 / 1687 | 1328 | 334.3 | 0.76 |

160 次均符合各自组别的送达预期，无跨项目内容。空配置用于估算开销，缺少规则的请求不能算任务答对。40 次中每组有 16 次需要一条特定资料，另 24 次应避免带入无关资料。按末次请求中多带的资料条数计数，单次可多于一条。Bridge 的 40 次系统和消息内容合计 898,208 B，原生项目文件为 914,344 B，少 1.76%。这是本地序列化大小，不含工具定义和请求外层。

| 场景 | 原生文件中位 ms | 旧版中位 ms | 新版中位 ms |
|---|---:|---:|---:|
| 询问项目规则 | 596 | 1165 | 1188 |
| 与项目无关 | 633 | 1132 | 1089 |
| 在另一项目问同一问题 | 643 | 1172 | 1207 |
| Read 读取有关文件 | 628 | 1685 | 1663 |
| Read 读取普通文件 | 647 | 1427 | 1359 |

新版 40 对中 24 对快于旧版，配对差中位数为 −29.5 ms。与原生文件比，40 对均较慢，配对差中位数 +618 ms。P95 取最近秩。串行次数为完成次数除以进程墙钟总时间，不含隔离环境的准备时间。CPU 累加内核态和用户态时间，内存用 [Windows Job Object](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information) 全进程树峰值提交量，未测长期驻留工作集。样本数用于衡量相同输入下的抖动，不能推广为 160 个独立问题。

## 优化与回归

对照 [Claude Code Hook 的事件契约](https://code.claude.com/docs/en/hooks)，让 Codex 和 Claude 复用同一套工具事件提取规则。Windows 管道中已有完整小事件，且提取不出任何可检索信息时，直接返回空结果。需要检索、分段尚未到齐、大输入和非管道输入仍走受限进程。保留启用方对截止时间、最终写出和回执的控制，只有进入子进程路径才加载 subprocess。没有新增常驻服务。

[进程树配对数据](hook-processes-20261229.json) · [复现脚本](../tests/measure_windows_hook_processes.py)。6 种场景各 20 次新旧交替，预热另计，240 次均核对原文引用或预期空返回。下表测单次 Hook 命令，不含客户端启动。测试机虚拟环境的一个 Python 调用本身计入三个进程。

| 调用 | P50 旧 → 新 ms | P95 旧 → 新 ms | 峰值提交量中位 旧 → 新 MiB |
|---|---:|---:|---:|
| Claude 工具调用前无关事件 | 338.8 → 164.5 | 401.4 → 202.6 | 27.62 → 13.52 |
| Claude 失败事件无错误码 | 335.7 → 163.0 | 366.5 → 181.2 | 27.64 → 13.49 |
| Claude 失败事件命中 | 526.1 → 528.7 | 650.3 → 630.1 | 36.26 → 35.58 |
| Codex 工具调用前无关事件 | 176.8 → 172.0 | 211.0 → 232.0 | 13.76 → 13.53 |
| Codex 成功事件 | 170.5 → 164.9 | 184.2 → 191.5 | 13.72 → 13.50 |
| Codex 工具调用前命中 | 524.7 → 536.3 | 604.0 → 595.9 | 35.64 → 35.54 |

Claude 两类无关事件的进程数由 6 降至 3，CPU 中位分别由 234、242 降到 94 ms。命中仍有进程和检索成本，Codex 两类空事件 P95 略升。另测 [1,004 条合成笔记的进程内热检索](catalog-warm-20261229.json)，中文、英文、版本标识和无权限域各 20 次，80 次结果均符合期望。词法检索 P50/P95 为 5.00/5.91 ms，不包含冷进程、生成和网络。

28 项相关功能回归通过，覆盖双客户端、工作区、压缩去重、子进程、输入未闭合、中文和分包输入、异常与重试。另由 Rail 组合测试核对真实共享工作进程、未送达重试、补发完整引用和同次压缩不重复。应用本地 A2ABreak v2.0 的「工程解决方案」「验收办法」，以下只记录改动所涉的局部验证。

- [A2AB-03 上下文归属与跨租户隔离](memory://main/engineering/security/a2abreak/solutions/a2-ab-03-上下文归属与跨租户隔离) 由既有合规检索和引用送达负责。另一项目、伪造提示字段和无关输入不能取得本项目资料。
- [A2AB-06 并发状态版本与审批绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-06-并发状态版本与审批绑定) 保留原有送达、代际和回执逻辑。输出中断可重试，已确认内容不重复。
- [A2AB-11 中断任务租约与有界资源回收](memory://main/engineering/security/a2abreak/solutions/a2-ab-11-中断任务租约与有界资源回收) 由 memory_cli 和 Windows Job 限制执行。分包、大包仍能取得引用，输入不闭合时两端均在测试时限内继续。

仅改变事件筛选和进程创建。01、02、04、05、07 至 10 的技能准入、身份、长连接、分块交付、出站回调、授权、凭据和委派路径没有新增或改动。未改共享记忆的写入与准入策略。上述方案为项目验证参考，不构成完整安全认证。

## 复测

使用现有 Bridge Python，在仓库根目录执行。OLD_APP 是从可信旧版 `6c8a468` 导出的 app 目录，SCRATCH 为无 Claude 上级配置的独立临时父目录。

```text
python -X utf8 tests/measure_windows_hook_processes.py --baseline 6c8a468 --rounds 20 --output hooks.json
python -B -X utf8 tests/measure_claude_native.py --temp SCRATCH --repeat 8 --baseline-app OLD_APP --output claude.json
python -X utf8 tests/evaluate_catalog.py --notes 1000 --samples 20 --output catalog.json
```
