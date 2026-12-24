import re
from collections import UserDict, UserList
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Optional, Union

from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString

from conda_smithy.linter.messages.base import LineRange
from conda_smithy.utils import get_yaml
from rattler_build_conda_compat import loader as rattler_loader
from rattler_build_conda_compat.recipe_sources import get_all_sources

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


def get_recipe_v1_section(meta, name) -> Union[dict, list[dict]]:
    if name == "requirements":
        return rattler_loader.load_all_requirements(meta)
    elif name == "tests":
        return rattler_loader.load_all_tests(meta)
    elif name == "source":
        sources = get_all_sources(meta)
        return list(sources)

    return meta.get(name, {})


def span_lines(*ranges: Optional[LineRange]) -> Optional[LineRange]:
    """The smallest range covering all the given ranges; ``None`` ones are skipped."""
    ranges = [r for r in ranges if r is not None]
    if not ranges:
        return None
    return LineRange(min(r.start for r in ranges), max(r.end for r in ranges))


def lines_in_text(text: str, start: int, end: Optional[int] = None) -> LineRange:
    """The 1-based lines of ``text[start:end]``, from character offsets."""
    first = text.count("\n", 0, start) + 1
    last = text.count("\n", 0, max(start, (end or start + 1) - 1)) + 1
    return LineRange(first, last)


def lines_from_indexes(indexes: list[int], base: int = 0) -> Optional[LineRange]:
    """The range covering line ``indexes``, which count from ``base`` (0 or 1)."""
    if not indexes:
        return None
    return LineRange(min(indexes) + 1 - base, max(indexes) + 1 - base)


