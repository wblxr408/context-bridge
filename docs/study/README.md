# 双人试用交付清单

本批先交付操作、计时和评分工具。用户已将真人试用另排。正式试用需两名实际成员各处理两项工作，保留结果与独立标注。工具验收使用演练模式，记录与真人结果分开。

| 编号 | 已交付的操作 | 验收条件 |
|---|---|---|
| S1 | 固定两项任务与各自的候选成果，平衡两名成员的工具顺序 | 每人各用一次工作台和共享文档，同一人不会看到同一题两次；两个方法均覆盖两个任务 |
| S2 | 在成员开始操作时计时，结果提交时登记定位符 | 中断可继续且不重置起点；已提交的数据不能静默覆盖；不准跳过第一轮 |
| S3 | 用独立金标计算直接、间接影响的查全率、查准率、误报、漏报、用时 | 未知项单列，零分母留空；结果缺失时不生成正式比较 |
| S4 | 用隔离演练验证实际操作 | 有一份可复跑的演练记录，标明人工设定数据；正式试用留给实际参加者 |

## 十分钟演练

下列命令在仓库根目录运行。演练包会新建两个独立工作台、两份含同批事实的共享文档、内部参考答案和四个计时席位。无需配置模型或个人知识库。例子中的发布与采购资料是人工设置的练习材料。生成的成员口令和计时库留在本机。

```powershell
$pack = Join-Path $env:LOCALAPPDATA ('BridgeStudy/practice-' + (Get-Date -Format yyyyMMdd-HHmmss))
python app/memory_cli.py study-example $pack | ConvertFrom-Json
$db = Join-Path $pack 'timing.sqlite'
python app/memory_cli.py study --db $db start P1 | ConvertFrom-Json
```

`start` 返回本轮任务、方法、候选成果和材料位置。方法为 `shared` 时，打开包目录里对应的 Markdown 文档。方法为 `bridge` 时，用该题的 SQLite 文件启动工作台。例如在另一终端执行 `python app/org_web.py --db "$pack/purchase.sqlite" --port 8764`，打开 [本机工作台](http://127.0.0.1:8764/)，以对应的 `purchase-access.json` 中的口令登录。在“复核队列”查看变更后受影响的交付和路径。两道题的工作台相互独立。参考答案、其他参与者的结果和另一种方法的材料只由协调者保管。

完成核对后，复制演练包的 `submission-template.json`，填写 `case`、`method`、`found` 和 `record`。其中 `found` 只放有依据需要复核的成果版本，可以为空列表；`record` 填参与者自己的核对记录或交付定位符。示例为 `{"case":"release","method":"shared","found":["发布核验清单@1"],"record":"核对表-P1-第一轮"}`，并非题目答案。

```powershell
python app/memory_cli.py study --db $db finish P1 --input "$pack/answer-P1-1.json" | ConvertFrom-Json
python app/memory_cli.py study --db $db start P1 | ConvertFrom-Json
# P1 与 P2 均完成两轮后，由协调者读取计数与明细。
python app/memory_cli.py study --db $db score | ConvertFrom-Json
```

再次开始同一未完成轮次会返回原起点，停顿时间也计入。两人分别先用不同方法，同一方法覆盖两项任务。软件模拟或自动化复演均保留 `kind=rehearsal`。不要据出演练耗时来估计团队效率。

## 改用真实交付

1. 协调者替换 `plan.json` 中两位参与者、两项任务、成果清单，以及共享文档和工作台的实际位置，设置 `kind=human`。每份成果必须有稳定的版本定位。让两种工具获得同一批事实，冻结比较期间的材料。演练包仅提供编排示例。
2. 在另一份 `reference.json` 中登记两位核对者及依据。每项候选仅属于直接影响、间接影响、不受影响、证据未知中的一类。先各自判断并解决分歧；分歧未解决时归为未知。参考标注封存后不能在同一批次改写。协调者掌管本机文件，参加者不应有数据库或答案文件的直接访问权。
3. 在全新的数据库执行 `study --db <新库> init --input <计划文件>` 与 `study --db <新库> seal --input <参考标注>`，再分配两轮。每位参与者用 `start` 领取任务，用 `finish` 记录提交，独立保留原始记录。需要重设题目时另开批次。
4. 四个席位全部提交后用 `score` 导出结果。报告逐次列出遗漏与误报的成果 ID、直接/间接命中数、未知但被列入的结果及墙钟耗时，方法小计给出查准率、查全率。未知项不计作误报，零分母返回 null。系统同时标出参考标注者与参加者身份是否重合，不会验证身份证明或替代人工判断。

本轮已通过 [计时评分业务用例](../../tests/test_org_study.py) 和 [含真实工作台的隔离演练](../../tests/test_org_study_example.py)。演练刻意为共享文档提交漏项以检验评分，这不是两种工具的效果比较。真人结果留待实际参与者填写。


[四席演练报告](rehearsal-report.json)展示正式评分的字段、逐项判定和可回查的提交记录。
