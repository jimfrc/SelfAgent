# -*- coding: utf-8 -*-
"""The ``dictionary`` 资料库 loader: terms, metrics, budgets, lexicons.

The agent references this dictionary to:

* look up term definitions and usage rules (glossary),
* compute derived metrics with canonical formulas (quantification.metrics),
* quantify a document/text: token estimate, single-pass vs. chunked path,
  target output length range and likely summary scenario,
* use the same thresholds/budgets/lexicons as the router and prefetcher.
"""
from __future__ import annotations

import ast
import logging
import math
import operator
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .skills.knowledge.scripts.kb.material_index import MaterialIndex

LOG = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_TOKEN_RE = re.compile(r"[a-z0-9_]+", re.IGNORECASE)


def estimate_tokens(text: str) -> int:
    """Rough token estimate: 1 per CJK char, 1 per 4 other chars."""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return int(cjk + other / 4 + 0.5)


def search_terms(text: str) -> set[str]:
    """Tokenize text for lightweight recall (CJK bigrams + latin words)."""
    lowered = (text or "").lower()
    terms: set[str] = set(_TOKEN_RE.findall(lowered))
    cjk_runs = re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", lowered)
    for run in cjk_runs:
        if len(run) == 1:
            terms.add(run)
            continue
        for i in range(len(run) - 1):
            terms.add(run[i : i + 2])
        # Also keep the whole short phrase for exact-ish boosting.
        if len(run) <= 8:
            terms.add(run)
    return terms


_ALLOWED_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}


def safe_eval_formula(formula: str, variables: dict[str, float]) -> float:
    """Evaluate an arithmetic formula with only ``+ - * / **`` and names."""
    if not isinstance(formula, str) or not formula.strip():
        raise ValueError("公式为空")
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"公式语法错误: {exc.msg}") from exc

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(
                node.value,
                (int, float),
            ):
                raise ValueError("公式中只允许数字常量")
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in variables:
                raise ValueError(f"缺少输入变量: {node.id}")
            return float(variables[node.id])
        if isinstance(node, ast.UnaryOp):
            value = _eval(node.operand)
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return value
            raise ValueError("不支持的一元运算")
        if isinstance(node, ast.Call):
            # Only the single-argument ``abs(...)`` helper is allowed.
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "abs"
                and len(node.args) == 1
                and not node.keywords
            ):
                return abs(_eval(node.args[0]))
            raise ValueError("公式只允许 abs() 函数调用")
        if isinstance(node, ast.BinOp):
            op = _ALLOWED_BINOPS.get(type(node.op))
            if op is None:
                raise ValueError("公式只允许 + - * / ** 运算")
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 64:
                    raise ValueError("指数过大")
                if left < 0 and not float(right).is_integer():
                    raise ValueError("负数不能开非整数次方")
            if isinstance(node.op, ast.Div) and right == 0:
                raise ZeroDivisionError("除数为 0")
            try:
                return float(op(left, right))
            except OverflowError as exc:
                raise ValueError("计算结果溢出") from exc
        raise ValueError("公式包含不支持的语法")

    result = _eval(tree)
    if not math.isfinite(result):
        raise ValueError("计算结果不是有限数值")
    return result


@dataclass
class MaterialChunk:
    filename: str
    line: int
    text: str


