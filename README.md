# HSL-Agent · 知识助手 Agent

基于 **AgentScope 2.0.13** 的知识助手，按 [`docs/architecture.md`](docs/architecture.md) 落地实现：

- **附件结构化总结 Skill**（`agent/skills/attachment-summary/`）：`SKILL.md` + 场景索引/提炼规则 + 7 个场景模板 + `attachment_*` 工具与工作区归一化文档。
- **Thinking 路由中间件**（`ThinkingRouterMiddleware`）：每轮新回复联合分类 `mode ∈ {simple, medium, complex}` 与 `need_search`，切换主模型档位与 `max_iters`，失败走启发式兜底并恢复原模型。
- **时效性信息预取中间件**（`FreshnessPrefetchMiddleware`）：隔离小模型带 `enable_search` 联网，仅基于干净历史与当前问题生成摘要，经 `on_system_prompt` 以 `<fresh_info>` 块注入本轮系统提示词，不写入 `AgentState`；当前聊天 LLM 固定为 DeepSeek（无服务端联网），该中间件按顺序契约注册但预取禁用。
- **资料库 `dictionary/`**：供 Agent 引用（术语、场景、参考材料）与量化（指标公式、阈值、预算、词表）。
- **百炼决策模型重排**（`agent/skills/knowledge/scripts/kb/decision_scorer.py`）：仅用于资料库材料检索的候选片段相关性重排，不参与聊天 LLM；未配置、超时或失败时自动回退本地 BM25。
- **子 Agent 体系**（`agent/subagent/`）：知识库助手、绘图 Agent、PPT Agent 作为并列子 Agent 注册在统一注册表中；主助手通过 `subagent_list` / `subagent_run` 委派任务，产物统一写入 `data/outputs/<agent>/`。

## 目录结构