class LintFileSection(UserDict):
    def __init__(self, start_index: int = 1, *args, **kwargs):
        self._file_path = None
        self._raw = None
        self._raw_tree = _MISSING
        self._start_index = start_index
        self._is_section = True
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
                else:
                    if self._is_section:
                        self._raw_tree = self._unwrap(self._raw_tree)
        return self._raw_tree

    @staticmethod
    def _unwrap(tree: Any) -> Any:
        """The value under the single key (or list item) a section's raw starts with.

        A section's raw text begins with its own key line (``about:``) or
        list item (``- name: a``), so it parses to ``{"about": {...}}`` or
        ``[{...}]``. Unwrap that so the tree matches the section's data,
        keeping the positions, which are relative to the section's raw.
        """
        if isinstance(tree, Mapping) and len(tree) == 1:
            return next(iter(tree.values()))
        if isinstance(tree, Sequence) and not isinstance(tree, str) and len(tree) == 1:
            return tree[0]
        return tree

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
        value matches. If the value under ``key`` is a list that does not
        equal ``value`` but contains it, the lines of that list item are
        returned instead, e.g. ``requirements.find_line("build", "numpy x.x")``
        gives the line of ``- numpy x.x``. Returns ``None`` if there is no
        match or ``raw`` is not set.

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
                return self._find_item(child, value)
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
        return LineRange(start + self._start_index, max(start, end) + self._start_index)

    def _find_lines(self, node: Any, key: Any, value: Any) -> Iterator[LineRange]:
        if isinstance(node, Mapping):
            for k, v in node.items():
                if k == key and value is not _MISSING and v != value:
                    item_lines = self._find_item(v, value)
                    if item_lines is not None:
                        yield item_lines
                elif k == key:
                    try:
                        # [key_line, key_col, value_line, value_col], 0-based
                        key_line, key_col, value_line, _ = node.lc.data[k]
                    except (AttributeError, KeyError, ValueError, TypeError):
                        pass
                    else:
                        end = self._last_line(v, value_line, key_col)
                        yield LineRange(
                            key_line + self._start_index,
                            max(key_line, end) + self._start_index,
                        )
                yield from self._find_lines(v, key, value)
        elif isinstance(node, Sequence) and not isinstance(node, str):
            for item in node:
                yield from self._find_lines(item, key, value)

    def _find_item(self, node: Any, value: Any) -> Optional[LineRange]:
        """The lines of the first item of list ``node`` equal to ``value``, if any."""
        if not isinstance(node, Sequence) or isinstance(node, str):
            return None
        for i, item in enumerate(node):
            if item == value:
                try:
                    # [line, col], 0-based
                    line, col = node.lc.data[i]
                except (AttributeError, KeyError, IndexError, TypeError, ValueError):
                    return None
                end = self._last_line(item, line, col)
                return LineRange(
                    line + self._start_index, max(line, end) + self._start_index
                )
        return None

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

    @property
    def line_range(self) -> Optional[LineRange]:
        """Return the line range of this section in the parent file.

        The range starts at ``start_index`` (the section's first line in the
        parent file, 1-based) and spans as many lines as ``raw`` has,
        ignoring trailing blank lines. ``None`` if ``raw`` is not set, since
        the section's length is then unknown.
        """
        if not self._raw:
            return None
        n_lines = max(len(self._raw.rstrip().splitlines()), 1)
        return LineRange(self._start_index, self._start_index + n_lines - 1)

    def get_section(
        self, name: str, default_value: Any = None, recipe_version: int | None = None
    ) -> "LintFileSection | list[LintFileSection] | Any":
        """Return the section under ``name`` as its own ``LintFileSection``.

        ``name`` is a key of this section, or a dotted path to a nested one
        (``"outputs[0].requirements"``), as for ``find_line``.

        - If the value there is a mapping, returns one ``LintFileSection``.
        - If it is a list (e.g. ``outputs``, or a v0 ``source`` with several
          entries), returns a list with one item per entry: a
          ``LintFileSection`` for each mapping, and other entries (e.g.
          requirement strings) unchanged.

        A section's data is its mapping, and its ``start_index`` is its first
        line in the file (the line of ``name``, or of the ``-`` that starts a
        list item), so its ``line_range`` and ``find_line`` give line numbers
        in the whole file. Its ``raw`` is the section's own lines, and
        ``file_path`` is inherited.

        Returns ``default_value`` if ``name`` is missing or malformed, or if
        its value is neither a mapping nor a list (e.g. a string).

        >>> about = lf.get_section("about")
        >>> about.line_range, about.find_line("license")
        (LineRange(start=20, end=24), LineRange(start=23, end=23))
        >>> [out.line_range for out in lf.get_section("outputs")]
        [LineRange(start=13, end=19), LineRange(start=20, end=24)]
        """
        # TODO: kinda a hack to have this list of keys
        if recipe_version == 1 and name in ("requirements", "tests", "source"):
            value =  get_recipe_v1_section(self, name)
            path = [name]
        else:
            if isinstance(name, str) and ("." in name or "[" in name):
                path = _split_path(name)
                if path is None:
                    return default_value
            else:
                path = [name]

            value = self.data
            for part in path:
                try:
                    value = value[part]
                except (KeyError, IndexError, TypeError):
                    return default_value

        if isinstance(value, Mapping):
            return self._make_section(path, value)
        if isinstance(value, Sequence) and not isinstance(value, str):
            # mappings become sections; other items (e.g. requirement
            # strings) can't be one, so they are kept as they are
            return LintFileList(
                (
                    self._make_section([*path, i], item)
                    if isinstance(item, Mapping)
                    else item
                )
                for i, item in enumerate(value)
            ).located_at(self, name)
        return default_value

    def with_data(self, data: Mapping) -> "LintFileSection":
        """A section holding ``data`` instead, at this section's place in the file.

        For data derived from this section (e.g. v1 requirements with their
        ``if``/``then`` conditionals resolved): lines are still looked up in
        this section's text.
        """
        section = LintFileSection(start_index=self._start_index)
        section.update(data)
        section._file_path = self._file_path
        section._is_section = self._is_section
        section.raw = self._raw
        return section

    def _make_section(self, path: list[str | int], value: Mapping) -> "LintFileSection":
        """A ``LintFileSection`` for ``value``, found at ``path`` in this section."""
        section = LintFileSection(start_index=self._start_index, **value)
        section._is_section = True
        section.file_path = self._file_path
        lines = self._find_path(self._parsed_raw(), path, _MISSING)
        if lines is not None:
            section._start_index = lines.start
            raw_lines = (self._raw or "").splitlines()
            first = lines.start - self._start_index
            section.raw = (
                "\n".join(raw_lines[first : first + lines.end - lines.start + 1]) + "\n"
            )
        return section

    def find_value(self, match: Any) -> Optional[LineRange]:
        """Return the lines of the first value in ``raw`` that matches ``match``.

        Unlike ``find_line``, no key is needed: the whole section is searched.
        ``match`` is a value to compare with ``==``, or a callable that takes
        a value and returns whether it matches. Only scalars are compared:
        list items, such as requirements, and the values of keys. For a list
        item the range is the item's lines; for a key's value it starts at
        the key.

        >>> lf.find_value("toolchain")  # requirements: build: - toolchain
        LineRange(start=14, end=14)
        >>> lf.find_value(lambda v: v.startswith("sysroot_linux"))
        LineRange(start=16, end=16)
        """
        return next(self._find_values(self._parsed_raw(), match), None)

    def _find_values(self, node: Any, match: Any) -> Iterator[LineRange]:
        def matches(value: Any) -> bool:
            if isinstance(value, Mapping) or (
                isinstance(value, Sequence) and not isinstance(value, str)
            ):
                return False
            try:
                return bool(match(value)) if callable(match) else value == match
            except Exception:
                return False

        lc = getattr(node, "lc", None)
        if isinstance(node, Mapping):
            items = node.items()
        elif isinstance(node, Sequence) and not isinstance(node, str):
            items = enumerate(node)
        else:
            return
        for k, v in items:
            if matches(v) and lc is not None:
                try:
                    # mappings: [key_line, key_col, value_line, value_col]
                    # sequences: [line, col]; all 0-based
                    position = lc.data[k]
                except (KeyError, IndexError, TypeError):
                    position = None
                if position is not None:
                    line, col = position[0], position[1]
                    value_line = position[2] if len(position) > 2 else line
                    end = self._last_line(v, value_line, col)
                    yield LineRange(
                        line + self._start_index, max(line, end) + self._start_index
                    )
            yield from self._find_values(v, match)