@dataclass
class Dictionary:
    """Loaded view of the ``dictionary/`` directory."""

    root: Path
    glossary: list[dict] = field(default_factory=list)
    metrics: dict[str, dict] = field(default_factory=dict)
    scenarios: list[dict] = field(default_factory=list)
    quantification: dict = field(default_factory=dict)
    lexicons: dict = field(default_factory=dict)
    index_path: Path | None = None
    refresh_interval: float = 5.0
    decision_scorer: Any = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self._entry_index: dict[str, dict] = {}
        self._material_index: MaterialIndex | None = None
        self.reload()

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------
    @staticmethod
    def _load_yaml(path: Path) -> dict:
        if not path.is_file():
            return {}
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:  # pragma: no cover - defensive
            raise RuntimeError(f"无法解析资料库文件 {path}: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def reload(self) -> None:
        quant = self._load_yaml(self.root / "quantification.yml")
        glossary_doc = self._load_yaml(self.root / "glossary.yml")
        scenarios_doc = self._load_yaml(self.root / "scenarios.yml")
        lexicons_doc = self._load_yaml(self.root / "lexicons.yml")

        self.quantification = quant
        self.metrics = {
            str(k): dict(v or {})
            for k, v in (quant.get("metrics") or {}).items()
        }
        self.glossary = [
            dict(item) for item in (glossary_doc.get("entries") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        self.scenarios = [
            dict(item) for item in (scenarios_doc.get("scenarios") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        self.lexicons = {
            str(k): [str(x) for x in (v or [])]
            for k, v in lexicons_doc.items()
            if isinstance(v, (list, tuple))
        }
        self._reload_material_index()

        self._entry_index = {}
        for entry in self.glossary:
            self._entry_index[str(entry["id"])] = {"type": "term", **entry}
        for scenario in self.scenarios:
            self._entry_index.setdefault(
                str(scenario["id"]),
                {"type": "scenario", **scenario},
            )
        for metric_id, metric in self.metrics.items():
            self._entry_index.setdefault(
                f"metric:{metric_id}",
                {"type": "metric", "id": f"metric:{metric_id}", **metric},
            )

    def _reload_material_index(self) -> None:
        folder = self.root / "materials"
        db_path = (
            Path(self.index_path)
            if self.index_path is not None
            else self.root / ".cache" / "materials.sqlite"
        )
        try:
            if self._material_index is None:
                self._material_index = MaterialIndex(
                    folder,
                    db_path,
                    refresh_interval=self.refresh_interval,
                    decision_scorer=self.decision_scorer,
                )
            else:
                self._material_index.refresh(force=True)
        except Exception as exc:  # pragma: no cover - sqlite/disk failures
            LOG.warning("资料库索引不可用，材料检索已禁用: %s", exc)
            self._material_index = None

    @property
    def material_index(self) -> MaterialIndex | None:
        return self._material_index

    # ------------------------------------------------------------------
    # Config accessors
    # ------------------------------------------------------------------
    def get(self, *keys: str, default: Any = None) -> Any:
        """Nested lookup into ``quantification.yml``."""
        node: Any = self.quantification
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def threshold(self, name: str, default: int | float) -> int | float:
        value = self.get("thresholds", name, default=default)
        return value if isinstance(value, (int, float)) else default

    def lexicon(self, name: str) -> list[str]:
        return list(self.lexicons.get(name) or [])

    def budget(self, section: str, key: str, default: Any) -> Any:
        value = self.get("budgets", section, key, default=default)
        return default if value is None else value

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------
    def entry(self, entry_id: str) -> dict | None:
        entry = self._entry_index.get(str(entry_id).strip())
        if entry is not None:
            return dict(entry)
        lowered = str(entry_id).strip().lower()
        for key, value in self._entry_index.items():
            if key.lower() == lowered:
                return dict(value)
        return None

    def _score(self, query: str, query_terms: set[str], fields: list[str], boost_terms: list[str] | None = None) -> float:
        q = query.strip().lower()
        if not q:
            return 0.0
        score = 0.0
        text_blob = " ".join(fields).lower()
        for term in boost_terms or []:
            t = str(term).lower()
            if not t:
                continue
            if t == q:
                score += 10.0
            elif q in t or t in q:
                score += 5.0
        if q in text_blob:
            score += 3.0
        field_terms = search_terms(text_blob)
        if query_terms and field_terms:
            overlap = len(query_terms & field_terms)
            score += overlap / max(1, len(query_terms)) * 4.0
        return score

    def lookup(
        self,
        query: str,
        category: str = "",
        top_k: int = 5,
    ) -> list[dict]:
        """Search glossary, scenarios and materials; return ranked hits."""
        query = (query or "").strip()
        category = (category or "").strip().lower()
        if not query:
            return []
        query_terms = search_terms(query)
        hits: list[dict] = []

        scenario_cats = {"scenario", "场景"}
        material_cats = {"material", "materials", "资料", "材料"}
        generic_term_cats = {"", "term", "glossary", "术语", "词条", "all", "全部"}
        # Anything else (e.g. "finance", "contract") filters glossary entries
        # by their ``category`` field.
        search_terms_flag = category in generic_term_cats or (
            category not in scenario_cats and category not in material_cats
        )

        if search_terms_flag:
            for entry in self.glossary:
                if (
                    category not in generic_term_cats
                    and str(entry.get("category", "")).lower() != category
                ):
                    continue
                score = self._score(
                    query,
                    query_terms,
                    [
                        str(entry.get("term", "")),
                        str(entry.get("definition", "")),
                        str(entry.get("how_to_use", "")),
                        " ".join(str(x) for x in entry.get("aliases", []) or []),
                    ],
                    boost_terms=[str(entry.get("term", ""))]
                    + [str(x) for x in entry.get("aliases", []) or []],
                )
                if score > 0:
                    hits.append(
                        {
                            "type": "term",
                            "id": entry["id"],
                            "title": entry.get("term", entry["id"]),
                            "category": entry.get("category", "general"),
                            "snippet": str(entry.get("definition", ""))[:160],
                            "_score": score,
                        },
                    )

        if category in generic_term_cats or category in scenario_cats:
            for scenario in self.scenarios:
                score = self._score(
                    query,
                    query_terms,
                    [
                        str(scenario.get("title", "")),
                        str(scenario.get("focus", "")),
                        " ".join(str(x) for x in scenario.get("keywords", []) or []),
                        " ".join(str(x) for x in scenario.get("intent_verbs", []) or []),
                    ],
                    boost_terms=[str(scenario.get("title", ""))]
                    + [str(x) for x in scenario.get("keywords", []) or []],
                )
                if score > 0:
                    hits.append(
                        {
                            "type": "scenario",
                            "id": scenario["id"],
                            "title": scenario.get("title", scenario["id"]),
                            "category": "scenario",
                            "snippet": str(scenario.get("focus", ""))[:160],
                            "_score": score * 1.05,
                        },
                    )

        if category in generic_term_cats or category in material_cats:
            material_hits = (
                self._material_index.search(query, top_k=top_k)
                if self._material_index is not None
                else []
            )
            best = max((hit["relevance"] for hit in material_hits), default=0.0) or 1.0
            for hit in material_hits:
                filename = hit["path"]
                line = hit["line"]
                if "decision_score" in hit:
                    material_score = 2.0 + 4.0 * hit["decision_score"]
                else:
                    material_score = 2.0 + 4.0 * (hit["relevance"] / best)
                hits.append(
                    {
                        "type": "material",
                        "id": f"{filename}#L{line}",
                        "title": f"{filename}:{line}",
                        "category": "material",
                        "snippet": hit["content"].replace("\n", " ")[:200],
                        "filename": filename,
                        "line": line,
                        **(
                            {"decision_score": round(hit["decision_score"], 4)}
                            if "decision_score" in hit
                            else {}
                        ),
                        "_score": material_score,
                    },
                )

        hits.sort(key=lambda item: item["_score"], reverse=True)
        results = []
        for hit in hits[: max(1, top_k)]:
            hit = dict(hit)
            hit["score"] = round(hit.pop("_score"), 2)
            results.append(hit)
        return results

    def material_text(self, filename: str) -> str | None:
        """Full text of one material file (for citation)."""
        folder = (self.root / "materials").resolve()
        target = (folder / filename).resolve()
        try:
            target.relative_to(folder)
        except ValueError:
            return None
        if not target.is_file() or target.suffix.lower() not in {
            ".md",
            ".markdown",
            ".txt",
        }:
            return None
        return target.read_text(encoding="utf-8-sig", errors="replace")

    # ------------------------------------------------------------------
    # Quantification
    # ------------------------------------------------------------------
    def resolve_metric(self, metric: str) -> tuple[str, dict] | None:
        """Find a metric definition by id, alias, name or glossary link."""
        key = (metric or "").strip().lower()
        if not key:
            return None
        for metric_id, definition in self.metrics.items():
            names = {
                metric_id.lower(),
                str(definition.get("name", "")).lower(),
            } | {str(a).lower() for a in definition.get("aliases", []) or []}
            if key in names:
                return metric_id, definition
        # Try the glossary (term → metric link).
        for entry in self.glossary:
            names = {
                str(entry.get("id", "")).lower(),
                str(entry.get("term", "")).lower(),
            } | {str(a).lower() for a in entry.get("aliases", []) or []}
            if key in names and entry.get("metric"):
                metric_id = str(entry["metric"])
                if metric_id in self.metrics:
                    return metric_id, self.metrics[metric_id]
        # Last resort: substring match on name/alias.
        for metric_id, definition in self.metrics.items():
            names = [metric_id, str(definition.get("name", ""))] + [
                str(a) for a in definition.get("aliases", []) or []
            ]
            if any(key == n.lower() or key in n.lower() for n in names if n):
                return metric_id, definition
        return None

    def compute(self, metric: str, inputs: dict[str, Any]) -> dict:
        """Compute one metric using the canonical formula in the dictionary."""
        resolved = self.resolve_metric(metric)
        if resolved is None:
            known = ", ".join(
                f"{mid}({m.get('name', '')})" for mid, m in self.metrics.items()
            )
            raise ValueError(f"资料库中没有指标 '{metric}'。可用指标: {known}")
        metric_id, definition = resolved
        required = [str(x) for x in definition.get("inputs", []) or []]
        cleaned: dict[str, float] = {}
        for name in required:
            if name not in inputs or inputs[name] is None:
                raise ValueError(f"缺少输入变量 '{name}'，需要: {required}")
            try:
                cleaned[name] = float(inputs[name])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"输入变量 '{name}' 不是数值: {inputs[name]!r}",
                ) from exc
        try:
            value = safe_eval_formula(str(definition.get("formula", "")), cleaned)
        except ZeroDivisionError as exc:
            raise ValueError(f"无法计算 {definition.get('name', metric_id)}：除数为 0") from exc
        rounded = round(value, 4)
        return {
            "metric": metric_id,
            "name": definition.get("name", metric_id),
            "value": rounded,
            "unit": definition.get("unit", ""),
            "formula": definition.get("formula", ""),
            "inputs": cleaned,
            "description": definition.get("description", ""),
        }

    def match_scenarios(self, text: str) -> list[dict]:
        """Rank scenarios by keyword / intent overlap with ``text``."""
        terms = search_terms(text or "")
        lowered = (text or "").lower()
        results = []
        for scenario in self.scenarios:
            weight = float(scenario.get("weight", 1.0) or 1.0)
            score = 0.0
            for kw in scenario.get("keywords", []) or []:
                kw_l = str(kw).lower()
                if kw_l and kw_l in lowered:
                    score += 2.0
            for verb in scenario.get("intent_verbs", []) or []:
                verb_l = str(verb).lower()
                if verb_l and verb_l in lowered:
                    score += 3.0
            kw_terms = search_terms(
                " ".join(str(x) for x in scenario.get("keywords", []) or []),
            )
            if terms and kw_terms:
                score += len(terms & kw_terms) / max(1, len(terms)) * 2.0
            if score > 0:
                results.append(
                    {
                        "id": scenario["id"],
                        "title": scenario.get("title", scenario["id"]),
                        "score": round(score * weight, 3),
                    },
                )
        results.sort(key=lambda item: item["score"], reverse=True)
        return results

    def quantify_text(self, text: str) -> dict:
        """Quantify a piece of text: tokens, chars, path, output range."""
        text = text or ""
        chars = len(text)
        tokens = estimate_tokens(text)
        single_pass = int(self.threshold("single_pass_tokens", 12000))
        chunk_min = int(self.get("thresholds", "chunk_tokens", "min", default=1200) or 1200)
        chunk_max = int(self.get("thresholds", "chunk_tokens", "max", default=2000) or 2000)
        ratio_min = float(self.get("compression", "target_ratio", "min", default=0.08) or 0.08)
        ratio_max = float(self.get("compression", "target_ratio", "max", default=0.15) or 0.15)
        use_single_pass = tokens <= single_pass
        chunk_count = 0
        if not use_single_pass:
            mid = (chunk_min + chunk_max) / 2
            chunk_count = max(1, math.ceil(tokens / mid))
        scenarios = self.match_scenarios(text[:4000])
        return {
            "chars": chars,
            "est_tokens": tokens,
            "single_pass_threshold": single_pass,
            "recommended_path": "single_pass" if use_single_pass else "chunked_evidence_cards",
            "estimated_chunks": chunk_count,
            "chunk_tokens_range": [chunk_min, chunk_max],
            "target_output_chars": [
                int(chars * ratio_min),
                int(chars * ratio_max),
            ],
            "compression_ratio_range": [ratio_min, ratio_max],
            "suggested_scenarios": scenarios[:3],
        }

    def quantify_document(self, doc: dict) -> dict:
        """Quantify a normalized document dict (from the workspace store)."""
        text = doc.get("text") or ""
        result = self.quantify_text(text)
        result.update(
            {
                "doc_id": doc.get("doc_id"),
                "filename": doc.get("filename"),
                "kind": doc.get("kind"),
                "pages": doc.get("pages"),
                "blocks": doc.get("block_count", len(doc.get("blocks") or [])),
                "ocr_suspected": bool(doc.get("ocr_suspected")),
                "long_attachment": bool(doc.get("long")),
            },
        )
        return result
