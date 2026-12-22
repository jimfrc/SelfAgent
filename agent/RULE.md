# Agent 开发规范（RULE）

本文件约定 `agent/` 目录下 **子 Agent、Skill、Middleware、Tool** 的组织方式与接入规范。新增功能前请先对照本规范，避免目录、命名、加载方式和上下文占用出现混乱。

---

## 0. 总览与分层

```text
agent/
├─ config.py                 # .env / 环境变量 / Settings（顶层核心）
├─ dictionary.py             # 资料库数据层（顶层核心）
├─ history.py                # 历史构建等共享辅助（顶层核心）
├─ agent_factory.py          # Runtime：模型 / 资料库 / 工作区 / 子 Agent 注册表
├─ main_agent.py             # 主 Agent（编排助手）装配 + MAIN_SYSTEM_PROMPT
├─ session.py                # 会话状态、transcript、事件流转
├─ run.py                    # 命令行入口（保持 python -m agent.run）
├─ middleware/               # 回复中间件（仅 MiddlewareBase 及其中间件专用依赖）
│  ├─ router.py              # ThinkingRouterMiddleware
│  ├─ prompts.py             # 路由提示词
│  └─ prefetch/              # FreshnessPrefetchMiddleware + search_client + prompts
├─ subagent/                 # 并列子 Agent：配置扁平化 + config/ 基础设施
│  ├─ knowledge.py           # 知识库助手子 Agent 配置
│  ├─ drawing.py             # 绘图子 Agent 配置
│  ├─ ppt.py                 # PPT 子 Agent 配置
│  └─ config/                # base.py / registry.py / skill_runner.py / tools.py
├─ tools/                    # 通用/共享工具 builder（跨 skill 复用）
├─ skills/                   # SKILL.md（规范+参数文档）+ 技能专用 scripts/
│  ├─ knowledge/
│  │  ├─ SKILL.md
│  │  └─ scripts/{kb,workspace}/...
│  ├─ drawing/{SKILL.md, scripts/charts.py}
│  ├─ ppt/{SKILL.md, scripts/pptx_writer.py}
│  └─ attachment-summary/{SKILL.md, reference/}
└─ RULE.md                   # 本规范
```

分层原则：

1. **业务工具不直接注册进子 Agent 基础 Toolkit**：子 Agent 上下文只保留 `Skill` 与 `skill_call`，业务工具由 `tool_scripts` 指向的 builder 在首次 `skill_call` 时懒加载。
2. **配置与实现分离**：子 Agent 配置只做声明；工具实现放 `agent/tools/` 或技能 `scripts/`；工作规范与参数文档放 `SKILL.md`。
3. **通用与专用分离**：可跨技能/子 Agent 复用的工具放 `agent/tools/`；仅某个技能使用的生成/渲染/索引脚本放 `agent/skills/<skill>/scripts/`。
4. **主 Agent 负责编排**：主 Agent 只挂 `subagent_list` / `subagent_run` 和对话中间件；专业任务由并列子 Agent 完成，子 Agent 之间不直接互相调用。
5. **懒加载优先**：不提前导入业务工具模块，避免未触发的技能占用上下文或增加启动开销。

---

## 1. 子 Agent 规范（`agent/subagent/`）

### 1.1 目录与命名

- 每个并列子 Agent 一个**扁平的配置文件**：`agent/subagent/<name>.py`（不要放文件夹）。
- 文件名与子 Agent 的 `name` 一致；类名采用大驼峰 `<Name>SubAgent`。
- 子 Agent 基础设施统一放在 `agent/subagent/config/`：
  - `base.py`：`SubAgentConfig` / `SubAgentContext` / `Artifact` / `SubAgentResult` / `AgentSubAgent`
  - `registry.py`：`SubAgentRegistry` / `build_subagent_registry`
  - `skill_runner.py`：`SkillToolRunner` / `skill_call` 调度
  - `tools.py`：主 Agent 用的 `subagent_list` / `subagent_run`
