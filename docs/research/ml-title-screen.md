# ICLR、ICML 和 NeurIPS 正式目录的标题普查

截至 2026 年 12 月 3 日，三个会议 2024–2026 年的九个会议年份中，官网正式目录已列出八个可读卷。按会议、年份、出版者条目标识去重后，取得 **34,122 条标题**。在每个研究方向内按规范化后的标题再次去重，ContextRail 有 **81 个候选**，Context Bridge 有 **13 个候选**。这些数表示标题符合关键词，不表示逐篇阅读全文确认相关。人工选定的十篇论文保持原名单。

| 目录 | 正式论文条目 | Rail 候选 | Bridge 候选 |
|---|---:|---:|---:|
| [ICLR 2024](https://proceedings.iclr.cc/paper_files/paper/2024) | 2,260 | 3 | 1 |
| [ICLR 2025](https://proceedings.iclr.cc/paper_files/paper/2025) | 3,703 | 11 | 3 |
| [ICLR 2026](https://proceedings.iclr.cc/paper_files/paper/2026) | 5,351 | 17 | 3 |
| [ICML 2024，PMLR 235](https://proceedings.mlr.press/v235/) | 2,610 | 4 | 1 |
| [ICML 2025，PMLR 267](https://proceedings.mlr.press/v267/) | 3,330 | 3 | 1 |
| [ICML 2026，PMLR 306](https://proceedings.mlr.press/v306/) | 6,552 | 24 | 4 |
| [NeurIPS 2024](https://proceedings.neurips.cc/paper_files/paper/2024) | 4,493 | 6 | 0 |
| [NeurIPS 2025，Main Conference](https://proceedings.neurips.cc/paper_files/paper/2025/vol38-main-conference) | 5,823 | 13 | 0 |
| [NeurIPS 2026](https://proceedings.neurips.cc/) | 正式索引尚未列出 | — | — |

**检索怎么重跑。** 安装有 requests 和 beautifulsoup4 的 Python 环境，运行同目录的 [screen_ml_titles.py](screen_ml_titles.py)。程序读取 ICLR、NeurIPS 的官方目录索引及年度论文集，ICML 则读取对应 PMLR 卷；只导出题名、出版者标识、永久页面和出处。NeurIPS 2025 的 Creative AI 单独成卷，本次选择 Main Conference；NeurIPS 主卷可含 Datasets and Benchmarks，PMLR 卷中也可能有 position paper。若目录未发布或解析失败，单列原因并留空数量。脚本依赖未来仍可读取的官方页面，因此将本次输入所得的[所有题名及地址](ml-title-screen-all.tsv)一并存档。

**匹配方式。** 标题做 Unicode NFKC 规范化、合并空白并忽略大小写。Rail 词组覆盖 agent memory、episodic memory、long-term memory、memory consolidation、cross-session、context compression、context selection、prompt compression、long-context retrieval/benchmark、检索与排序及预算相关组合。Bridge 词组覆盖 organizational knowledge、enterprise、participatory/collaborative governance、standard operating procedures、policy alignment/compliance/revision、data lineage、data/knowledge provenance、authorization system 等；完整英文表达式见脚本中的 LEX。每条候选保留[实际命中的词](ml-title-screen-candidates.tsv)，[逐卷覆盖表](ml-title-screen-coverage.tsv)分列两方向的命中数与交集数。

**如何解释命中。** 例如 Bridge 正确找到了 EnterpriseOps-Gym，也找到了强化学习论文题名中的 policy design；后者常指模型决策策略，不能直接视为组织规则。Rail 的 episodic memory 也会匹配空间推理等其他问题。反过来，标题未出现目标词的相关论文会漏掉，例如某些检索工作只在摘要中说明记忆或预算。上述数字适于复核检索范围，不能替代论文级判断。其他领域的可计算普查另见 ACL、EMNLP 等语言学目录及 PVLDB 目录。
