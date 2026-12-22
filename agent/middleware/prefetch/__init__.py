# -*- coding: utf-8 -*-
"""Freshness prefetch middleware package: middleware, search client and prompts."""
from .middleware import FreshnessPrefetchMiddleware
from .prompts import SEARCH_SYSTEM_PROMPT, build_search_user_content
from .search_client import (
    Brief,
    Fact,
    FreshnessPrefetcher,
    STATUS_ERROR,
    STATUS_MISS,
    STATUS_OK,
    parse_lenient_json,
    render_fresh_info_block,
)

__all__ = [
    "FreshnessPrefetchMiddleware",
    "Brief",
    "Fact",
    "FreshnessPrefetcher",
    "STATUS_OK",
    "STATUS_MISS",
    "STATUS_ERROR",
    "parse_lenient_json",
    "render_fresh_info_block",
    "SEARCH_SYSTEM_PROMPT",
    "build_search_user_content",
]
