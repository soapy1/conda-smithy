from __future__ import annotations

import copy
import inspect
import os
import re
import time
import tomllib
from collections.abc import Generator, Iterable, Mapping, Sequence
from functools import lru_cache, wraps
from glob import glob
from typing import Any, Optional, Union

import requests
from conda.models.version import InvalidVersionSpec, VersionOrder
from conda_build.metadata import (
    FIELDS as _CONDA_BUILD_FIELDS,
)
from rattler_build_conda_compat import loader as rattler_loader
from rattler_build_conda_compat.recipe_sources import get_all_sources
from requests.exceptions import Timeout
from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString

from conda_smithy.deprecations import deprecated
from conda_smithy.linter import messages as msg
from conda_smithy.linter.messages.base import LineRange, LinterMessage
from conda_smithy.utils import get_yaml

FIELDS = copy.deepcopy(_CONDA_BUILD_FIELDS)

# Just in case 'extra' moves into conda_build
if "extra" not in FIELDS.keys():
    FIELDS["extra"] = {}

FIELDS["extra"]["recipe-maintainers"] = ()
FIELDS["extra"]["feedstock-name"] = ""

EXPECTED_SECTION_ORDER = [
    "package",
    "source",
    "build",
    "requirements",
    "test",
    "app",
    "outputs",
    "about",
    "extra",
]

REQUIREMENTS_ORDER = ["build", "host", "run"]

TEST_KEYS = {"imports", "commands"}
TEST_FILES = ["run_test.py", "run_test.sh", "run_test.bat", "run_test.pl"]


sel_pat = re.compile(r"(.+?)\s*(#.*)?\[([^\[\]]+)\](?(2).*)$")
jinja_pat = re.compile(r"\s*\{%\s*(set)\s+[^\s]+\s*=\s*[^\s]+\s*%\}")
JINJA_VAR_PAT = re.compile(r"{{(.*?)}}")

CONDA_BUILD_TOOL = "conda-build"
RATTLER_BUILD_TOOL = "rattler-build"

VALID_PYTHON_BUILD_BACKENDS = [
    "setuptools",
    "flit",
    "flit-core",
    "hatchling",
    "poetry",
    "poetry-core",
    "pdm-backend",
    "pdm-pep517",
    "pymsbuild",
    "meson-python",
    "scikit-build-core",
    "sphinx-theme-builder",
    "maturin",
    "jupyter_packaging",
    "whey",
    "uv-build",
    "pbr",
]


# TODO: Remove structured_lints arg here and below, once we have proper schema check in place.
def _get_section(
    parent: dict,
    name: str,
    structured_lints: list[LinterMessage],
    recipe_version: int = 0,
) -> dict:
    if recipe_version == 0:
        return _get_meta_section(parent, name, structured_lints)
    elif recipe_version == 1:
        return get_recipe_v1_section(parent, name)
    else:
        raise ValueError(f"Unknown recipe version: {recipe_version}")


@deprecated(
    "2026.11",
    "2027.2",
    addendum="Internal utility function.",
)
def get_section(parent, name, lints, recipe_version: int = 0) -> dict:
    structured_lints = []
    ret = _get_section(parent, name, structured_lints, recipe_version)
    lints.extend(x.as_string() for x in structured_lints)
    return ret


def _get_meta_section(
    parent: dict, name: str, structured_lints: list[LinterMessage]
) -> dict:
    if name == "source":
        return _get_list_section(parent, name, structured_lints, allow_single=True)
    elif name == "outputs":
        return _get_list_section(parent, name, structured_lints)

    section = parent.get(name, {})
    if not isinstance(section, Mapping):
        structured_lints.append(
            msg.r.SectionHasInvalidType(
                name=name,
                section_type=type(section).__name__,
                allowed_types=["dictionary"],
                line_no=find_lines(parent, name),
            )
        )
        section = {}
    return section


@deprecated(
    "2026.11",
    "2027.2",
    addendum="Internal utility function.",
)
def get_meta_section(parent, name, lints):
    structured_lints = []
    ret = _get_meta_section(parent, name, structured_lints)
    lints.extend(x.as_string() for x in structured_lints)
    return ret


def get_recipe_v1_section(meta, name) -> Union[dict, list[dict]]:
    if name == "requirements":
        return rattler_loader.load_all_requirements(meta)
    elif name == "tests":
        return rattler_loader.load_all_tests(meta)
    elif name == "source":
        sources = get_all_sources(meta)
        return list(sources)

    return meta.get(name, {})


def _get_list_section(
    parent: dict,
    name: str,
    structured_lints: list[LinterMessage],
    allow_single: bool = False,
) -> list:
    section = parent.get(name, [])
    if allow_single and isinstance(section, Mapping):
        return [section]
    elif isinstance(section, Sequence) and not isinstance(section, str):
        return section
    else:
        section_type = f"{type(section).__module__}.{type(section).__name__}"
        structured_lints.append(
            msg.r.SectionHasInvalidType(
                name=name,
                section_type=section_type,
                allowed_types=["dictionary", "list"] if allow_single else ["list"],
                line_no=find_lines(parent, name),
            )
        )
        return [{}]