class LintFileList(UserList):
    """A list from a recipe section that knows where it is in the file.

    Returned by ``LintFileSection.get_section`` for list values, and can be
    built around derived data (e.g. requirements with v1 conditionals
    resolved) with ``LintFileList(data).located_at(section, key)``. Lines
    are looked up in ``section`` at ``key``; without a location, lookups
    return ``None``.
    """

    _section: Optional[LintFileSection] = None
    _key: Optional[str] = None

    def located_at(self, section: Any, key: str) -> "LintFileList":
        """Set where the list is: under ``key`` in ``section``. Returns ``self``."""
        if isinstance(section, LintFileSection):
            self._section = section
            self._key = key
        return self

    @property
    def line_range(self) -> Optional[LineRange]:
        """The lines of the whole list, from its key."""
        if self._section is None:
            return None
        return self._section.find_line(self._key)

    def find_line(self, value: Any = _MISSING) -> Optional[LineRange]:
        """The lines of the first item equal to ``value`` (the whole list if omitted).

        >>> run_reqs.find_line("python")  # run:\n  - python
        LineRange(start=19, end=19)
        """
        if self._section is None:
            return None
        if value is _MISSING:
            return self.line_range
        return self._section.find_line(self._key, value)


class LintFile(LintFileSection):
    def __init__(self, file_path, *args, **kwargs):
        self._file_path = file_path
        self._raw = None
        self._raw_tree = _MISSING
        self._start_index = 1
        self._is_section = False
        super().__init__(*args, **kwargs)

        # TODO: might want to defer loading
        self._load_raw()

    def _load_raw(self):
        """Read the file and return the plain contents"""
        with open(self._file_path, encoding="utf-8") as fp:
            self._raw = fp.read()
        self._parsed_raw()
