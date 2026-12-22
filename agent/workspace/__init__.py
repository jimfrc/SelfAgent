"""Workspace: attachment parsing and normalized document storage."""

from .parsers import Block, ParsedDocument, parse_document, SUPPORTED_EXTENSIONS
from .store import (
    WorkspaceStore,
    build_chunks,
    build_outline,
    find_blocks,
)

__all__ = [
    "Block",
    "ParsedDocument",
    "parse_document",
    "SUPPORTED_EXTENSIONS",
    "WorkspaceStore",
    "build_chunks",
    "build_outline",
    "find_blocks",
]
