# fronthand — 知识助手 WebUI

零构建的静态单页前端 + Starlette 后端（SSE 流式输出），直接复用 `agent/` 中的 Agent、中间件、会话管理与会话状态持久化。

## 启动

在项目根目录执行：

```bash
.venv/Scripts/python.exe -m fronthand.server
# 或
.venv/Scripts/python.exe fronthand/server.py
```

打开 `http://127.0.0.1:8000`（可用 `WEBUI_HOST` / `WEBUI_PORT` 修改）。未配置 API Key 时页面仍可打开，侧栏会提示缺少的密钥环境变量。

## 功能

- 会话管理：新建 / 切换 / 删除会话，历史记录持久化到 `data/sessions/<id>/`，刷新或重启后可恢复。
- 附件上传：按钮、拖拽到页面、粘贴剪贴板文件；支持 PDF、Word(.docx)、Markdown、TXT、HTML、SRT/VTT、CSV、JSON；上传即解析为带锚点的归一化文本块存入工作区。
- 流式对话：逐字输出（SSE）、停止生成、自动滚动；Markdown 渲染（标题、表格、代码块、列表、任务清单、引用、链接白名单），无外部 CDN 依赖，可离线使用。
- 路由与预取可视化：每条回复顶部显示路由徽章（简单/中等/复杂档 → fast/standard/strong、是否需要联网、是否降级）与时效预取状态（已获取 / 无结果 / 失败 / 未触发 / 跳过），悬停查看置信度、耗时、模型名。
- 思考过程与工具卡片：`<details>` 折叠显示 thinking 文本；每次工具调用显示工具名、中文说明、状态（调用中/执行中/完成/失败）、参数与结果，可展开查看。
- 浅色 / 深色主题切换，移动端侧栏抽屉。

## 后端接口（`fronthand/server.py`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 静态页面 |
| GET | `/api/health` | 运行状态：是否已配置密钥、各档模型名、资料库统计（不返回密钥） |
| GET / POST | `/api/sessions` | 列出 / 新建会话 |
| GET / DELETE | `/api/sessions/{sid}` | 会话详情（transcript）/ 删除会话 |
| POST | `/api/sessions/{sid}/upload` | multipart 字段 `files`（可多个）→ 返回 `attachments` 与 `errors` |
| POST | `/api/sessions/{sid}/chat` | JSON `{text, attachments: [doc_id]}` → `text/event-stream` SSE 事件流 |
| POST | `/api/sessions/{sid}/cancel` | 取消当前生成（服务端任务取消，输出 `cancelled` + `done`） |

SSE 事件类型：`user`、`start`（含 `route` 与 `prefetch`）、`thinking_start/delta/end`、`text_start/delta/end`、`tool_start/tool_input_delta/tool_call_end`、`tool_result_start/delta/end`、`end`（含 `finished_reason`、`error`、`usage`）、`cancelled`、`error`、`notice`、`custom`、`done`。

## 静态文件

- `static/index.html` — 页面骨架
- `static/style.css` — 主题与布局（CSS 变量，`[data-theme="dark"]`）
- `static/app.js` — 会话、上传、SSE 流解析与增量渲染、主题切换
- `static/markdown.js` — 无依赖、防 XSS 的 Markdown 渲染器（`window.renderMarkdown`）