```text
SelfAgent/
├─ docs/architecture.md              # 架构设计文档
├─ agent/                            # AgentScope 部分
│  ├─ config.py                      # .env / 环境变量配置（聊天 LLM 固定 DeepSeek）
│  ├─ history.py                     # 干净历史构建器（Router 与 Prefetch 共用）
│  ├─ dictionary.py                  # 资料库加载、检索、指标量化计算
│  ├─ main_agent.py                  # 主 Agent 装配：委派工具 + 路由/预取中间件
│  ├─ agent_factory.py               # Runtime：模型 / 共享存储 / 子 Agent 注册表装配
│  ├─ subagent/                      # 并列子 Agent 体系
│  │  ├─ knowledge.py                # 知识库助手子 Agent 配置（system_prompt / skills / tool_scripts / tools / mcps / max_iters）
│  │  ├─ drawing.py                  # 绘图子 Agent 配置
│  │  ├─ ppt.py                      # PPT 子 Agent 配置
│  │  └─ config/                     # 子 Agent 基础设施
│  │     ├─ base.py                  # SubAgentConfig / SubAgentContext / Artifact / MCP 与 Skill 装载
│  │     ├─ registry.py              # 子 Agent 注册表、别名解析与委派执行
│  │     ├─ skill_runner.py          # 技能脚本懒加载与通用 skill_call 调度工具
│  │     └─ tools.py                 # subagent_list / subagent_run 委派工具
│  ├─ session.py                     # 会话状态持久化、对话事件流转
│  ├─ run.py                         # 命令行入口
│  ├─ middleware/
│  │  ├─ router.py                   # ThinkingRouterMiddleware
│  │  ├─ prompts.py                  # 路由分类提示词
│  │  └─ prefetch/                   # 时效性预取中间件及其客户端
│  │     ├─ __init__.py              # 导出 FreshnessPrefetchMiddleware 等
│  │     ├─ middleware.py            # FreshnessPrefetchMiddleware
│  │     ├─ search_client.py         # FreshnessPrefetcher / Brief / fresh_info 渲染
│  │     └─ prompts.py               # 预取小模型提示词
│  ├─ tools/                         # 通用/共享工具脚本目录（可跨 skill / 子 Agent 复用）
│  │  ├─ README.md                   # 目录说明与新增通用脚本步骤
│  │  ├─ attachment.py               # attachment_outline / read / find / build_cards
│  │  ├─ dictionary.py               # dictionary_lookup / entry / compute / quantify
│  │  ├─ reference.py                # reference_read（只读技能模板/资料库）
│  │  ├─ knowledge.py                # 组装上面三个 builder 为知识库技能工具集
│  │  ├─ drawing.py                  # drawing_chart / drawing_create_svg 工具定义
│  │  └─ ppt.py                      # ppt_create 工具定义
│  └─ skills/                        # 技能目录：SKILL.md（说明+参数文档）+ scripts/（懒加载工具实现）
│     ├─ knowledge/                  # 知识库助手技能
│     │  ├─ SKILL.md                 # 工作规范 + 工具参数说明
│     │  └─ scripts/
│     │     ├─ kb/                   # 知识库本地检索与重排脚本
│     │     │  ├─ chunking.py        # 材料切块
│     │     │  ├─ material_index.py  # SQLite FTS5 + BM25 索引
│     │     │  ├─ decision_scorer.py # 百炼决策模型重排（失败回退 BM25）
│     │     │  ├─ rank_extension.py  # 本地排序扩展加载
│     │     │  ├─ tokenizer.py       # jieba 分词
│     │     │  └─ native/            # sag_rank.c 及 SQLite 头文件
│     │     └─ workspace/            # 附件解析与归一化文档存储
│     │        ├─ parsers.py         # PDF/Word/HTML/Markdown/转写稿 → 带锚点文本块
│     │        └─ store.py           # 归一化文档存储、大纲、切块、块检索
│     ├─ drawing/                    # 绘图技能
│     │  ├─ SKILL.md
│     │  └─ scripts/charts.py       # SVG 渲染与校验脚本（工具定义在 agent/tools/drawing.py）
│     ├─ ppt/                        # PPT 技能
│     │  ├─ SKILL.md
│     │  └─ scripts/pptx_writer.py  # PPTX 生成脚本（工具定义在 agent/tools/ppt.py）
│     └─ attachment-summary/         # 附件结构化总结技能（SKILL.md + 7 场景模板 reference/）
├─ dictionary/                       # 资料库（引用与量化）
│  ├─ README.md                      # 资料库说明
│  ├─ glossary.yml                   # 术语词典（46 条）
│  ├─ quantification.yml             # 阈值、预算、打分权重、16 个可计算指标公式
│  ├─ scenarios.yml                  # 总结场景清单（7 个场景，与技能索引一致）
│  ├─ lexicons.yml                   # 时效词/联网词/省略触发词/分析意图词
│  └─ materials/                     # 可放入自定义参考文档（.md/.markdown/.txt）
├─ fronthand/                        # WebUI（前端 + Starlette 后端）
│  ├─ README.md                      # WebUI 说明
│  ├─ server.py                      # REST + SSE 后端
│  └─ static/                        # index.html / style.css / app.js / markdown.js
├─ tests/                            # unittest 离线测试（122 项）
├─ Dockerfile                        # 镜像构建（Python 3.12-slim）
├─ docker-compose.yml                # 容器编排（挂载 agent-data 卷）
├─ .env.example                      # 环境变量模板
└─ requirements.txt

```
data是动态数据，dictionary是静态数据-material是知识库。
## 快速开始

环境：项目自带虚拟环境 `.venv`（Python 3.15，已安装 `agentscope==2.0.13`、`starlette`、`uvicorn`、`pypdf`、`PyYAML` 等）。

1. 配置模型密钥（聊天 LLM 只使用 DeepSeek；百炼仅用于资料库决策模型）：

```bash
cp .env.example .env
# DeepSeek 聊天模型（三档 + 路由分类）:
#   DEEPSEEK_API_KEY=sk-xxxx
# 阿里云百炼决策模型（可选，仅用于资料库材料重排）:
#   DASHSCOPE_API_KEY=sk-xxxx
#   DASHSCOPE_WORKSPACE_ID=llm-xxxx
```