- 不再为单个子 Agent 新建 `__init__.py` 或子文件夹；需要新增时先确认是否真的跨子 Agent 复用。

### 1.2 配置骨架

```python
# agent/subagent/<name>.py
from __future__ import annotations

from .config.base import ConfiguredSubAgent, SubAgentConfig

CONFIG = SubAgentConfig(
    name="<name>",
    title="<中文标题>",
    description="<面向主 Agent / 用户的一句话能力描述>",
    capabilities=("<能力1>", "<能力2>"),
    # ---- skill / tool / mcp / ReAct ----
    skills=("<skill_name>",),
    tool_scripts=(
        ("<skill_name>", "agent.tools.<module>:build_<name>_tools"),
    ),
    tools=("Skill", "skill_call", "<tool_name>", ...),
    mcps=(),
    max_iters=10,
    model_tier="standard",
    middlewares=(),
    system_prompt=(
        "你是<名称>子 Agent。请先调用 Skill 工具查看 <skill_name> 技能获取工作规范与工具参数，"
        "再通过 skill_call(skill=\"<skill_name>\", tool=..., arguments={...}) 执行工具。"
    ),
)


class <Name>SubAgent(ConfiguredSubAgent):
    config = CONFIG
```

字段要求：

| 字段 | 要求 |
| --- | --- |
| `name` | 唯一、小写短名，与注册表名称/别名一致；调用方通过 `subagent_run` 使用 |
| `title` / `description` / `capabilities` | 给 `subagent_list`、`/api/subagents`、`/api/health` 展示，描述要准确 |
| `skills` | 该子 Agent 可加载的技能目录名，必须在 `agent/skills/<skill>/SKILL.md` 存在 |
| `tool_scripts` | 显式技能 → builder 映射，格式 `(skill, "module.path:function")`；模块必须可被 `importlib` 从项目根导入；函数签名固定为 `(runtime, bundle, context) -> list[ToolBase]` |
| `tools` | 该子 Agent 可调用的工具名清单（含 `Skill`、`skill_call` 及业务工具名），仅用于展示/核对 |
| `mcps` | MCP 服务器配置元组，详见 1.4；默认空 |
| `max_iters` | ReAct 最大轮数，必须 >= 1 |
| `model_tier` | `fast` / `standard` / `strong`，默认 `standard` |
| `middlewares` | 声明保留字段；Router/Prefetch 中间件只挂在主 Agent，子 Agent 不继承 |
| `system_prompt` | 只写简短身份与“先 Skill 后 skill_call”的引导，不写完整工作规范、不写实现细节 |

### 1.3 注册与调用

- 新建子 Agent 必须在 `agent/subagent/config/registry.py` 的 `build_subagent_registry` 中注册，并按需补充 `ALIASES`（如 `chart` → `drawing`）。
- 子 Agent 之间不要互相调用：子 Agent 的 Toolkit 不应暴露 `subagent_run`。
- 每次 `registry.run()` 会创建新的 `SubAgentContext`、`AgentState` 和 `Agent`，不要把状态保存到模块全局变量。
- 运行产物通过 `context.save_artifact(...)` 写入 `data/outputs/<subdir>/`，工具返回文本必须包含文件名与相对路径。

### 1.4 MCP 配置约定

`mcps` 接受字典元组，运行时由 `base.py` 转为 AgentScope `MCPClient`，有状态连接在任务结束后自动关闭。不要默认启用外部 MCP，示例：

```python
mcps=(
    {
        "name": "filesystem",
        "type": "stdio",          # "stdio" 或 "http"
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
        "env": {},                # 可选
        "cwd": None,              # 可选
        "stateful": True,         # stdio 默认 True，http 默认 False
        "enabled": False,         # 默认关闭，确认后再设 True
    },
),
```

敏感信息不要写入 `agent.py`，通过环境变量/`env` 注入并同步到 `.env.example`。

