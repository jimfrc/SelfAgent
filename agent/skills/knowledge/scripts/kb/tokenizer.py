# -*- coding: utf-8 -*-
"""Chinese/English tokenizer for SQLite FTS5 indexing.

Adapted from Zleap-AI/SAG-Benchmark sag2 (MIT License):
jieba segmentation, frequent sub-token expansion and SQLite FTS5 query building.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from functools import lru_cache

import jieba
import jieba.finalseg
import regex

TOKENIZER_VERSION = "sag2-jieba-v1"

STOPWORDS = set(
    "的 了 是 在 和 与 或 哪 什么 哪个 哪些 如何 怎么 为什么 是否 这 那 一个 一种 请 我 你 他 它 吗 呢 吧 地 得 "
    "the a an of in on at to for and or is are was were be by with from which what who how when "
    "where does do did that this it as".split()
)

jieba.setLogLevel(logging.WARNING)
# Match jieba-rs' connected ASCII tokens, including its search-mode component words.
jieba.finalseg.re_skip = re.compile(r"([a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*%?)")
TOKENIZER = jieba.Tokenizer()

SEPARATORS = re.compile(r"[._-]")
HAS_CONTENT = regex.compile(r"[\p{L}\p{N}]")


@lru_cache(maxsize=8192)
def _cached_tokenize(text: str) -> tuple[str, ...]:
    words = []
    for word in TOKENIZER.cut(unicodedata.normalize("NFKC", text).lower(), HMM=True):
        if SEPARATORS.search(word):
            words.extend(
                part for part in SEPARATORS.split(word)
                if len(part) >= 2 and re.search(r"[a-z]", part)
            )
        for length in (2, 3):
            if len(word) > length:
                words.extend(
                    word[i : i + length]
                    for i in range(len(word) - length + 1)
                    if TOKENIZER.FREQ.get(word[i : i + length], 0) > 0
                )
        words.append(word)
    return tuple(word for word in words if HAS_CONTENT.search(word) and word not in STOPWORDS)


def tokenize(text: str) -> list[str]:
    return list(_cached_tokenize(text))


def quote_term(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def match_query(query: str) -> str:
    terms = list(dict.fromkeys(tokenize(query)))[:80]
    return " OR ".join(quote_term(term) for term in terms)


def index_text(text: str) -> str:
    """Space-separated tokens written into FTS5 columns."""
    return " ".join(tokenize(text))
