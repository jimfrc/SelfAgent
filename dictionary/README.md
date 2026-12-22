# dictionary — 知识助手资料库

本目录是知识助手 Agent 的“资料库”，供 Agent **引用**（术语、口径、场景、材料）与 **量化**（阈值、预算、评分权重、指标计算）。

## 文件说明

| 文件 | 用途 | 谁在使用 |
| --- | --- | --- |
| `glossary.yml` | 术语词典：总结规范、会议、研究、合同、财务、学习等领域词条的定义与使用规范（可关联计算口径） | `dictionary_lookup` / `dictionary_entry` 工具；主 Agent 回答与审计时引用 |
| `quantification.yml` | 量化参数：单遍阈值、切块大小、压缩率、路由/预取预算、四维打分权重、可计算指标公式 | Router / Prefetch / Skill 参数来源、`dictionary_compute`、`dictionary_quantify` |
| `scenarios.yml` | 附件总结场景清单（id、模板路径、关注点、关键词、权重） | `dictionary_lookup(category="scenario")`、`dictionary_quantify` 场景推荐；与 `agent/skills/attachment-summary/reference/index.md` 保持一致 |
| `lexicons.yml` | 词表：时效性信号词、显式联网/禁网短语、省略/重做触发词、附件深度分析意图词 | ThinkingRouter 兜底启发式、省略继承、附件意图升级 |
| `materials/` | 用户可自行放入的参考材料（`.md` / `.markdown` / `.txt`，支持子目录）；`dictionary_lookup` 通过本地 SQLite FTS5 + BM25 + jieba 分词索引增量检索（无需 embedding），返回相对路径与片段；配置 `DASHSCOPE_API_KEY` + `DASHSCOPE_WORKSPACE_ID` 后由百炼 `decision-model` 对 BM25 候选做证据相关性重排（失败自动回退 BM25） | 资料库检索 |

## Agent 侧工具

- `dictionary_lookup(query, category="", top_k=5)`：在术语、场景、材料中检索，返回条目 id 与摘要；材料条目 id 为 `相对路径#L行号`。
- `dictionary_entry(entry_id)`：读取词条完整内容（含使用规范与关联计算口径）。
- `dictionary_compute(metric, inputs)`：按 `quantification.yml` 中的公式口径计算指标（同比增长率、毛利率、资产负债率、CAGR 等）。
- `dictionary_quantify(doc_id="", text="")`：对文本或已归一化附件做量化分析——估计 token、是否可单遍处理、分块数、目标压缩长度区间、最可能的总结场景。

## 维护约定

1. 新增指标：在 `quantification.yml` 的 `metrics` 下增加 `name / aliases / inputs / formula / unit / description`，并在 `glossary.yml` 增加对应词条（`metric` 字段指向指标 id）。
2. 公式只允许 `+ - * / **`、括号、数字与输入变量，禁止函数调用。
3. 新增总结场景：在 `scenarios.yml` 与 `agent/skills/attachment-summary/reference/scenarios/` 同步增加模板，并更新 `reference/index.md`。
4. 调整阈值后，Router / Prefetch / 附件工具在下次启动时自动读取新值；Skill 模板中的说明文字需人工同步。