---

## 2. Skill 规范（`agent/skills/`）

### 2.1 目录结构

```text
agent/skills/<skill>/
├─ SKILL.md              # 必须：frontmatter(name, description) + 工作规范 + 工具参数文档
├─ scripts/              # 可选：仅该技能专用的实现脚本
├─ reference/            # 可选：模板/参考文档（按需通过 reference_read 读取）
└─ native/               # 可选：本地编译扩展源码（如 kb/native）
```

- 每个技能入口必须是 `SKILL.md`，frontmatter 至少包含：
  ```markdown
  ---
  name: <skill_name>
  description: <一句话说明能力与适用场景>
  ---
  ```
- 技能名使用小写短横线或小写下划线，和 `SubAgentConfig.skills` 中的名称一致。
- **不要**为技能目录添加占位 `__init__.py`；Python 3 命名空间包可直接导入 `agent.skills.<skill>.scripts.<module>`。
- 纯说明性规范直接写进 `SKILL.md`；不要写进子 Agent 配置文件的 `system_prompt`。
- 需要按需读取的模板、场景文件放 `reference/`，不要把大段模板塞进 `SKILL.md` 或系统提示词。

### 2.2 `SKILL.md` 必须写清的内容

1. 角色与任务边界（你看不到主对话历史，仅基于 task 与工具返回）。
2. **工具调用方式**：
   ```text
   skill_call(skill="<skill>", tool="<tool_name>", arguments={...})
   ```
3. 每个工具的表格：工具名、必填/可选参数、类型、默认值、约束（范围、枚举、禁止项）。
4. 至少一个 `skill_call` JSON 调用示例。
5. 工作步骤、输出要求、异常处理；安全限制（不可信数据、禁止脚本注入等）。
6. 参数说明必须与工具实际 `input_schema` 一致；改 schema 时同步改 `SKILL.md`。

### 2.3 工具脚本放置规则

- **通用/共享工具** → `agent/tools/<module>.py`：
  - 当前包括 `attachment.py`、`dictionary.py`、`reference.py`、`knowledge.py`、`drawing.py`、`ppt.py`。
  - 工具实现放这里，可被多个 skill 或子 Agent 通过 `tool_scripts` 引用。
- **技能专用生成/渲染/索引脚本** → `agent/skills/<skill>/scripts/`：
  - 例如 `drawing/scripts/charts.py`（SVG 渲染与校验）、`ppt/scripts/pptx_writer.py`（PPTX 生成）、`knowledge/scripts/kb/`（检索排序）、`knowledge/scripts/workspace/`（附件解析存储）。
  - 工具 builder 仍放 `agent/tools/`，通过导入这些脚本复用实现。
- 不在 `scripts/` 下再放 `tools.py`（除非未来确实需要很复杂的技能私有工具集，并应同步更新 `agent/tools/` 的共享边界说明）。

### 2.4 懒加载与 `skill_call` 规则

- 子 Agent 基础 Toolkit 只有 `Skill` + `skill_call`；不要绕过 `skill_call` 直接把业务 `FunctionTool` 塞进子 Agent 的 Toolkit。
- `tool_scripts` 中指向的模块必须只在 `skill_runner` 首次调用该技能时才被 import；因此：
  - 不要在 `agent/tools/__init__.py` 中 import 技能专用模块（例如 `drawing.py` / `ppt.py`）导致提前加载。
  - 通用共享模块可按需导出，但要确认不会引入循环依赖。
- 同一技能多个 builder 可以合并工具；**同一技能内工具名不能重复**，否则 `skill_runner` 报错。

---

## 3. Middleware 规范（`agent/middleware/`）

### 3.1 目录与命名

