"""
Locating things in recipe files, to report the lines where a problem was found.

These helpers work on nodes from a ruamel.yaml round-trip load, which records
where each key and item was found. They only depend on ruamel.yaml, so that
message classes can use them to locate themselves (see `LinterMessage.locate`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple, Optional, Union

from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString


class LineRange(NamedTuple):
    """An inclusive, 1-based range of lines in a linted file."""

    start: int
    end: int

    def __str__(self) -> str:
        if self.start == self.end:
            return f"L{self.start}"
        return f"L{self.start}-L{self.end}"


def _is_collection(node: Any) -> bool:
    return isinstance(node, (Mapping, Sequence)) and not isinstance(node, str)


def _scalar_last_line(value: Any, line: int) -> int:
    """0-based last line of a scalar whose value (or block indicator) is on ``line``."""
    if isinstance(value, (LiteralScalarString, FoldedScalarString)):
        # block scalars start on the line after the `|` / `>` indicator; in folded
        # scalars, line breaks that became spaces (or merged) are kept in `fold_pos`
        content = value.rstrip("\n")
        n_lines = content.count("\n") + 1 + len(getattr(value, "fold_pos", None) or ())
        return line + n_lines
    return line


def _collection_last_line(node: Any) -> Optional[int]:
    """0-based last line of a ruamel.yaml round-trip mapping or sequence."""
    lc = getattr(node, "lc", None)
    if lc is None:
        return None
    keys = list(node) if isinstance(node, Mapping) else range(len(node))
    # the last child that was actually loaded from the file (items appended
    # in memory afterwards have no position)
    key = next((k for k in reversed(keys) if k in lc.data), None)
    if key is None:
        return lc.line
    position = lc.data[key]
    value_line = position[2] if isinstance(node, Mapping) else position[0]
    child = node[key]
    if _is_collection(child):
        child_last = _collection_last_line(child)
        return child_last if child_last is not None else value_line
    return _scalar_last_line(child, value_line)


def _node_range(node: Any) -> Optional[tuple[int, int]]:
    """0-based (first, last) lines of a ruamel.yaml round-trip mapping or sequence."""
    lc = getattr(node, "lc", None)
    if lc is None or lc.line is None or not _is_collection(node):
        return None
    last = _collection_last_line(node)
    return lc.line, last if last is not None else lc.line


def _child_range(node: Any, key: Any) -> Optional[tuple[int, int]]:
    """
    0-based (first, last) lines of ``node[key]``: from the key (mappings) or the
    item (sequences) to the end of its value.
    """
    lc = getattr(node, "lc", None)
    if lc is None or not _is_collection(node):
        return None
    try:
        position = lc.data[key]
        child = node[key]
    except (KeyError, IndexError, TypeError):
        return None
    first = position[0]
    value_line = position[2] if isinstance(node, Mapping) else position[0]
    if _is_collection(child):
        last = _collection_last_line(child)
        return first, max(first, last if last is not None else value_line)
    return first, _scalar_last_line(child, value_line)


def _to_line_range(lines: Optional[tuple[int, int]]) -> Optional[LineRange]:
    return None if lines is None else LineRange(lines[0] + 1, lines[1] + 1)


def find_lines(node: Any, *keys: Any) -> Optional[LineRange]:
    """
    Return the lines spanned by ``node[keys[0]][keys[1]]...`` in the recipe file.

    The range goes from the key (or sequence item) to the end of its value, so a
    section such as ``find_lines(meta, "about")`` spans the whole ``about`` section.
    With no ``keys``, the range spans ``node``'s own contents.

    ``node`` must come from a ruamel.yaml round-trip load, which records
    where each key and item was found. If the full path does not exist,
    the range of the deepest key that does is returned instead, so that
    e.g. ``find_lines(meta, "about", "license")`` spans the ``about`` section
    when it has no ``license``. Returns ``None`` when not even the first key
    exists, or when no position is known (e.g. plain ``dict``s or ``{}`` defaults).
    """
    if not keys:
        return _to_line_range(_node_range(node))
    lines = None
    for key in keys:
        child_lines = _child_range(node, key)
        if child_lines is None:
            break
        lines = child_lines
        node = node[key]
    return _to_line_range(lines)


def find_value_lines(node: Any, match: Union[str, Any]) -> Optional[LineRange]:
    """
    Return the lines of the first scalar under ``node`` matching ``match``.

    ``match`` is either a value to compare with ``==`` or a predicate called with
    each scalar. Mappings and sequences are searched depth first, in file order.
    Returns ``None`` if nothing matches or no position is known.
    """
    predicate = match if callable(match) else lambda value: value == match

    def _search(node: Any) -> Optional[tuple[int, int]]:
        if isinstance(node, Mapping):
            children = node.items()
        elif _is_collection(node):
            children = enumerate(node)
        else:
            return None
        for key, value in children:
            if _is_collection(value):
                if (lines := _search(value)) is not None:
                    return lines
                continue
            try:
                matched = predicate(value)
            except Exception:
                matched = False
            if not matched:
                continue
            position = getattr(getattr(node, "lc", None), "data", {}).get(key)
            if position is None:
                return None
            value_line = position[2] if isinstance(node, Mapping) else position[0]
            return value_line, _scalar_last_line(value, value_line)
        return None

    return _to_line_range(_search(node))


def find_text_lines(text: str, needle: Union[str, re.Pattern]) -> Optional[LineRange]:
    """The first and last lines of ``text`` containing ``needle`` (1-based)."""
    found = [
        i
        for i, line in enumerate(text.splitlines(), 1)
        if (needle.search(line) if isinstance(needle, re.Pattern) else needle in line)
    ]
    return LineRange(found[0], found[-1]) if found else None


def span_lines(*ranges: Optional[LineRange]) -> Optional[LineRange]:
    """The smallest range covering all the given (known) ranges."""
    known = [r for r in ranges if r is not None]
    if not known:
        return None
    return LineRange(min(r.start for r in known), max(r.end for r in known))


def get_node(node: Any, *keys: Any) -> Any:
    """``node[keys[0]][keys[1]]...``, or ``None`` if any part does not exist."""
    for key in keys:
        try:
            node = node[key]
        except (KeyError, IndexError, TypeError):
            return None
    return node
