# agent/tools — 通用/共享工具脚本

- 存放**可复用的通用工具脚本**（供多个 skill 或多个子 Agent 使用）。
- 某个技能专用的工具脚本放在 `agent/skills/<skill>/scripts/` 下。
- 这些脚本不会直接进入子 Agent 的常驻工具 schema；由技能 scripts 的
  `agent.py` 中的 `tool_scripts` 引用，在 `skill_call` 首次调用时懒加载。

## 当前共享脚本

| 文件 | 提供的工具 |
| --- | --- |
| `attachment.py` | `attachment_outline` / `attachment_read` / `attachment_find` / `attachment_build_cards` |
| `dictionary.py` | `dictionary_lookup` / `dictionary_entry` / `dictionary_compute` / `dictionary_quantify` |
| `reference.py` | `reference_read` |
| `knowledge.py` | 组装上面三个 builder 为知识库技能工具集（`build_knowledge_tools`） |
| `drawing.py` | `drawing_chart` / `drawing_create_svg` 工具定义（渲染在 `agent/skills/drawing/scripts/charts.py`） |
| `ppt.py` | `ppt_create` 工具定义（生成在 `agent/skills/ppt/scripts/pptx_writer.py`） |

## 添加新的通用脚本

1. 在 `agent/tools/` 新增模块，提供 builder 函数返回 `ToolBase` / `FunctionTool` 列表；
2. 在 `agent/tools/__init__.py` 导出（可选）；
3. 在对应子 Agent 的 `agent.py` 中用 `tool_scripts=(("<skill>", "agent.tools.<module>:build_*_tools"),)` 显式引用；
4. 在该技能 `SKILL.md` 补充工具名与参数说明。
