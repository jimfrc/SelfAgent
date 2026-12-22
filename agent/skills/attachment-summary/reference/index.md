# 场景索引与选择规则

“一个场景一个模板”：**场景由交付物（用户想要的产出形态）决定，而不是由附件格式决定**。同一份 PDF 可能是研报、合同或讲义，选择依据是用户意图 + 文档主导性质。

## 场景清单

| 场景 id | 典型输入与意图 | 提炼重点 | 模板文件 |
| --- | --- | --- | --- |
| `meeting_minutes` | 会议记录、访谈、通话转写；要纪要/行动项 | 结论与决议、分歧点、待办（负责人/截止时间）、关键原话 | `reference/scenarios/meeting_minutes.md` |
| `research_digest` | 论文、研报、白皮书；要读懂/提炼 | 研究问题、方法、核心发现、数据证据、局限、启示 | `reference/scenarios/research_digest.md` |
| `contract_review` | 合同、协议、制度、条款；要审阅/摘录 | 主体与期限、金额与支付、权利义务、违约与解除、风险点、缺失条款 | `reference/scenarios/contract_review.md` |
| `financial_report` | 财报、经营分析、数据报告 | 核心指标及同比环比、口径说明、趋势与异常、风险提示 | `reference/scenarios/financial_report.md` |
| `learning_notes` | 教材、讲义、课程、长教程；要学习材料 | 知识框架、关键概念、推导步骤、易错点、复习题 | `reference/scenarios/learning_notes.md` |
| `longform_gist` | 新闻长文、书稿、政策文件；要主旨 | 中心论点、分论点与论据、关键数据、结论与影响 | `reference/scenarios/longform_gist.md` |
| `generic` | 无法归类，或用户只说要“总结一下” | 摘要、要点、关键数据、结论、待确认 | `reference/scenarios/generic.md` |

跨文档修饰模板：`reference/cross_document.md`（多附件对比/合并时作为修饰项，**不替代**各自主场景）。

## 选择规则

1. **用户指定优先**：用户明确指定输出形态（“按会议纪要格式”“列风险条款”“当学习笔记整理”）时，以用户指定为准。
2. **性质 + 动词匹配**：否则按“附件主导性质 + 用户核心动词”匹配，取最具体的一个主场景。例如财报 PDF 被要求“审阅付款条款风险”→ `contract_review`；讲义被要求“总结研究发现”→ `research_digest`。
3. **多个附件**：各自按主场景提炼，再按 `cross_document.md` 做共同点/差异/冲突合并；跨文档模板作为修饰项，不替代主场景。
4. **无法判断或置信度低**：用 `generic`，不追问；只有当不同场景会导致完全不同的阅读成本时（例如需要额外跨章节核对条款），才问一个澄清问题。
5. **语言与篇幅**：输出语言跟随用户；用户要求“精简/详细/列表”作为篇幅修饰（调整压缩率），不新增模板。
6. **不属于总结**：要求全文翻译、逐字校对、全文改写、只问一个细节事实时，不套用总结模板，按普通对话或针对性阅读处理。

> 可通过 `dictionary_lookup(query, category="scenario")` 查询场景关键词与权重辅助判断；场景清单与 `dictionary/scenarios.yml` 保持一致。
