"""Tests for the line ranges attached to lints and hints."""

import re
import textwrap
from pathlib import Path

import pytest

import conda_smithy.lint_recipe as linter
from conda_smithy.linter import messages as msg
from conda_smithy.linter.messages.base import LineRange
from conda_smithy.linter.utils import (
    _with_locations,
    find_lines,
    find_text_lines,
    find_value_lines,
    span_lines,
)
from conda_smithy.utils import get_yaml

LINE_PREFIX = re.compile(r"^(L\d+(?:-L\d+)?): ")


def _write(tmp_path: Path, filename: str, content: str) -> Path:
    (tmp_path / filename).write_text(textwrap.dedent(content).lstrip("\n"))
    return tmp_path


def _lines_of(messages: list[str], text: str) -> str | None:
    """The `L<n>` / `L<n>-L<m>` prefix of the messages containing `text`."""
    prefixes = set()
    for message in messages:
        if text in message:
            match = LINE_PREFIX.match(message)
            prefixes.add(match.group(1) if match else None)
    # some lints are emitted once per recipe config file; all copies must agree
    (prefix,) = prefixes
    return prefix


META_YAML = """
    {% set version = "1.0" %}

    package:
      name: foo
      version: {{ version }}

    source:
      url: https://pypi.io/packages/source/f/foo/foo-{{ version }}.tar.gz

    build:
      number: 0
      script: python setup.py install

    requirements:
      build:
        - {{ compiler('c') }}
        - sysroot_linux-64 2.17
      host:
        - python
      run:
        - python >=3.8

    about:
      license: unknown
"""


RECIPE_YAML = """
    context:
      version: "1.0"

    package:
      name: foo
      version: ${{ version }}

    source:
      url: https://pypi.io/packages/source/f/foo/foo-${{ version }}.tar.gz

    build:
      number: 0

    requirements:
      build:
        - ${{ compiler('c') }}
        - sysroot_linux-64 2.17
      host:
        - python
      run:
        - python >=3.8

    about:
      license: unknown
"""


def test_main_prefixes_lints_with_lines_v0(tmp_path):
    recipe_dir = _write(tmp_path, "meta.yaml", META_YAML)
    lints, hints = linter.main(str(recipe_dir), return_hints=True)

    # single-line problems
    assert _lines_of(lints, "please add a sha256") == "L8"
    assert _lines_of(lints, "recipe license cannot be unknown") == "L24"
    assert _lines_of(lints, "python requirement without any version") == "L21"
    assert _lines_of(lints, "sysroot_linux-<arch> directly") == "L17"
    assert _lines_of(hints, "PyPI default URL") == "L8"
    assert _lines_of(hints, "should use pip") == "L12"
    # problems with a section span the whole section
    assert _lines_of(lints, "The home item is expected") == "L23-L24"
    assert _lines_of(lints, "using a compiler") == "L15-L17"
    # problems with something absent from the recipe have no lines to point at
    assert _lines_of(lints, "The recipe must have some tests.") is None


def test_main_prefixes_lints_with_lines_v1(tmp_path):
    recipe_dir = _write(tmp_path, "recipe.yaml", RECIPE_YAML)
    lints, hints = linter.main(str(recipe_dir), return_hints=True)

    assert _lines_of(lints, "please add a sha256") == "L9"
    assert _lines_of(lints, "recipe license cannot be unknown") == "L24"
    assert _lines_of(lints, "python requirement without any version") == "L21"
    assert _lines_of(lints, "sysroot_linux-<arch> directly") == "L17"
    assert _lines_of(hints, "PyPI default URL") == "L9"
    assert _lines_of(lints, "The homepage item is expected") == "L23-L24"
    assert _lines_of(lints, "using a compiler") == "L15-L17"


def test_section_lints_span_the_section(tmp_path):
    recipe_dir = _write(
        tmp_path,
        "meta.yaml",
        """
        package:
          name: foo
          version: "1.0"
        build:
          noarch: python
          script: pip install .
        requirements:
          run:
            - python
          host:
            - python
            - pip
        about:
          home: https://example.com
          license: MIT
          summary: foo
        """,
    )
    lints = linter.main(str(recipe_dir))
    assert _lines_of(lints, "must have a `build/number` section") == "L4-L6"
    assert _lines_of(lints, "sections should be defined in the following order") == (
        "L7-L12"
    )


def test_selector_lines_are_one_based(tmp_path):
    recipe_dir = _write(
        tmp_path,
        "meta.yaml",
        """
        package:
          name: foo
        build:
          number: 0
          skip: true # [win]
        """,
    )
    lints = linter.main(str(recipe_dir))
    assert _lines_of(lints, "Selectors are suggested") == "L5"


def test_lint_recipe_messages_carry_lines(tmp_path):
    recipe_dir = _write(tmp_path, "meta.yaml", META_YAML)
    meta = get_yaml().load(
        linter.render_meta_yaml((recipe_dir / "meta.yaml").read_text())
    )
    messages = list(linter.lint_recipe(meta, str(recipe_dir)))
    (missing_home,) = [
        m
        for m in messages
        if isinstance(m, msg.r.MissingAboutItem) and m.item == "home"
    ]
    assert missing_home.line_no == LineRange(23, 24)
    # the rendered message itself is unchanged
    assert not LINE_PREFIX.match(str(missing_home))
    assert missing_home.with_line_no() == f"L23-L24: {missing_home}"


def test_line_no_normalization():
    assert msg.r.SourceHash(line_no=3).line_no == LineRange(3, 3)
    assert msg.r.SourceHash(line_no=(3, 5)).line_no == LineRange(3, 5)
    assert msg.r.SourceHash().line_no is None
    message = msg.r.SourceHash()
    message.line_no = 7
    assert message.line_no == LineRange(7, 7)
    assert str(LineRange(7, 7)) == "L7"
    assert str(LineRange(3, 5)) == "L3-L5"


