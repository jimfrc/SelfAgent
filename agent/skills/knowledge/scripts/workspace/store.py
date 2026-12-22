# -*- coding: utf-8 -*-
"""Workspace store: normalized documents, outlines, chunking, card cache."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent.dictionary import estimate_tokens, search_terms
from .parsers import Block, parse_document


class WorkspaceStore:
    """Stores normalized attachments on disk (``data/workspace/docs``)."""

    def __init__(
        self,
        root: Path,
        *,
        single_pass_tokens: int = 12000,
        long_attachment_tokens: int = 12000,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.single_pass_tokens = single_pass_tokens
        self.long_attachment_tokens = long_attachment_tokens
        self._cache: dict[str, dict] = {}

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    def add_document(self, filename: str, data: bytes) -> dict:
        """Parse and persist a new attachment; returns its metadata record."""
        digest = hashlib.sha256()
        digest.update(data)
        digest.update(filename.encode("utf-8"))
        doc_id = "d_" + digest.hexdigest()[:10]
        existing = self.get(doc_id)
        if existing is not None:
            return existing

        parsed = parse_document(filename, data)
        text = parsed.text
        est_tokens = estimate_tokens(text)
        blocks = [block.to_dict() for block in parsed.blocks]
        record: dict[str, Any] = {
            "doc_id": doc_id,
            "filename": parsed.filename,
            "kind": parsed.kind,
            "ext": parsed.ext,
            "pages": parsed.pages,
            "block_count": len(blocks),
            "char_count": len(text),
            "est_tokens": est_tokens,
            "long": est_tokens > self.long_attachment_tokens,
            "ocr_suspected": parsed.ocr_suspected,
            "notes": parsed.notes,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "blocks": blocks,
            "cards": {},
        }
        record["outline"] = build_outline(record)
        self._persist(record)
        self._cache[doc_id] = record
        return record

    def _path(self, doc_id: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9_\-]", "_", doc_id)
        return self.root / f"{safe}.json"

    def _persist(self, record: dict) -> None:
        path = self._path(record["doc_id"])
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(record, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)

    def get(self, doc_id: str) -> dict | None:
        doc_id = (doc_id or "").strip()
        if not doc_id:
            return None
        if doc_id in self._cache:
            return self._cache[doc_id]
        path = self._path(doc_id)
        if not path.is_file():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        self._cache[doc_id] = record
        return record

    def list_documents(self) -> list[dict]:
        records = []
        for path in sorted(self.root.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(record, dict) and record.get("doc_id"):
                self._cache.setdefault(record["doc_id"], record)
                records.append(record)
        records.sort(key=lambda r: str(r.get("created_at", "")))
        return records

    def delete(self, doc_id: str) -> bool:
        path = self._path(doc_id)
        self._cache.pop(doc_id, None)
        if path.is_file():
            path.unlink()
            return True
        return False

    def save_cards(self, doc: dict, scenario: str, cards: list[dict]) -> None:
        doc.setdefault("cards", {})[scenario] = cards
        self._persist(doc)

    # ------------------------------------------------------------------
    # Read-only views
    # ------------------------------------------------------------------
    @staticmethod
    def blocks(doc: dict) -> list[Block]:
        return [Block.from_dict(b) for b in doc.get("blocks", [])]

    @staticmethod
    def text_of(doc: dict) -> str:
        return "\n\n".join(str(b.get("text", "")) for b in doc.get("blocks", []))

    def public_info(self, doc: dict) -> dict:
        """Small attachment descriptor stored in message metadata."""
        return {
            "doc_id": doc["doc_id"],
            "filename": doc["filename"],
            "kind": doc["kind"],
            "pages": doc.get("pages", 1),
            "est_tokens": doc.get("est_tokens", 0),
            "long": bool(doc.get("long")),
            "ocr_suspected": bool(doc.get("ocr_suspected")),
        }


# ----------------------------------------------------------------------
# Outline
# ----------------------------------------------------------------------
def _is_heading_block(block: dict) -> bool:
    if block.get("type") != "heading":
        return False
    text = str(block.get("text", "")).strip()
    return bool(text)


def build_outline(record: dict) -> list[dict]:
    """Build a section outline with block ranges from normalized blocks."""
    blocks: list[dict] = record.get("blocks", [])
    total = len(blocks)
    if total == 0:
        return []

    headings = [i for i, b in enumerate(blocks) if _is_heading_block(b)]
    sections: list[dict] = []
    if headings:
        for pos, idx in enumerate(headings):
            level = _heading_level_from_text(str(blocks[idx]["text"]))
            end = total - 1
            for j in headings[pos + 1 :]:
                if _heading_level_from_text(str(blocks[j]["text"])) <= level:
                    end = j - 1
                    break
            title = str(blocks[idx]["text"]).lstrip("#").strip()
            sections.append(
                {
                    "section_id": f"s_{idx}",
                    "title": title,
                    "level": level,
                    "block_start": idx,
                    "block_end": max(idx, end),
                    "anchor": blocks[idx].get("anchor", ""),
                },
            )
    else:
        # Synthetic sections so outline is still useful for unstructured text.
        pages = [b.get("page") for b in blocks if b.get("page")]
        if pages:
            page_groups: dict[int, list[int]] = {}
            for i, b in enumerate(blocks):
                page = b.get("page") or 1
                page_groups.setdefault(int(page), []).append(i)
            for page, ids in sorted(page_groups.items()):
                sections.append(
                    {
                        "section_id": f"s_p{page}",
                        "title": f"第 {page} 页",
                        "level": 1,
                        "block_start": ids[0],
                        "block_end": ids[-1],
                        "anchor": blocks[ids[0]].get("anchor", ""),
                    },
                )
        else:
            step = 40
            for start in range(0, total, step):
                end = min(total - 1, start + step - 1)
                sections.append(
                    {
                        "section_id": f"s_b{start}",
                        "title": f"第 {start // step + 1} 部分",
                        "level": 1,
                        "block_start": start,
                        "block_end": end,
                        "anchor": blocks[start].get("anchor", ""),
                    },
                )
    return sections


def _heading_level_from_text(text: str) -> int:
    stripped = text.strip()
    md = re.match(r"^(#{1,6})\s+", stripped)
    if md:
        return len(md.group(1))
    if re.match(r"^第[一二三四五六七八九十百千0-9]+[章篇]", stripped):
        return 1
    if re.match(r"^第[一二三四五六七八九十百千0-9]+[节部分条]", stripped):
        return 2
    if re.match(r"^[一二三四五六七八九十]+、", stripped):
        return 2
    if re.match(r"^[（(][一二三四五六七八九十0-9]+[）)]", stripped):
        return 3
    dotted = re.match(r"^(\d+(?:\.\d+)+)", stripped)
    if dotted:
        return min(4, dotted.group(1).count(".") + 1)
    return 3


# ----------------------------------------------------------------------
# Chunking
# ----------------------------------------------------------------------
def build_chunks(
    doc: dict,
    *,
    chunk_tokens_min: int = 1200,
    chunk_tokens_max: int = 2000,
    overlap_paragraphs: int = 2,
) -> list[dict]:
    """Split a normalized document into anchored chunks (~1200-2000 tokens)."""
    blocks: list[dict] = doc.get("blocks", [])
    if not blocks:
        return []

    # 1. Units: one per non-heading block (so the packer can split freely
    #    between paragraphs), tables stay whole unless oversized.
    units: list[list[dict]] = []
    for block in blocks:
        if _is_heading_block(block):
            units.append([block])
        else:
            units.append([block])

    # 2. Split very long single blocks into sentence-sized pieces.
    fine_units: list[list[dict]] = []
    for unit in units:
        block = unit[0]
        if not _is_heading_block(block):
            tokens = estimate_tokens(str(block.get("text", "")))
            if tokens > chunk_tokens_max:
                pieces = _split_oversized_block(block, chunk_tokens_max)
                fine_units.extend([[p] for p in pieces])
                continue
        fine_units.append(unit)

    # 3. Accumulate into chunks, splitting at headings and at size limits.
    chunks: list[dict] = []
    chunk_blocks: list[dict] = []
    chunk_section = ""
    chunk_tokens = 0
    overlap_tail: list[dict] = []

    def flush() -> None:
        nonlocal chunk_blocks, chunk_tokens, overlap_tail
        if not chunk_blocks:
            return
        chunks.append(_make_chunk(chunks, chunk_blocks, chunk_section))
        # Overlap only paragraph-like blocks; headings and tables stay whole.
        overlap_tail = [
            b
            for b in chunk_blocks[-overlap_paragraphs:]
            if b.get("type") not in ("heading", "table")
        ]
        chunk_blocks = []
        chunk_tokens = 0

    for unit in fine_units:
        unit_is_heading = len(unit) == 1 and _is_heading_block(unit[0])
        unit_tokens = sum(estimate_tokens(str(b.get("text", ""))) for b in unit)

        if unit_is_heading:
            flush()
            overlap_tail = []
            heading = unit[0]
            chunk_section = str(heading.get("section_path") or heading.get("text", "")).lstrip("# ").strip()
            # Start the new chunk with the heading (plus overlap from before
            # is intentionally dropped at a section boundary).
            chunk_blocks = [heading]
            chunk_tokens = unit_tokens
            continue

        # Overflow check before adding this unit.
        if chunk_blocks and chunk_tokens + unit_tokens > chunk_tokens_max:
            flush()
            if overlap_tail:
                chunk_blocks.extend(overlap_tail)
                chunk_tokens += sum(
                    estimate_tokens(str(b.get("text", "")))
                    for b in overlap_tail
                )

        if not chunk_section:
            chunk_section = str(unit[0].get("section_path") or "").strip()

        # Tables are kept whole; never split them across chunks.
        chunk_blocks.extend(unit)
        chunk_tokens += unit_tokens

    flush()
    return chunks


def _split_oversized_block(block: dict, chunk_tokens_max: int) -> list[dict]:
    text = str(block.get("text", ""))
    if block.get("type") == "table":
        return _split_table(block, chunk_tokens_max)
    sentences = re.split(r"(?<=[。！？!?；;.\n])", text)
    pieces: list[dict] = []
    buffer = ""
    for sentence in sentences:
        if not sentence:
            continue
        if estimate_tokens(buffer + sentence) > chunk_tokens_max and buffer:
            pieces.append({**block, "text": buffer.strip()})
            buffer = sentence
        else:
            buffer += sentence
    if buffer.strip():
        pieces.append({**block, "text": buffer.strip()})
    return pieces or [block]


def _split_table(block: dict, chunk_tokens_max: int) -> list[dict]:
    lines = str(block.get("text", "")).splitlines()
    if len(lines) <= 2:
        return [block]
    header = lines[0]
    rows = lines[1:]
    pieces: list[dict] = []
    buffer = [header]
    tokens = estimate_tokens(header)
    for row in rows:
        row_tokens = estimate_tokens(row)
        if len(buffer) > 1 and tokens + row_tokens > chunk_tokens_max:
            pieces.append({**block, "text": "\n".join(buffer)})
            buffer = [header]
            tokens = estimate_tokens(header)
        buffer.append(row)
        tokens += row_tokens
    if len(buffer) > 1:
        pieces.append({**block, "text": "\n".join(buffer)})
    return pieces


def _make_chunk(existing: list[dict], blocks: list[dict], section: str) -> dict:
    index = len(existing)
    pages = [int(b["page"]) for b in blocks if b.get("page")]
    start_id = int(blocks[0].get("block_id", 0))
    end_id = int(blocks[-1].get("block_id", start_id))
    text = "\n".join(str(b.get("text", "")) for b in blocks)
    anchor_start = str(blocks[0].get("anchor", ""))
    anchor_end = str(blocks[-1].get("anchor", ""))
    return {
        "chunk_id": f"c_{index:02d}",
        "section_path": section
        or str(blocks[0].get("section_path", "") or ""),
        "blocks": [int(b.get("block_id", 0)) for b in blocks],
        "anchor": {
            "page_start": min(pages) if pages else None,
            "page_end": max(pages) if pages else None,
            "block_range": [start_id, end_id],
            "anchor_start": anchor_start,
            "anchor_end": anchor_end,
        },
        "text": text,
        "est_tokens": estimate_tokens(text),
    }


# ----------------------------------------------------------------------
# Retrieval
# ----------------------------------------------------------------------
def find_blocks(
    doc: dict,
    query: str,
    *,
    top_k: int = 5,
    snippet_chars: int = 400,
) -> list[dict]:
    """Keyword / bigram recall over normalized blocks."""
    query = (query or "").strip()
    if not query:
        return []
    q_terms = search_terms(query)
    q_lower = query.lower()
    scored: list[tuple[float, dict]] = []
    for block in doc.get("blocks", []):
        text = str(block.get("text", ""))
        lowered = text.lower()
        score = 0.0
        if q_lower and q_lower in lowered:
            score += 6.0
        terms = search_terms(text)
        if q_terms and terms:
            overlap = q_terms & terms
            score += len(overlap) / len(q_terms) * 5.0
        if score <= 0:
            continue
        # Favour denser / heading matches slightly.
        if block.get("type") in ("heading", "table"):
            score *= 1.15
        scored.append((score, block))
    scored.sort(key=lambda item: item[0], reverse=True)
    results = []
    per_group: dict[Any, int] = {}
    group_cap = 3
    for score, block in scored:
        anchor = str(block.get("anchor", ""))
        group_key = block.get("page") if block.get("page") is not None else anchor
        per_group[group_key] = per_group.get(group_key, 0) + 1
        if per_group[group_key] > group_cap:
            continue
        text = str(block.get("text", ""))
        snippet = text if len(text) <= snippet_chars else text[:snippet_chars] + "…"
        results.append(
            {
                "block_id": int(block.get("block_id", 0)),
                "type": block.get("type", "paragraph"),
                "anchor": anchor,
                "section_path": block.get("section_path", ""),
                "score": round(score, 2),
                "snippet": snippet,
            },
        )
        if len(results) >= top_k:
            break
    return results