2. 启动 WebUI：

```bash
.venv/Scripts/python.exe -m fronthand.server
# 打开 http://127.0.0.1:8000
```

3. 或使用命令行：

```bash
.venv/Scripts/python.exe -m agent.run
.venv/Scripts/python.exe -m agent.run --once "总结这份附件并列出行动项" --attach path/to/report.pdf
```

4. 运行测试（无需 API Key，全部使用脚本化的假模型）：

```bash
.venv/Scripts/python.exe -m unittest discover -s tests -t .
```

## Docker 部署与更新

镜像在构建时把 `agent/`、`dictionary/`、`fronthand/` 打进镜像（`Dockerfile`），代码不随宿主机或 GitHub 自动变化；`docker-compose.yml` 仅把 `agent-data` 卷挂载到 `/app/data` 持久化会话与工作区数据。

```bash
# 首次启动 / 代码或 requirements.txt 更新后重新构建并启动
docker compose up -d --build

# 仅修改 .env 后让环境变量生效
docker compose up -d --force-recreate
```

- `docker compose restart` 不会重新构建镜像，代码不会更新；
- 推送 GitHub 不会自动更新已部署容器：本地改代码后直接 `--build`，服务器部署需先 `git pull` 再 `--build`；
- 重新构建不会清空 `agent-data` 卷中的数据。

## 使用 DeepSeek API

聊天 LLM 统一使用 DeepSeek：设置 `DEEPSEEK_API_KEY=sk-...` 即可，所有主对话、路由分类都走 DeepSeek 官方 API（OpenAI 兼容端点，`DEEPSEEK_BASE_URL` 可改指向代理/网关）。阿里云百炼（DashScope）不参与聊天 LLM，只用于资料库决策模型重排（`DASHSCOPE_API_KEY` + `DASHSCOPE_WORKSPACE_ID`）。默认模型按 `agentscope==2.0.13` 的模型卡选取当前在售型号：

| 档位 | 默认模型 | thinking 设置 |
| --- | --- | --- |
| simple（fast） | `deepseek-flash` | 关闭（`thinking.type=disabled`） |
| medium（standard，默认档） | `deepseek-flash` | 跟随供应商默认 |
| complex（strong） | `deepseek-v4-pro` | 开启 + `reasoning_effort="high"` |
| 路由分类器 classifier | `deepseek-flash` | 关闭、`stream=False`、`temperature=0`、`max_tokens=300` |
| 时效预取 prefetch | 无 | — |

> 注意：`deepseek-chat` / `deepseek-reasoner` 在 AgentScope 2.0.13 模型卡中已标记为 sunset（`deprecated_at: 2026-07-24`，已下线），因此默认使用上面的在售型号。可用 `AGENT_FAST_MODEL` / `AGENT_STANDARD_MODEL` / `AGENT_STRONG_MODEL` / `AGENT_CLASSIFIER_MODEL` 覆盖。

**DeepSeek 下的时效性预取**：DeepSeek 官方 API 没有 DashScope 的 `enable_search` 服务端联网能力，因此：

- `FreshnessPrefetchMiddleware` 仍按顺序注册（保持顺序契约），但 `prefetcher=None` 视为禁用：**不注入 `<fresh_info>`**，日志告警一次；
- 路由仍会判定 `need_search`，界面徽章显示「需要联网」+「预取不可用」，模型只基于已有知识回答时效问题（系统提示词要求其说明无法确认最新信息、提示用户核实）；
- 指标知识、附件总结 Skill、资料库引用/量化、轻量路由等其余能力不受影响（分类用结构化输出 = DeepSeek function calling，AgentScope 内置 `auto` / 关闭思考等降级策略）；
- 如果以后需要联网预取，可自行接入外部搜索工具替代预取（不会切回百炼聊天 LLM）。

