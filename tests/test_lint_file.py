import textwrap

import pytest

from conda_smithy.linter.lint_file import (
    LintFileList,
    LintFileSection,
    lines_from_indexes,
    lines_in_text,
    span_lines,
)
from conda_smithy.linter.messages.base import LineRange
from conda_smithy.utils import get_yaml

RECIPE = textwrap.dedent("""\
    package:
      name: foo
      version: "1.0"

    source:
      url: https://example.com/foo.tar.gz
      sha256: 0123

    requirements:
      build:
        - numpy x.x
        - toolchain
      host:
        - python
        - pip
      run:
        - python >=3.10

    outputs:
      - name: foo-a
        requirements:
          host:
            - numpy
      - name: foo-b
        script: |
          echo one
          echo two

    about:
      license: MIT
    """)


def lint_file(text: str = RECIPE, file_path: str = "recipe/meta.yaml"):
    """A ``LintFileSection`` for ``text``, as ``get_meta_yaml`` makes it."""
    meta = get_yaml().load(text)
    lf = LintFileSection(**meta)
    lf.file_path = file_path
    lf.raw = text
    return lf


def test_line_range_str():
    assert str(LineRange(5, 5)) == "L5"
    assert str(LineRange(5, 9)) == "L5-L9"


def test_line_range_of_whole_file():
    assert lint_file().line_range == LineRange(1, RECIPE.count("\n"))


def test_line_range_without_raw():
    assert LintFileSection(package={"name": "foo"}).line_range is None


@pytest.mark.parametrize(
    "key, expected",
    [
        ("package", LineRange(1, 3)),
        ("source", LineRange(5, 7)),
        ("requirements", LineRange(9, 17)),
        ("about", LineRange(29, 30)),
    ],
)
def test_find_line_top_level_key(key, expected):
    assert lint_file().find_line(key) == expected


def test_find_line_missing_key():
    assert lint_file().find_line("extra") is None


@pytest.mark.parametrize(
    "path, expected",
    [
        ("package.version", LineRange(3, 3)),
        ("requirements.host", LineRange(13, 15)),
        ("outputs[0]", LineRange(20, 23)),
        ("outputs[0].requirements.host", LineRange(22, 23)),
        # a block scalar ends where the indentation does
        ("outputs[1].script", LineRange(25, 27)),
        ("outputs[2]", None),
        ("package.license", None),
    ],
)
def test_find_line_dotted_path(path, expected):
    assert lint_file().find_line(path) == expected


def test_find_line_key_and_value():
    lf = lint_file()
    assert lf.find_line("name", "foo") == LineRange(2, 2)
    assert lf.find_line("name", "bar") is None


def test_find_line_list_item():
    lf = lint_file()
    assert lf.find_line("requirements.build", "toolchain") == LineRange(12, 12)
    assert lf.find_line("requirements.run", "python >=3.10") == LineRange(17, 17)
    assert lf.find_line("requirements.run", "python") is None


def test_find_value():
    lf = lint_file()
    assert lf.find_value("pip") == LineRange(15, 15)
    assert lf.find_value(lambda v: str(v).startswith("numpy")) == LineRange(11, 11)
    assert lf.find_value("not-there") is None


def test_get_section_mapping():
    requirements = lint_file().get_section("requirements")
    assert isinstance(requirements, LintFileSection)
    assert requirements.line_range == LineRange(9, 17)
    # lines are still counted from the start of the file
    assert requirements.find_line("build", "numpy x.x") == LineRange(11, 11)
    assert requirements.find_line("run") == LineRange(16, 17)
    assert requirements.file_path == "recipe/meta.yaml"


def test_get_section_nested():
    host = lint_file().get_section("outputs[0].requirements")
    assert isinstance(host, LintFileSection)
    assert host.find_line("host", "numpy") == LineRange(23, 23)


def test_get_section_list():
    outputs = lint_file().get_section("outputs")
    assert isinstance(outputs, LintFileList)
    assert [type(output) for output in outputs] == [LintFileSection] * 2
    assert [output.line_range for output in outputs] == [
        LineRange(20, 23),
        LineRange(24, 27),
    ]
    assert outputs[1].find_line("script") == LineRange(25, 27)


def test_get_section_list_of_strings():
    build = lint_file().get_section("requirements.build")
    assert list(build) == ["numpy x.x", "toolchain"]
    assert build.line_range == LineRange(10, 12)
    assert build.find_line("toolchain") == LineRange(12, 12)


def test_get_section_default():
    lf = lint_file()
    assert lf.get_section("extra") is None
    assert lf.get_section("extra", []) == []
    # neither a mapping nor a list
    assert lf.get_section("package.name", "default") == "default"


def test_with_data_keeps_location():
    requirements = lint_file().get_section("requirements")
    replaced = requirements.with_data({"run": ["python"]})
    assert dict(replaced) == {"run": ["python"]}
    assert replaced.line_range == requirements.line_range
    assert replaced.find_line("run") == LineRange(16, 17)


def test_lint_file_list_located_at():
    requirements = lint_file().get_section("requirements")
    run = LintFileList(["python >=3.10"]).located_at(requirements, "run")
    assert run.line_range == LineRange(16, 17)
    assert run.find_line() == LineRange(16, 17)
    assert run.find_line("python >=3.10") == LineRange(17, 17)


def test_lint_file_list_not_located():
    run = LintFileList(["python"])
    assert run.line_range is None
    assert run.find_line("python") is None
    # a plain mapping has no lines to point to
    assert LintFileList(["python"]).located_at({}, "run").line_range is None


def test_span_lines():
    assert span_lines() is None
    assert span_lines(None, None) is None
    assert span_lines(LineRange(5, 6), None, LineRange(2, 3)) == LineRange(2, 6)


def test_lines_in_text():
    text = "one\ntwo\nthree\n"
    assert lines_in_text(text, 0) == LineRange(1, 1)
    assert lines_in_text(text, text.index("two"), text.index("three") + 5) == (
        LineRange(2, 3)
    )


def test_lines_from_indexes():
    assert lines_from_indexes([]) is None
    assert lines_from_indexes([4, 1, 2]) == LineRange(2, 5)
    assert lines_from_indexes([4, 1, 2], base=1) == LineRange(1, 4)
