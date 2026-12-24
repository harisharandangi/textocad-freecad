# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""Paged ``hierarchy.read`` (contract 0.2, X1).

The same cut as ``cutHierarchyPage`` in packages/cad-bridge/src/hierarchy-pages.ts: the items of
``features``, ``bodies``, ``occurrences`` and ``mates``, in that order, are one sequence cut into pages of
at most ``limit`` items, ending a page early when its JSON nears the schema's ``maxBytes``. Everything else
comes on the first page. No FreeCAD import: the adapter's paging is plain data.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .wire import CONTRACT, BridgeFailure

PAGED_LISTS = ("features", "bodies", "occurrences", "mates")
DEFAULT_ITEMS = 2000
MAX_ITEMS: int = CONTRACT["x-hierarchy-page"]["maxItems"]
MAX_BYTES: int = CONTRACT["x-hierarchy-page"]["maxBytes"]
_CURSOR = re.compile(r"h1:(0|[1-9][0-9]{0,8}):(.+)", re.DOTALL)


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def cursor(revision: str, offset: int) -> str:
    return f"h1:{offset}:{revision}"


def parse_cursor(text: Any) -> tuple[int, str]:
    match = _CURSOR.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise BridgeFailure("BAD_REQUEST", "the page cursor is not one this host gave")
    return int(match.group(1)), match.group(2)


def page_request(page: Any) -> tuple[str | None, int]:
    """The cursor and the item limit of a ``page`` parameter, checked as the contract types them."""
    if not isinstance(page, dict) or set(page) - {"cursor", "limit"}:
        raise BridgeFailure("BAD_REQUEST", "page takes only a cursor and a limit")
    limit = page.get("limit", DEFAULT_ITEMS)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ITEMS:
        raise BridgeFailure("BAD_REQUEST", f"a page limit is 1 to {MAX_ITEMS}")
    text = page.get("cursor")
    if text is not None and (not isinstance(text, str) or not 1 <= len(text) <= 512):
        raise BridgeFailure("BAD_REQUEST", "the page cursor is not one this host gave")
    return text, limit


def cut(
    whole: dict[str, Any], page: Any, current: str | None = None, max_bytes: int = MAX_BYTES
) -> dict[str, Any]:
    """One page of ``whole``; ``current`` is the document's revision now (a cursor of another is refused)."""
    text, limit = page_request(page)
    revision = str(whole["revision"])
    current = revision if current is None else current
    offset = 0
    if text is not None:
        offset, cut_from = parse_cursor(text)
        if cut_from != current or revision != current:
            raise BridgeFailure("STALE_REVISION", "the document changed since the first page; read it again")
    lists: list[list[Any]] = [list(whole.get(name) or []) for name in PAGED_LISTS]
    total = sum(len(items) for items in lists)
    if offset > total:
        raise BridgeFailure("BAD_REQUEST", "the page cursor is past the end")
    out: dict[str, Any]
    if offset == 0:
        out = {k: v for k, v in whole.items() if k not in PAGED_LISTS and k != "page"}
        out["features"] = []
    else:
        out = {"revision": revision, "features": []}
        if "documentType" in whole:
            out["documentType"] = whole["documentType"]
    for name in PAGED_LISTS[1:]:
        if whole.get(name) is not None:
            out[name] = []
    size = _size(out)
    index = offset
    taken = 0
    start = 0
    for name, items in zip(PAGED_LISTS, lists, strict=True):
        end = start + len(items)
        while index < end and taken < limit:
            item = items[index - start]
            item_size = _size(item) + 1
            if taken > 0 and size + item_size > max_bytes:
                break
            out[name].append(item)
            size += item_size
            index += 1
            taken += 1
        if index < end:
            break
        start = end
    out["page"] = {
        "next": cursor(revision, index) if index < total else None,
        "totals": {name: len(items) for name, items in zip(PAGED_LISTS, lists, strict=True)},
    }
    return out