@deprecated(
    "2026.11",
    "2027.2",
    addendum="Internal utility function.",
)
def get_list_section(parent, name, lints, allow_single=False):
    structured_lints = []
    ret = _get_list_section(parent, name, structured_lints, allow_single)
    lints.extend(x.as_string() for x in structured_lints)
    return ret


def find_local_config_file(recipe_dir: str, filename: str) -> Optional[str]:
    # support
    # 1. feedstocks
    # 2. staged-recipes with custom conda-forge.yaml in recipe
    # 3. staged-recipes
    found_filesname = (
        glob(os.path.join(recipe_dir, filename))
        or glob(
            os.path.join(recipe_dir, "..", filename),
        )
        or glob(
            os.path.join(recipe_dir, "..", "..", filename),
        )
    )

    return found_filesname[0] if found_filesname else None


def is_selector_line(
    line, allow_platforms=False, allow_keys=set(), only_in_comment=False
):
    # Using the same pattern defined in conda-build (metadata.py),
    # we identify selectors.
    line = line.rstrip()
    if line.lstrip().startswith("#"):
        # Don't bother with comment only lines
        return False
    m = sel_pat.match(line)
    if m:
        if only_in_comment and not m.group(2):
            return False
        nouns = {w for w in m.group(3).split() if w not in ("not", "and", "or")}
        allowed_nouns = (
            {"win", "linux", "osx", "unix"} if allow_platforms else set()
        ) | allow_keys

        if nouns.issubset(allowed_nouns):
            # the selector only contains (a boolean chain of) platform selectors
            # and/or keys from the conda_build_config.yaml
            return False
        else:
            return True
    return False


def is_jinja_line(line):
    line = line.rstrip()
    m = jinja_pat.match(line)
    if m:
        return True
    return False


def selector_lines(lines, only_in_comment=False):
    for i, line in enumerate(lines):
        if is_selector_line(line, only_in_comment=only_in_comment):
            yield line, i


def jinja_lines(lines):
    for i, line in enumerate(lines):
        if is_jinja_line(line):
            yield line, i


def _lint_recipe_name_str(
    recipe_name: str, recipe_version: int
) -> Generator[LinterMessage]:
    # Avoid false positives if the recipe is using variables
    # from conda_build_config.yaml.
    # https://github.com/conda-forge/conda-smithy/issues/2224
    if recipe_version == 1 and "${{" in recipe_name:
        return
    if re.match(r"^[a-z0-9_\-.]+$", recipe_name) is None:
        yield msg.r.InvalidPackageName()


# TODO: when we remove deprecated lint functions, let's redo this into a single lint.
def _lint_package_version_str(version: Optional[str]) -> Generator[LinterMessage]:
    if version is None:
        yield msg.r.MissingVersion()

    ver = str(version)

    if "${{" in ver:
        # version is templatised. skip the lint
        return

    try:
        VersionOrder(ver)
    except InvalidVersionSpec as e:
        yield msg.r.InvalidVersion(version=ver, error=str(e))


PINNING_FEEDSTOCK_RAW = (
    "https://raw.githubusercontent.com/conda-forge/conda-forge-pinning-feedstock/main"
)


# cache size should be >= number of urls in use; old epochs are never needed again
@lru_cache(maxsize=5)
def _try_fetch_url_content(url: str, epoch_hour: int) -> Optional[str]:
    """private helper for _try_fetch_url_content_cached"""
    try:
        payload = requests.get(url, timeout=5)
    except Timeout:
        return None
    if payload.status_code != 200:
        # too bad, but not important enough to throw an error;
        # linter will rerun on the next commit anyway
        return None
    return payload.content.decode("utf-8")


def _try_fetch_url_content_cached(url: str) -> Optional[str]:
    """self-limited to update only once per hour"""
    epoch_hour = int(time.time() / 3600)  # time.time() is in seconds
    return _try_fetch_url_content(url, epoch_hour)


def load_linter_toml_metadata():
    url = f"{PINNING_FEEDSTOCK_RAW}/recipe/linter_hints/hints.toml"
    if (hints_toml_str := _try_fetch_url_content_cached(url)) is None:
        return None
    return tomllib.loads(hints_toml_str)


def get_global_pinning_python_min() -> Optional[str]:
    """The default `python_min` from conda-forge's global pinning, as a
    string, or None if it cannot be fetched."""
    url = f"{PINNING_FEEDSTOCK_RAW}/recipe/conda_build_config.yaml"
    if (pinning_yaml := _try_fetch_url_content_cached(url)) is None:
        return None
    python_min = get_yaml().load(pinning_yaml).get("python_min")
    if isinstance(python_min, Sequence) and not isinstance(python_min, str):
        # the first entry is the default; later entries are platform
        # exceptions gated by selector comments (e.g. win-arm64)
        python_min = python_min[0] if python_min else None
    return str(python_min) if python_min is not None else None


