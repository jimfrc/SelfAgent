# -*- coding: utf-8 -*-
"""Dictionary tools: let the agent reference (引用) and quantify (量化)."""
from __future__ import annotations

from typing import Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from ..dictionary import Dictionary
from agent.skills.knowledge.scripts.workspace.store import WorkspaceStore

READ_ONLY_ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="只读资料库工具，自动允许。",
)


def _chunk(text: str) -> ToolChunk:
    return ToolChunk(
        content=[TextBlock(text=text)],
        state=ToolResultState.SUCCESS,
    )


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def build_dictionary_tools(
    dictionary: Dictionary,
    *,
    store: WorkspaceStore | None = None,
) -> list[ToolBase]:
    """Create dictionary tools bound to ``dictionary`` (and optional store)."""

    async def dictionary_lookup(
        query: str,
        category: str = "",
        top_k: int = 5,
    ) -> ToolChunk:
        """检索资料库（术语词典、总结场景、参考材料），返回命中的条目 id 与摘要。"""
        query = (query or "").strip()
        if not query:
            raise ValueError("query 不能为空")
        k = max(1, min(int(top_k or 5), 10))
        hits = dictionary.lookup(query, category=category, top_k=k)
        if not hits:
            hint = ""
            if category:
                hint = f"（category='{category}'，可留空搜索全部类别；术语类别: method/summary/meeting/research/contract/finance/learning/general，或 scenario/material）"
            return _chunk(f"资料库中没有找到与 '{query}' 匹配的条目{hint}。")
        lines = [f"资料库检索 '{query}' 命中 {len(hits)} 条："]
        for hit in hits:
            lines.append(
                f"- [{hit['type']}:{hit['id']}] {hit['title']}（{hit['category']}）: {hit['snippet']}",
            )
        if any(h["type"] == "term" for h in hits):
            lines.append("调用 dictionary_entry(entry_id=...) 查看词条完整定义与使用规范。")
        if any(h["type"] == "material" for h in hits):
            lines.append("material 条目 id 形如 文件名#L行号，可据此在回答中引用资料出处。")
        return _chunk("\n".join(lines))

    async def dictionary_entry(entry_id: str) -> ToolChunk:
        """读取资料库中某个词条、场景或指标的完整内容。"""
        key = (entry_id or "").strip()
        if not key:
            raise ValueError("entry_id 不能为空")
        if key.startswith("material:"):
            key = key[len("material:") :]
        if "#L" in key and not dictionary.entry(key):
            filename, _, line = key.partition("#L")
            text = dictionary.material_text(filename)
            if text is None:
                raise ValueError(f"资料库中没有材料条目 '{entry_id}'")
            lines = text.splitlines()
            try:
                start = max(0, int(line) - 1)
            except ValueError:
                start = 0
            excerpt = "\n".join(lines[start : start + 30])
            return _chunk(
                f"[material:{key}] {filename} 第 {start + 1} 行起:\n{excerpt}",
            )
        entry = dictionary.entry(key)
        if entry is None:
            raise ValueError(
                f"资料库中没有条目 '{entry_id}'。请先用 dictionary_lookup 查找条目 id。",
            )
        kind = entry.get("type")
        if kind == "scenario":
            lines = [
                f"[scenario:{entry.get('id')}] {entry.get('title')}",
                f"模板: {entry.get('template')}",
                f"提炼重点: {entry.get('focus')}",
                f"关键词: {', '.join(str(x) for x in entry.get('keywords', []) or [])}",
                f"意图动词: {', '.join(str(x) for x in entry.get('intent_verbs', []) or [])}",
                f"选择权重: {entry.get('weight')}",
            ]
            return _chunk("\n".join(lines))
        if kind == "metric":
            lines = [
                f"[metric:{entry.get('id', '').replace('metric:', '')}] {entry.get('name')}",
                f"公式: {entry.get('formula')}",
                f"输入变量: {', '.join(str(x) for x in entry.get('inputs', []) or [])}",
                f"单位: {entry.get('unit', '')}",
                f"说明: {entry.get('description', '')}",
                "用 dictionary_compute(metric=..., inputs={...}) 计算。",
            ]
            return _chunk("\n".join(lines))
        lines = [
            f"[{entry.get('id')}] {entry.get('term')}（{entry.get('category', 'general')}）",
            f"别名: {', '.join(str(x) for x in entry.get('aliases', []) or []) or '无'}",
            f"定义: {entry.get('definition', '')}",
        ]
        if entry.get("how_to_use"):
            lines.append(f"使用规范: {entry.get('how_to_use')}")
        if entry.get("metric"):
            lines.append(f"关联量化指标: {entry.get('metric')}（可用 dictionary_compute 计算）")
        if entry.get("related"):
            lines.append(f"相关词条: {', '.join(str(x) for x in entry.get('related', []) or [])}")
        return _chunk("\n".join(lines))

    async def dictionary_compute(
        metric: str,
        inputs: dict[str, Any],
    ) -> ToolChunk:
        """按资料库中的指标口径计算量化指标（如同比增长率、毛利率、资产负债率、CAGR）。"""
        if not isinstance(inputs, dict):
            raise ValueError("inputs 必须是对象，例如 {\"current\": 120, \"previous\": 100}")
        try:
            result = dictionary.compute(metric, inputs)
        except ZeroDivisionError as exc:
            raise ValueError(f"无法计算 {metric}：{exc}") from exc
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        unit = result["unit"]
        value_str = f"{result['value']}"
        inputs_str = ", ".join(f"{k}={v}" for k, v in result["inputs"].items())
        return _chunk(
            f"[{result['metric']}] {result['name']} = {value_str}{unit}\n"
            f"公式: {result['formula']}\n"
            f"输入: {inputs_str}\n"
            f"口径说明: {result['description']}\n"
            "请在输出中保留指标口径与期间，并说明该结果基于你提供的输入数值计算。",
        )

    async def dictionary_quantify(
        doc_id: str = "",
        text: str = "",
    ) -> ToolChunk:
        """量化分析文本或已上传附件：估计 token、推荐处理路径、分块数、目标输出长度区间与可能场景。"""
        doc_id = (doc_id or "").strip()
        if doc_id:
            if store is None:
                raise ValueError("未配置工作区，无法按 doc_id 量化")
            doc = store.get(doc_id)
            if doc is None:
                raise ValueError(f"未找到附件 doc_id='{doc_id}'")
            result = dictionary.quantify_document(doc)
            title = f"附件 {result.get('filename')} ({doc_id})"
        elif (text or "").strip():
            result = dictionary.quantify_text(text)
            title = "输入文本"
        else:
            raise ValueError("请提供 doc_id 或 text 之一")

        scenarios = result.get("suggested_scenarios") or []
        scenario_line = (
            "；".join(f"{s['id']}（{s['title']}，得分 {s['score']}）" for s in scenarios)
            if scenarios
            else "无明显场景信号，建议 generic"
        )
        path_label = (
            "单遍通读"
            if result["recommended_path"] == "single_pass"
            else "分块证据卡（大纲 → 分块证据卡 → 归并 → 渲染 → 校验）"
        )
        lines = [
            f"量化分析: {title}",
            f"- 字符数: {result['chars']}；估计 token: {result['est_tokens']}",
            f"- 单遍阈值: {result['single_pass_threshold']} 估计 token → 推荐路径: {path_label}",
            f"- 单块 token 区间: {result['chunk_tokens_range'][0]}–{result['chunk_tokens_range'][1]}；预计分块数: {result['estimated_chunks']}",
            f"- 目标输出长度（压缩率 {int(result['compression_ratio_range'][0] * 100)}%–{int(result['compression_ratio_range'][1] * 100)}%）: "
            f"约 {result['target_output_chars'][0]}–{result['target_output_chars'][1]} 字符",
            f"- 场景参考: {scenario_line}",
        ]
        if "ocr_suspected" in result:
            lines.append(
                f"- OCR: {'是（结果可能有误，需标注）' if result['ocr_suspected'] else '否'}；块数: {result['blocks']}",
            )
        return _chunk("\n".join(lines))

    return [
        FunctionTool(
            dictionary_lookup,
            name="dictionary_lookup",
            description=(
                "检索内置资料库 dictionary/：术语词典（定义、口径、使用规范）、总结场景清单与参考材料。"
                "当需要确认术语定义、指标口径、总结场景选择或查找参考资料时使用。"
                "category 可留空，或填 term/scenario/material 或 glossary 分类（method/meeting/research/contract/finance/learning/general）。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索词，如“同比”“毛利率”“会议纪要”“风险条款”"},
                    "category": {"type": "string", "description": "可选类别过滤", "default": ""},
                    "top_k": {"type": "integer", "description": "返回条数（1-10）", "default": 5},
                },
                "required": ["query"],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
        FunctionTool(
            dictionary_entry,
            name="dictionary_entry",
            description="读取资料库中某个词条、场景或指标口径的完整内容（entry_id 来自 dictionary_lookup 的返回）。",
            input_schema={
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "条目 id，如 gross-margin、yoy-growth、meeting_minutes 或 文件名#L行号"},
                },
                "required": ["entry_id"],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
        FunctionTool(
            dictionary_compute,
            name="dictionary_compute",
            description=(
                "按资料库量化口径计算指标，避免心算错误。可用指标包括：yoy_growth(同比)、mom_growth(环比)、"
                "gross_margin(毛利率)、net_margin(净利率)、roe、roa、debt_ratio(资产负债率)、current_ratio(流动比率)、"
                "quick_ratio(速动比率)、gross_profit、cagr(复合年均增长率)、absolute_change、percentage_point_change、"
                "ratio_share(占比) 等；也接受指标别名。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "metric": {"type": "string", "description": "指标 id 或别名，如 gross_margin / 毛利率 / CAGR"},
                    "inputs": {
                        "type": "object",
                        "description": "输入变量对象，键为公式变量名，值为数值，例如 {\"revenue\": 1000, \"cost\": 600}",
                        "additionalProperties": {"type": "number"},
                    },
                },
                "required": ["metric", "inputs"],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
        FunctionTool(
            dictionary_quantify,
            name="dictionary_quantify",
            description=(
                "量化文本或已归一化附件：估计 token、是否适合单遍通读、预计分块数与分块大小、"
                "目标输出长度区间（压缩率）、最可能的总结场景。决定总结路径前可调用。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string", "description": "已归一化附件的 doc_id（与 text 二选一）", "default": ""},
                    "text": {"type": "string", "description": "直接待量化文本（与 doc_id 二选一）", "default": ""},
                },
                "required": [],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
    ]