## 配置项（`.env` / 环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 空 | DeepSeek 聊天模型密钥；未配置时界面可打开，对话返回明确提示 |
| `DASHSCOPE_API_KEY` | 空 | 阿里云百炼密钥，仅用于资料库决策模型，不用于聊天 LLM |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | DeepSeek API 地址，可指向代理/网关 |
| `AGENT_FAST_MODEL` | `deepseek-flash` | simple 档（关闭 thinking） |
| `AGENT_STANDARD_MODEL` | `deepseek-flash` | medium 档（默认档） |
| `AGENT_STRONG_MODEL` | `deepseek-v4-pro` | complex 档（开启 thinking + `reasoning_effort=high`） |
| `AGENT_CLASSIFIER_MODEL` | `deepseek-flash` | 路由分类小模型（`stream=False`、关闭 thinking） |
| `AGENT_PREFETCH_ENABLED` | `true` | 是否启用时效性预取中间件（DeepSeek 下始终不可用） |
| `AGENT_ROUTER_TIMEOUT` | `6` 秒 | 路由分类超时；超时后走启发式兜底（仍会切到 medium 档） |
| `AGENT_DICTIONARY_DIR` | `./dictionary` | 资料库目录 |
| `DASHSCOPE_WORKSPACE_ID` | 空 | 百炼业务空间 ID；与 `DASHSCOPE_API_KEY` 一起配置后启用资料库决策模型重排 |
| `DASHSCOPE_DECISION_REGION` | `cn-beijing` | 决策模型地域（`cn-beijing`/`ap-southeast-1`/`us-east-1`/`eu-central-1`/`ap-northeast-1`/`cn-hongkong`） |
| `DASHSCOPE_DECISION_MODEL` | `decision-model` | 百炼决策模型名 |
| `DASHSCOPE_DECISION_ENDPOINT` | 空 | 可选，直接指定完整 `.../compatible-mode/v1/systemone` 端点（覆盖 workspace/region 拼接） |
| `AGENT_DECISION_ENABLED` | `true` | 是否启用决策模型重排；未配置密钥/空间时自动回退 BM25 |
| `AGENT_DECISION_TIMEOUT` | `8.0` | 决策模型请求超时（秒）；超时/失败时回退 BM25 |
| `AGENT_DATA_DIR` | `./data` | 会话、工作区与 `data/kb` 索引数据 |
| `AGENT_TIMEZONE` | `Asia/Shanghai` | 注入模型的时间时区、路由/预取提示词中的时区 |
| `WEBUI_HOST` / `WEBUI_PORT` | `127.0.0.1` / `8000` | WebUI 监听地址 |
| `WEBUI_MAX_UPLOAD_MB` | `25` | 单附件大小上限 |

> 路由/预取的预算（历史轮数与字数、超时、摘要字数、事实条数、TTL、各档 `max_iters`）以 `dictionary/quantification.yml` 的 `budgets` 为准；阈值与词表分别见 `thresholds` 与 `lexicons.yml`。

## 资料库 `dictionary/`（引用与量化）

| 文件 | 内容 |
| --- | --- |
| `glossary.yml` | 术语词典：总结规范（锚点、证据卡、材料未提及、压缩率…）、会议、研究、合同、财务、学习等领域词条 |
| `quantification.yml` | 单遍阈值 12000 token、切块 1200–2000 token、压缩率 8%–15%、路由/预取预算、四维打分权重；16 个可计算指标（同比、环比、毛利率、净利率、ROE、ROA、资产负债率、流动比率、速动比率、CAGR、占比等） |
| `scenarios.yml` | 7 个总结场景（`meeting_minutes`、`research_digest`、`contract_review`、`financial_report`、`learning_notes`、`longform_gist`、`generic`）的模板路径、重点、关键词与权重 |
| `lexicons.yml` | 时效词、显式联网/禁网短语、省略/重做触发词、附件深度分析意图词 |
| `materials/` | 用户可放置的参考材料（`.md`/`.markdown`/`.txt`，支持子目录）；由本地 SQLite FTS5 + BM25 + jieba 分词增量索引，配置百炼决策模型后对其候选片段做相关性重排，返回相对路径与行号 |

