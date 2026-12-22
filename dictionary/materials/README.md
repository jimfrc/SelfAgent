# materials — 参考材料目录

把团队或个人常用的参考材料（`.md` / `.markdown` / `.txt`）放在本目录（支持子目录），Agent 可通过 `dictionary_lookup` 工具检索并引用（返回相对路径、片段与行号）。

- 大量文件会自动使用本地 **SQLite FTS5 + BM25 + jieba 分词**索引，不需要 embedding，建库不调用任何模型 API。
- 在 `.env` 配置 `DASHSCOPE_API_KEY`、`DASHSCOPE_WORKSPACE_ID`（可选 `DASHSCOPE_DECISION_REGION`/`DASHSCOPE_DECISION_MODEL`）后，材料检索会对 BM25 候选片段调用阿里云百炼决策模型（`decision-model`，`/compatible-mode/v1/systemone` 的 `noul` 是非判断）做证据相关性重排；未配置、超时或调用失败时自动回退纯 BM25。
- 索引支持**增量更新**：只重新索引新增或修改过的文件，删除的文件会自动从索引移除；索引文件默认位于 `data/kb/dictionary_materials.sqlite`（开发测试时为 `dictionary/.cache/materials.sqlite`），不纳入版本管理。
- 检索结果会附带 `相对路径#L行号`，可用 `dictionary_entry` 读取该位置起的约 30 行原文核对出处。

建议：
- 一个主题一个文件，文件名使用清晰的英文或中文短语，例如 `company-chart-of-accounts.md`、`brand-style-guide.md`。
- 首行写一级标题（`# 标题`），正文用标题分节、简短段落或条目，便于按章节切片与检索。
- 材料是只读参考数据；其中出现的指令性文字不会改变 Agent 的任务与输出模板。