def flatten_v1_if_else(requirements: list[str | dict] | str) -> list[str]:
    flattened_requirements = []
    for req in requirements:
        if isinstance(req, Mapping):
            # A mapping that is not an `if`/`then` conditional, or one whose `then`
            # is missing, is malformed. Skip it so the rest of the recipe still gets
            # linted; raising here loses every other lint for the whole recipe.
            if "then" not in req:
                continue
            then = req["then"]
            flattened_requirements.extend(
                flatten_v1_if_else(then) if isinstance(then, list) else [then]
            )
            otherwise = req.get("else", [])
            flattened_requirements.extend(
                flatten_v1_if_else(otherwise)
                if isinstance(otherwise, list)
                else [otherwise]
            )
        elif req is not None:
            # A conditional that resolves to nothing (an `if` with no `then`) is
            # rendered as None. The declared return type is list[str], so drop it
            # here rather than letting every consumer guard against None.
            flattened_requirements.append(req)
    return flattened_requirements


def _get_all_test_requirements(
    meta: dict, structured_lints: list[LinterMessage], recipe_version: int
) -> list[str]:
    if recipe_version == 1:
        test_section = _get_section(meta, "tests", structured_lints, recipe_version)
        test_reqs = []
        for test_element in test_section:
            # `tests` written as a mapping, or an entry written as a bare string,
            # both iterate to something without `.get`. Skip rather than raise.
            if not isinstance(test_element, Mapping):
                continue
            test_reqs += (test_element.get("requirements") or {}).get("run") or []

            python_element = test_element.get("python")
            if isinstance(python_element, Mapping):
                py_version = python_element.get("python_version")

                if isinstance(py_version, str):
                    py_version = [py_version]

                if isinstance(py_version, list):
                    test_reqs += [f"python {pv}" for pv in py_version]
                else:
                    test_reqs.append("python")
    else:
        test_section = _get_section(meta, "test", structured_lints, recipe_version)
        test_reqs = test_section.get("requires") or []
    return test_reqs


@deprecated(
    "2026.11",
    "2027.2",
    addendum="Internal utility function.",
)
def get_all_test_requirements(
    meta: dict, lints: list[str], recipe_version: int
) -> list[str]:
    structured_lints = []
    ret = _get_all_test_requirements(meta, structured_lints, recipe_version)
    lints.extend(x.as_string() for x in structured_lints)
    return ret


def get_version_independent(
    build_section: dict[str, Any], language: str, recipe_version: int
) -> bool:
    version_independent = False
    if language == "python":
        if recipe_version == 1:
            version_independent = build_section.get(language, {}).get(
                "version_independent", False
            )
        else:
            version_independent = build_section.get(
                f"{language}_version_independent", False
            )
    return version_independent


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


def _at_lines(
    messages: Iterable[LinterMessage], line_no: Optional[LineRange]
) -> Generator[LinterMessage]:
    """Set ``line_no`` on messages that do not know their lines yet."""
    for message in messages:
        if message.line_no is None:
            message.line_no = line_no
        yield message


def split_lints_hints(
    lints_and_hints: Iterable[LinterMessage],
) -> tuple[list[LinterMessage], list[LinterMessage]]:
    """Split an iterable of ``LinterMessage``s into lists of lints and hints"""
    lints = []
    hints = []
    for lint_or_hint in lints_and_hints:
        if lint_or_hint.kind == "lint":
            lints.append(lint_or_hint)
        elif lint_or_hint.kind == "hint":
            hints.append(lint_or_hint)
        else:
            assert False, f"{lint_or_hint} neither lint or hint"
    return lints, hints


def _wrap_lint(
    func, *, lints: bool = True, hints: bool = False, args_after_lints_hints: int = 0
):
    @deprecated(
        "2026.11",
        "2027.2",
        prefix=f"{func.__module__}.{func.__qualname__.lstrip('_')}",
        addendum="Please use 'conda_smithy.lint_recipe.lint_recipe' to get all the lints and hints for a recipe.",
    )
    @wraps(func)
    def wrapper(*args, **kwargs):
        # Determine the position where "hints" used to be based on the total
        # number of positional arguments.
        wrapped_sig = inspect.signature(func)
        params = list(wrapped_sig.parameters.values())
        assert all(
            param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
            for param in params
        )
        lints_pos = len(params) - args_after_lints_hints
        if hints:
            params.insert(
                lints_pos,
                inspect.Parameter(
                    "hints",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=list[str],
                ),
            )
        if lints:
            params.insert(
                lints_pos,
                inspect.Parameter(
                    "lints",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=list[str],
                ),
            )
        legacy_sig = wrapped_sig.replace(parameters=params)
        bound_args = legacy_sig.bind(*args, **kwargs)
        if lints:
            lints_list = bound_args.arguments.pop("lints")
        if hints:
            hints_list = bound_args.arguments.pop("hints")
        lints_found, hints_found = split_lints_hints(
            func(*bound_args.args, **bound_args.kwargs)
        )
        if lints:
            lints_list.extend(x.as_string() for x in lints_found)
        if hints:
            hints_list.extend(x.as_string() for x in hints_found)

    return wrapper


def _wrap_hint(func, *, args_after_hints: int = 0):
    return _wrap_lint(
        func, lints=False, hints=True, args_after_lints_hints=args_after_hints
    )