- 简单中间件：`agent/middleware/<name>.py`。
- 带独立依赖（client/prompts/renderer）的中间件：使用包目录 `agent/middleware/<name>/`，例如：
  ```text
  agent/middleware/prefetch/
  ├─ __init__.py          # 对外导出 FreshnessPrefetchMiddleware 等
  ├─ middleware.py        # FreshnessPrefetchMiddleware
  ├─ search_client.py     # 隔离检索客户端
  └─ prompts.py           # 中间件提示词
  ```
- 类名采用 `<Purpose>Middleware`，继承 `agentscope.middleware.MiddlewareBase`。
- 中间件专用的提示词、客户端、数据类放中间件自己的文件/包内，不要放回顶层 `agent/`。

### 3.2 注册与顺序

- **只注册在主 Agent**：在 `agent/main_agent.py` 的 `build_main_middlewares()` 中按契约顺序注册，目前固定为：
  ```python
  middlewares = [FreshnessPrefetchMiddleware(...), ThinkingRouterMiddleware(...)]
  # 外层先收到事件：Prefetch 在外层，Router 在内层
  ```
- 新中间件如果依赖 Router 决策，必须放在 Router 外层并在 docstring 写清依赖和失败降级行为；不要随意改变现有顺序。
- 子 Agent 不继承对话中间件；如果需要子 Agent 专用行为，优先扩展 `AgentSubAgent` 配置或技能，不要把中间件塞进子 Agent。
- 在 `agent/middleware/__init__.py` 导出公共类（如主 Agent/测试需要），并更新 README / 架构文档。

### 3.3 实现要求

- 能在异常、超时、模型/网络失败时**降级并恢复原状态**（模型、`max_iters`、状态表清理等用 `finally` 保证）。
- 预算、阈值、超时优先从 `dictionary/quantification.yml` 读取，`agent/config.py` 的 `Settings` 作为环境变量覆盖/回退；不要把魔法数散落在代码里。
- 日志用 `agentscope.logger` 或模块 logger，只记录必要元信息，不打印用户正文/密钥。
- 不把外部检索结果或中间状态写入 `AgentState` 持久历史（避免污染上下文/隐私）。
- 新增配置项时在 `Settings`（`agent/config.py`）、`.env.example`、README 配置表中同步登记。
- 测试放 `tests/test_<name>.py`，必须可完全离线运行（FakeChatModel/FakeResponse）。

---

## 4. Tool 规范（`agent/tools/` 与技能脚本）

### 4.1 Tool builder 约定

所有通过 `tool_scripts` 引用的 builder 必须使用统一签名：

```python
from typing import TYPE_CHECKING, Any
from agentscope.tool import FunctionTool, ToolBase, ToolChunk, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision

if TYPE_CHECKING:
    from ..subagent.base import SubAgentContext


def build_example_tools(
    runtime: Any,
    bundle: Any,
    context: SubAgentContext,
) -> list[ToolBase]:
    async def example_tool(query: str, top_k: int = 5) -> ToolChunk:
        """工具的中文说明（模型看不到 schema 之外的额外文档时也需可读）。"""
        ...
        return ToolChunk(content=[TextBlock(text="结果")], state=ToolResultState.SUCCESS)

    return [
        FunctionTool(
            example_tool,
            name="example_tool",
            description="面向模型的中文工具描述：何时用、输入输出是什么",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索词"},
                    "top_k": {"type": "integer", "description": "返回条数", "default": 5},
                },
                "required": ["query"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=PermissionDecision(
                behavior=PermissionBehavior.ALLOW,
                message="自动允许。",
            ),
        ),
    ]
```

要求：