Agent 侧资料库工具：

- `dictionary_lookup(query, category="", top_k=5)` — 检索术语/场景/材料；
- `dictionary_entry(entry_id)` — 读取词条、场景或指标口径完整内容；
- `dictionary_compute(metric, inputs)` — 按公式安全求值（仅允许 `+ - * / **` 与 `abs`）；
- `dictionary_quantify(doc_id="", text="")` — 估计 token、单遍/分块路径、预计分块数、目标输出长度区间、推荐场景。

Router 的兜底启发式、省略继承、附件意图升级与预算，以及附件切块/证据卡工具，也都直接读取 `dictionary/`，因此调整阈值或词表后重启即生效。

## 子 Agent 体系（`agent/subagent/`）

主 Agent（`agent/main_agent.py`，`main_assistant`）负责对话编排：简单问题直接回答，专业任务通过 `subagent_list` / `subagent_run` 委派给并列子 Agent。知识库助手不再担任主 Agent，而是与绘图、PPT 并列注册：

| 名称 | 标题 | Skills（`agent/skills/`） | 技能 scripts 中的工具 | MCP | max_iters |
| --- | --- | --- | --- | --- | --- |
| `knowledge` | 知识库助手 | `knowledge`、`attachment-summary` | `attachment_*`、`dictionary_*`、`reference_read` | 可配置，默认空 | 12 |
| `drawing` | 绘图 Agent | `drawing` | `drawing_chart`、`drawing_create_svg` | 可配置，默认空 | 10 |
| `ppt` | PPT Agent | `ppt` | `ppt_create` | 可配置，默认空 | 10 |

- **Skill + scripts 懒加载**：每个技能由 `SKILL.md`（工作规范 + 工具参数文档）与可选的专用生成脚本组成（`drawing/scripts/charts.py`、`ppt/scripts/pptx_writer.py`）；工具 builder 统一放在 `agent/tools/`（`knowledge.py`、`drawing.py`、`ppt.py`）。子 Agent 的基础 Toolkit 不再注册业务工具，只有 `Skill` 和很小的通用调度工具 `skill_call`（三个子 Agent 的工具 schema 由约 4.8k / 1.7k / 1.7k 字符降至约 1.0k 字符）；模型先 `Skill("<name>")` 阅读技能说明，再通过 `skill_call(skill=..., tool=..., arguments={...})` 执行，`agent.py` 的 `tool_scripts` 指向的 builder 模块在首次调用时才被导入，参数经 JSON Schema 校验。
- **声明式配置**：每个子 Agent 的 `agent.py` 只声明 `SubAgentConfig`（`system_prompt` / `skills` / `tool_scripts` / `tools` / `mcps` / `max_iters` / `model_tier` / `middlewares`），不包含实现脚本；`tool_scripts` 显式引用该子 Agent 的工具 builder，例如 `("drawing", "agent.tools.drawing:build_drawing_tools")`，由 `skill_runner` 在首次 `skill_call` 时懒加载；`tools` 列出可调用工具名，便于 `/api/subagents` 展示。
- **Skill 注入**：`skills` 指向 `agent/skills/` 下的技能目录，运行时逐个用 `LocalSkillLoader` 注入 Toolkit（`<agent-skills>` 列表 + `Skill` 工具）。`knowledge` 同时加载 `attachment-summary`（7 个场景模板与 `reference/` 通过 `reference_read` 读取）。
- **MCP 配置**：`mcps` 接受字典元组，支持 `type: "stdio"`（`command` / `args` / `env` / `cwd`）与 `type: "http"`（`url` / `headers` / `timeout`），`enabled: false` 可临时停用；运行时转换为 AgentScope `MCPClient`，有状态连接在任务结束后自动关闭。
- **ReAct 轮数**：`max_iters` 直接作为子 Agent 的 `ReActConfig(max_iters=...)`，可在各自 `agent.py` 调整。
- **中间件与路由**：`ThinkingRouterMiddleware` / `FreshnessPrefetchMiddleware` 保留在主 Agent（`agent/main_agent.py`），负责对话分档与 `<fresh_info>` 注入；子 Agent 在独立 `AgentState` 中运行，不继承对话中间件。
- **当前 agent/ 下工具与中间件注册文件**：
  - 工具脚本：`agent/tools/` 放工具 builder（`attachment.py`、`dictionary.py`、`reference.py`、`knowledge.py`、`drawing.py`、`ppt.py`）；技能专用生成/渲染脚本放 `agent/skills/<skill>/scripts/`（`drawing/scripts/charts.py`、`ppt/scripts/pptx_writer.py`）。两者都由 `agent/subagent/config/skill_runner.py` 在首次 `skill_call` 时按子 Agent 配置里的 `tool_scripts` 懒加载执行；`agent/subagent/config/tools.py` 保留 `subagent_list` / `subagent_run` 委派工具；
  - 中间件：`agent/middleware/router.py`（`ThinkingRouterMiddleware`）、`agent/middleware/prefetch/middleware.py`（`FreshnessPrefetchMiddleware`），在 `agent/main_agent.py` 的 `build_main_middlewares` 中注册。
