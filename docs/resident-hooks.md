# 在现有监听器中处理客户端 Hook

Bridge 的普通记忆提醒在已升级的服务上走原生客户端，无需每次启动 Python。启用 ContextRail 合并时，一次 UserPromptSubmit 从同一份授权任务中取得当前要求、可选历史资料和送达记录。文件提醒和压缩恢复仍由原有事件负责。没有增加监听器、模型进程或索引库。

## 升级与回退

1. 在信任的 Bridge 源目录使用现有部署流程。完整安装或 `knowledge_deployment.py --apply` 在切换运行时代码之后用受管配置更新命令。后者的标准输入沿用现有 `knowledge_context` 设置对象，保留变更回执。仅升级 runtime 不会改用户的客户端设置。
2. 存在 Go 工具链时，部署从选中的 `native-hook/main.go` 离线构建 `app/native-hook.exe`。没有工具链时保留已安装的客户端，新装且无法构建时使用原 Python 命令。构建失败会中止该次升级。原生命令带固定的旧命令参数向量，拒绝由事件指定可执行文件。客户端 Hook 信任沿用宿主管理。
3. 若要与 Rail 合并，先让监听器使用的受信 Python 环境安装对应版本的 ContextRail wheel，再重启已有服务使其加载该版本。用 Rail 的 `client-prepare --resident-home <服务目录>` 生成新布局，随后 `client-apply --target-scope user`。用户安装回执提供受管路由，启用前应核对服务路径、工作区及原命令。仅支持用户级合并。没有通过项目目录导入 Python 模块的机制。自定义记忆命令继续走原适配器。若要保留独立记忆 Hook，在准备阶段同时指定 `--native-memory-client codex` 或 `--native-memory-client claude`。
4. 移除先用 Rail `client-remove --target-scope user` 还原原提交命令，再用 Bridge `knowledge_deployment.py --restore <回执>` 恢复上一个运行时。重复应用保留原顺序，无法唯一辨认的受管条目会要求处理冲突。以上描述部署行为，本次只在隔离配置实测。

## 取舍和时限

宿主按照 [Codex Hooks](https://developers.openai.com/codex/hooks/) 与 [Claude Code Hooks](https://code.claude.com/docs/en/hooks) 的命令事件接口交换 JSON。Go 客户端使用 [net.Conn](https://pkg.go.dev/net#Conn) 限制读写时限，用 [os/exec](https://pkg.go.dev/os/exec) 的参数向量启动故障回退。Rust 的 [TcpStream](https://doc.rust-lang.org/std/net/struct.TcpStream.html) 也能设置超时。这里选择已安装的 Go 1.25.5 和标准库即可离线完成 JSON、管道、TCP 与进程控制，避免另加序列化包。没有比较两种语言的跑分。原 Python 路径保留独立运行和回滚能力。发布构建使用控制台子系统，实测 Windows 会额外创建一个 conhost。

- 正常请求只连接受当前用户保护的 endpoint 所指的本机回环端口。4 字节大端长度加 JSON，沿用 1 MiB 请求、8 MiB 回复上限。监听器通过已有令牌验证，拒绝带 MCP 会话的原生入口。仅有已挂接当前目录的监听器发布版本 1。
- 旧版本、不可连接、封装前超过请求容量或服务明确拒绝派发时才可执行本地回退。输入总上限 8 MiB，原 Rail 入口仍限 1 MiB。已开始发送而结果未知时不重放。可选客户端预算 1.75 秒，具名客户端 8 秒，服务端可选查找预算 1.55 秒，宿主超时仍优先。客户端超时不等于服务端工作被瞬间取消。
- 完整 stdout 写出后，客户端在同一连接确认。服务端保存本次准备的回执，拒绝替换身份或提交其他回执。任务和可选引用各有确认，截断的引用保持可重试状态。断连时无法保证对端已看见的输出永不重现。记录的是本地写出，不能证明模型阅读。
- 监听器的历史记录写入在本地比对旧事件，普通新事件只传所需引文。异步回读使用原作业的工作区，匿名和跨工作区读回均受限。

## 验证

单次 Hook 测试按 Windows Job 记录整个命令进程树。每行每种实现各 20 次，单位为毫秒，列内为 P50 / P95。

| 事件 | 旧 Python | 原生客户端 | 峰值提交中位数 MiB，旧 → 新 |
| --- | ---: | ---: | ---: |
| SessionStart | 420 / 484 | 86 / 110 | 29.46 → 13.58 |
| UserPromptSubmit | 503 / 708 | 85 / 101 | 33.18 → 13.48 |
| PreToolUse | 500 / 649 | 86 / 105 | 33.19 → 13.59 |
| PostToolUse，约 240 KB | 518 / 762 | 89 / 104 | 33.34 → 15.25 |
| PostToolUseFailure | 517 / 650 | 85 / 98 | 33.12 → 13.54 |
| 无需检索的 PreToolUse | 170 / 209 | 79 / 97 | 13.48 → 13.44 |

240 次命令与另外 26 项回执、隔离和故障检查通过。新命令的进程树为原生客户端和系统 conhost。旧命令通常为 6 个进程，空事件为 3 个。进程内存不含现有监听器，单次测评的监听器私有内存从 17.29 增至 21.12 MiB。完整原始数据、真实两端测量、脚本及安全验证见 [Rail 联合报告](https://github.com/wblxr408/ContextRail/tree/codex/integrated-context-runtime/research/resident-hooks)。

复用 A2ABreak v2.0「工程解决方案」「验收办法」的增量核对。A2AB-03 上下文归属与跨租户隔离、A2AB-06 并发状态版本与审批绑定、A2AB-08 结构化授权请求与权限不放大、A2AB-11 中断任务租约与有界资源回收分别落实在绑定选择、同连接回执、原工作区回读和管道预算。测试覆盖同名会话、停用、跨项目、断流、超时和恢复。该核对限于本次实现，不代表协议或全部方案已获验证。