1. **显式 `input_schema`**：每个工具必须提供 JSON Schema（含 `required`、默认值、约束、`enum`）；不要依赖函数注解自动推断。
2. **命名**：使用 `snake_case`，并体现领域前缀，如 `attachment_*`、`dictionary_*`、`drawing_*`、`ppt_create`；工具名在同一 skill 内唯一。
3. **权限**：只读或仅写入本地 `data/outputs/` 的工具使用 `PermissionDecision(ALLOW)`；涉及外部副作用、执行命令或删除数据的工具需要人工确认，不得静默 ALLOW。
4. **类型标注**: builder 中对 `context` 的类型导入放 `TYPE_CHECKING`，避免运行时循环依赖；外层函数对 `runtime`、`bundle`、`context` 做懒访问。
5. **产物落盘**：一律通过 `context.save_artifact(kind=..., content=..., suffix=..., filename=..., default_stem=..., description=..., subdir=...)` 保存，自动做文件名清洗、去重和 `data/outputs/...` 相对路径登记；不要直接拼用户提供的路径。
6. **返回值**：统一返回 `ToolChunk`。可预期失败（参数/业务校验）返回清晰错误文本（或抛 `ValueError` 由 `skill_runner` 转成错误结果），工具结果应包含文件名与相对路径，便于主 Agent 转述。
7. **输出正文**：工具实现里的 `description` 与 `SKILL.md` 参数表保持同步；新增/删除参数必须同时修改两处。
8. **无状态与隔离**：不要依赖模块级可变状态；工具工厂每次运行接收新的 `SubAgentContext`，产物通过 `context.artifacts` 收集。
9. **共享与专用**：跨技能复用放 `agent/tools/`；只有单一技能使用的渲染/索引/生成实现放 `agent/skills/<skill>/scripts/`，由 `agent/tools/` 的 builder 导入。
10. **导入方式**：技能脚本中跨项目模块使用绝对导入（如 `from agent.dictionary import ...`），同脚本包内用相对导入（如 `from .charts import ...`）；这些脚本可能通过 `importlib` 动态加载，避免依赖固定的相对层级。

### 4.2 委派工具

`agent/subagent/config/tools.py` 的 `subagent_list` / `subagent_run` 只暴露给主 Agent，不要放进业务技能；修改子 Agent 调度相关能力时改这里和 `config/registry.py`。

---

## 5. 目录与 `__init__.py` 约定

- `__init__.py` 只在需要对外导出公共 API、定义 `__version__` 或包级初始化时保留（如 `agent/__init__.py`、`agent/subagent/__init__.py`、`agent/tools/__init__.py`、`agent/middleware/__init__.py`）。
- `agent/skills/**`、子 Agent 配置目录不需要 `__init__.py`（Python 3 命名空间包即可导入）。
- 不要新增空文档字符串式 `__init__.py`。
- 新增/迁移文件时同步更新：
  - README 的目录结构 `/api/...` 说明；
  - `docs/architecture.md` 对应章节；
  - 测试中的导入路径与 `mock.patch` 路径。

---

## 6. 新增功能检查清单

新增子 Agent / 技能 / 工具 / 中间件后逐项确认：

- [ ] 配置文件只做声明，未包含业务实现脚本与长提示词。
- [ ] `SKILL.md` 有合法 frontmatter（`name`、`description`），工具名/参数/默认值与 `input_schema` 完全一致。
- [ ] `agent.py` 的 `skills` 包含技能名，`tool_scripts` 显式引用对应 builder，且 builder 签名正确。
- [ ] 工具脚本通过 `skill_call` 可执行；错误参数、未知工具、未知技能返回明确错误。
- [ ] 需要写文件的工具使用 `context.save_artifact`，产物落在 `data/outputs/<subdir>/`，不覆盖同名文件。
- [ ] 没有在子 Agent 基础 Toolkit 中直接注册业务 `FunctionTool`（保持 `Skill` + `skill_call` 的懒加载结构）。
- [ ] 中间件只在主 Agent 注册且顺序契约未破坏；异常可降级。
- [ ] 新配置项同步 `Settings` / `.env.example` / README。
- [ ] 添加离线测试并运行：
  ```bash
  .venv/Scripts/python.exe -m unittest discover -s tests -t .
  ```
- [ ] README、`docs/architecture.md`、本规范涉及的目录示例已同步更新。
