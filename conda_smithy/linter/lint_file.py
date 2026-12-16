import re
from collections import UserDict
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Optional

from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString

from conda_smithy.linter.messages.base import LineRange
from conda_smithy.utils import get_yaml

_MISSING = object()

# "outputs[0].requirements.host" -> "outputs", 0, "requirements", "host"
_KEY = r"[^.\[\]]+"
_PATH = re.compile(rf"{_KEY}(\[\d+\])*(\.{_KEY}(\[\d+\])*)*")
_PATH_PART = re.compile(rf"\[(\d+)\]|({_KEY})")


def _split_path(path: str) -> Optional[list[str | int]]:
    """Split a dotted path into keys and list indexes, or None if malformed."""
    if not _PATH.fullmatch(path):
        return None
    return [int(index) if index else key for index, key in _PATH_PART.findall(path)]


class LintFile(UserDict):
    def __init__(self, *args, **kwargs):
        self._file_path = None
        self._raw = None
        self._raw_tree = _MISSING
        super().__init__(*args, **kwargs)

    @property
    def file_path(self):
        return self._file_path

    @file_path.setter
    def file_path(self, value):
        self._file_path = value

    @property
    def raw(self):
        return self._raw

    @raw.setter
    def raw(self, value):
        self._raw = value
        self._raw_tree = _MISSING

    def _parsed_raw(self):
        """The raw text parsed with ruamel, which records line positions.

        Parsed once and cached until ``raw`` changes. ``self.data`` cannot be
        used for this: copying the top-level keys into a plain dict loses
        their positions.
        """
        if self._raw_tree is _MISSING:
            self._raw_tree = None
            if self._raw:
                try:
                    self._raw_tree = get_yaml().load(self._raw)
                except Exception:
                    pass
        return self._raw_tree

    def find_line(self, key: Any, value: Any = _MISSING) -> Optional[LineRange]:
        """Return the lines in ``raw`` where ``key`` is set to ``value``.

        The range runs from the line of ``key`` to the last line of its value,
        so for a section (dict/list) it covers the whole section, and for a
        block scalar (``|`` or ``>``) it covers all of its lines.

        ``key`` is either:

        - a dotted path from the top of the document, with ``[i]`` for list
          items, e.g. ``"build.number"`` or ``"outputs[0].requirements.host"``.
          It matches only that exact location; or
        - a single key with no ``.`` or ``[``, e.g. ``"license"``, which is
          searched for anywhere in the document (including mappings nested in
          lists such as ``outputs``), first match in document order.

        ``value`` may be a scalar or a whole section; if it is omitted, any
        value matches. Returns ``None`` if there is no match or ``raw`` is
        not set.

        >>> lf.find_line("build", lf["build"])  # build:\n  number: 0
        LineRange(start=9, end=10)
        >>> lf.find_line("build.number", 0)
        LineRange(start=10, end=10)
        """
        root = self._parsed_raw()
        if isinstance(key, str) and ("." in key or "[" in key):
            path = _split_path(key)
            return None if path is None else self._find_path(root, path, value)
        return next(self._find_lines(root, key, value), None)

    def _find_path(
        self, node: Any, path: list[str | int], value: Any
    ) -> Optional[LineRange]:
        *parents, last = path
        for part in parents:
            try:
                node = node[part]
            except (KeyError, IndexError, TypeError):
                return None
        try:
            child = node[last]
            if value is not _MISSING and child != value:
                return None
            if isinstance(last, int):
                if isinstance(node, Mapping):
                    return None
                # [line, col], 0-based
                start, col = node.lc.data[last]
                end = self._last_line(child, start, col)
            else:
                if not isinstance(node, Mapping):
                    return None
                # [key_line, key_col, value_line, value_col], 0-based
                start, col, value_line, _ = node.lc.data[last]
                end = self._last_line(child, value_line, col)
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            return None
        return LineRange(start + 1, max(start, end) + 1)

    def _find_lines(self, node: Any, key: Any, value: Any) -> Iterator[LineRange]:
        if isinstance(node, Mapping):
            for k, v in node.items():
                if k == key and (value is _MISSING or v == value):
                    try:
                        # [key_line, key_col, value_line, value_col], 0-based
                        key_line, key_col, value_line, _ = node.lc.data[k]
                    except (AttributeError, KeyError, ValueError, TypeError):
                        pass
                    else:
                        end = self._last_line(v, value_line, key_col)
                        yield LineRange(key_line + 1, max(key_line, end) + 1)
                yield from self._find_lines(v, key, value)
        elif isinstance(node, Sequence) and not isinstance(node, str):
            for item in node:
                yield from self._find_lines(item, key, value)

    def _last_line(self, node: Any, line: int, col: int) -> int:
        """The 0-based last line of ``node``, which starts on ``line``.

        ``col`` is the column of the key or list item that holds ``node``;
        it is used to find where a block scalar ends.
        """
        lc = getattr(node, "lc", None)
        if isinstance(node, Mapping) and node and lc is not None:
            last = next(reversed(node))
            key_line, key_col, value_line, _ = lc.data[last]
            return max(key_line, self._last_line(node[last], value_line, key_col))
        if isinstance(node, Sequence) and not isinstance(node, str) and node:
            if lc is not None:
                item_line, item_col = lc.data[len(node) - 1]
                return self._last_line(node[-1], item_line, item_col)
        if isinstance(node, (LiteralScalarString, FoldedScalarString)):
            return self._block_scalar_end(line, col)
        return line

    def _block_scalar_end(self, indicator_line: int, col: int) -> int:
        """The 0-based last content line of a block scalar.

        Content lines are the ones after the ``|``/``>`` indicator that are
        indented further than ``col``; blank lines inside are part of it.
        """
        lines = self._raw.splitlines()
        end = indicator_line
        for i in range(indicator_line + 1, len(lines)):
            text = lines[i]
            if not text.strip():
                continue
            if len(text) - len(text.lstrip(" ")) <= col:
                break
            end = i
        return end