- **产物目录**：所有子 Agent 产物写入 `data/outputs/`（图表 `data/outputs/drawing/*.svg`，演示文稿 `data/outputs/ppt/*.pptx`），同名文件自动追加 `-2` 等后缀。WebUI 后端提供 `GET /api/subagents` 查看子 Agent 清单（含 skills / tools / mcps / max_iters），`GET /api/outputs/{path}` 获取产物文件。
- **安全约束**：模型手写的 SVG 经 `validate_svg` 校验（拒绝 `<script>`、事件属性、`javascript:` 链接、外部资源引用与 DOCTYPE）；文件名经 `sanitize_filename` 去掉路径分隔符并规避 Windows 保留名；PPTX 使用纯标准库生成，不依赖第三方库。
- **扩展新子 Agent / 技能**：工具 builder 放 `agent/tools/`（提供 `build_*_tools(runtime, bundle, context) -> list[ToolBase]`）；新增 `agent/skills/<skill>/SKILL.md`（写清工具名与参数），生成/渲染等专用脚本放 `agent/skills/<skill>/scripts/`；在子 Agent 配置（`agent/subagent/<name>.py`）中把 `<skill>` 加入 `skills`，在 `tool_scripts` 中显式引用 builder（`("<skill>", "agent.tools.<module>:build_*_tools")`），`system_prompt` 引导先 `Skill` 再 `skill_call`，最后在 `build_subagent_registry` 注册子 Agent。

## 运行时行为要点

- **中间件顺序契约**：`middlewares=[FreshnessPrefetchMiddleware, ThinkingRouterMiddleware]`（Router 在内层，先收到 `ReplyStartEvent` 写决策并切模型；Prefetch 在外层读决策并预取）。若顺序颠倒，Prefetch 读不到决策会记录错误并跳过预取，主回复不受影响。
- **干净历史**：`agent/history.py`，只取 `state.context` 中 user/assistant 的可见 `TextBlock`，剔除 thinking / 工具调用 / 工具结果 / Hint / Data 块；助手消息含工具块时只保留最后一个工具块之后的文本，最近 3 轮，单条 400/500 字、总量 1800 字预算。
- **时效预取**：仅本轮内存表 `(session_id, reply_id)` 持有摘要，`on_system_prompt` 按当前 `reply_id` 注入 `<fresh_info>`；`ReplyEndEvent` 后清理，HITL 挂起时保留并受 TTL（600s）约束，续跑复用或过期重取。`ok` / `miss` / `error` 三态都会注入对应的短提示块，外部内容经过标签转义防止提示注入。
- **附件工具权限**：所有内置只读工具通过 `PermissionDecision(ALLOW)` 自动允许，无需人工确认。
- **数据落盘**：`data/sessions/<id>/{meta.json, state.json, transcript.json}`；归一化文档在 `data/workspace/docs/<doc_id>.json`（含大纲、块、证据卡缓存）。