def test_dump_includes_line_no_for_instances():
    message = msg.r.SourceHash(line_no=(12, 14))
    assert message.dump()["line_no"] == [12, 14]
    assert msg.r.SourceHash().dump()["line_no"] is None
    # the static (class-level) dump used for the docs registry has no lines
    assert "line_no" not in msg.r.SourceHash.dump()
    # the rest of the dump is identical
    instance_dump = message.dump()
    del instance_dump["line_no"]
    assert instance_dump == msg.r.SourceHash.dump()


def test_line_no_does_not_affect_equality_or_rendering():
    assert msg.r.SourceHash(line_no=1) == msg.r.SourceHash(line_no=2)
    assert str(msg.r.SourceHash(line_no=1)) == str(msg.r.SourceHash())
    assert msg.r.SourceHash().with_line_no() == str(msg.r.SourceHash())


@pytest.fixture
def yaml_node():
    return get_yaml().load(textwrap.dedent("""
        a:
          b: 1
          c:
            - x
            - y
        d: 2.5
        e: |
          literal 1
          literal 2
        f: >
          folded 1
          folded 2
        g: last
        """).lstrip("\n"))


@pytest.mark.parametrize(
    "keys, expected",
    [
        ((), (1, 13)),
        (("a",), (1, 5)),
        (("a", "b"), (2, 2)),
        (("a", "c"), (3, 5)),
        (("a", "c", 1), (5, 5)),
        (("d",), (6, 6)),
        (("e",), (7, 9)),
        (("f",), (10, 12)),
        (("g",), (13, 13)),
        # missing keys fall back to the deepest key that exists
        (("a", "missing"), (1, 5)),
        (("a", "c", 5), (3, 5)),
        # ... but not to the whole document
        (("missing",), None),
    ],
)
def test_find_lines(yaml_node, keys, expected):
    assert find_lines(yaml_node, *keys) == (LineRange(*expected) if expected else None)


def test_find_lines_without_positions():
    assert find_lines({"a": 1}, "a") is None
    assert find_lines({"a": 1}) is None
    assert find_lines(None, "a") is None


def test_find_lines_ignores_items_added_after_loading(yaml_node):
    yaml_node["a"]["c"].append("added in memory")
    assert find_lines(yaml_node, "a", "c") == LineRange(3, 5)


def test_find_value_lines(yaml_node):
    assert find_value_lines(yaml_node, "y") == LineRange(5, 5)
    assert find_value_lines(yaml_node, lambda v: isinstance(v, float)) == LineRange(
        6, 6
    )
    assert find_value_lines(yaml_node, lambda v: "literal" in str(v)) == LineRange(7, 9)
    assert find_value_lines(yaml_node, "missing") is None
    assert find_value_lines(None, "y") is None


def test_find_text_lines():
    text = "one\ntwo\nthree two\nfour\n"
    assert find_text_lines(text, "two") == LineRange(2, 3)
    assert find_text_lines(text, re.compile(r"^th")) == LineRange(3, 3)
    assert find_text_lines(text, "five") is None


def test_span_lines():
    assert span_lines(LineRange(3, 4), None, LineRange(1, 2)) == LineRange(1, 4)
    assert span_lines(None, None) is None


LOCATE_META = """
    package:
      name: foo
      version: 1.0
    requirements:
      host:
        - python
      run:
        - python >=3.8
        - numpy>=1
    about:
      license: MIT
    extra:
      recipe-maintainers:
        - alice
        - bob
"""


@pytest.fixture
def locate_meta():
    return get_yaml().load(textwrap.dedent(LOCATE_META).lstrip("\n"))


@pytest.mark.parametrize(
    "message, expected",
    [
        # static `location`s
        (msg.r.UnknownLicense(), (11, 11)),
        # ... falling back to the section when the key is missing
        (msg.r.BuildNumberMissing(), None),  # no `build` section at all
        (msg.r.MissingAboutItem(item="home"), (10, 11)),
        (msg.r.PythonLowerBound(), (7, 9)),
        # `locate()` overrides using the message's attributes
        (
            msg.r.RequirementSeparateNameVersion(
                section="run", requirement="numpy>=1", name="numpy", pin=">=1"
            ),
            (9, 9),
        ),
        (msg.cf.MaintainerMissing(maintainer="bob"), (15, 15)),
        (
            msg.r.VersionParsedAsFloat(
                key="package.version", value=1.0, recipe_version=0
            ),
            (3, 3),
        ),
        (msg.r.UnexpectedSection(section="extra"), (12, 15)),
        # messages without a location
        (msg.r.RequiredTests(), None),
    ],
)
def test_locate(locate_meta, message, expected):
    assert message.locate(locate_meta) == (LineRange(*expected) if expected else None)


def test_with_locations(locate_meta):
    explicit = msg.r.UnknownLicense(line_no=1)
    located = msg.r.UnknownLicense()
    unlocated = msg.r.RequiredTests()
    messages = list(
        _with_locations([explicit, located, unlocated], locate_meta, LineRange(5, 6))
    )
    # an explicit `line_no` wins over `locate()`, which wins over the default
    assert [m.line_no for m in messages] == [
        LineRange(1, 1),
        LineRange(11, 11),
        LineRange(5, 6),
    ]


def test_with_locations_survives_locate_errors(monkeypatch, locate_meta):
    def broken(self, meta):
        raise RuntimeError("oops")

    monkeypatch.setattr(msg.r.UnknownLicense, "locate", broken)
    (message,) = _with_locations([msg.r.UnknownLicense()], locate_meta)
    assert message.line_no is None
