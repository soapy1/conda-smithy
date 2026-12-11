"""
Collection of linter messages.

If you want to add a lint or a hint, this is where you define the
text, its identifier and the necessary variables.
"""

from dataclasses import MISSING, asdict, dataclass, field, fields
from functools import partial
from inspect import cleandoc
from string import Template
from typing import ClassVar, Literal, NamedTuple, Self


class LineRange(NamedTuple):
    """An inclusive, 1-based range of lines in a linted file."""

    start: int
    end: int

    def __str__(self) -> str:
        if self.start == self.end:
            return f"L{self.start}"
        return f"L{self.start}-L{self.end}"


class _ClassOrInstanceMethod:
    """
    Like `classmethod`, but also passes the instance (or `None` when accessed
    through the class) as the second argument.
    """

    def __init__(self, func):
        self.func = func
        self.__doc__ = func.__doc__

    def __get__(self, instance, owner=None):
        return partial(self.func, owner or type(instance), instance)


@dataclass(kw_only=True)
class LinterMessage:
    """
    A (templated) message with an identifier.

    Create a dataclass(kw_only=True) subclass of this class to create your
    own message. The name of the subclass MUST be sufficiently informative
    and UNIQUE across all the messages in the `.messages` subpackage. It will
    be used as a way to refer to the message in settings like "ignore this hint type".
    You MUST always provide `identifier`, `message`, `kind`, and `added_in`.
    Refer to their attribute docstrings for more details.

    Please also provide an `examples` classmethod if the message contains variables.

    The subclass docstring itself should contain longer-form details that will be used
    to auto-generate documentation pages. This docstring should explain:

    - What's wrong
    - Why that's a problem
    - How to fix it (with examples)
    """

    #: Shorthand to identify a given error, using two parts: category-number; e.g. E-100
    #: The category MUST conform to the regex [A-Z]+. The number MUST be a positive integer
    #: part of the category series starting at 000, and leaving no gaps in the sequence.
    #: The resulting identifier MUST be UNIQUE across all the messages
    #: in the `.messages` subpackage.
    identifier: ClassVar[str]
    #: The message that will be rendered when converted to string. It can be a static string,
    #  or a dynamic one supported by instance attributes refered to with the `${...}` syntax.
    # Subclass with a property if dynamic behavior is required.
    message: ClassVar[str]
    #: Whether the problem is a lint (error) or a hint (warning)
    kind: ClassVar[Literal["lint", "hint"]]
    #: conda-smithy version where the message introduced
    added_in: ClassVar[str] = "<3.56"
    #: conda-smithy version where the message was deprecated
    deprecated_in: ClassVar[str] = ""

    #: Lines of the linted file where the problem was found (1-based, inclusive), if
    #: known. For problems with a whole section, this spans the whole section. An `int`
    #: is accepted for a single line. Not part of the rendered message; see
    #: `with_line_no()` for a prefixed version.
    line_no: LineRange | None = field(default=None, compare=False)

    def __setattr__(self, name, value) -> None:
        # normalize `line_no` both in `__init__` and on later assignment
        if name == "line_no":
            value = self._as_line_range(value)
        super().__setattr__(name, value)

    @staticmethod
    def _as_line_range(value: "LineRange | tuple[int, int] | int | None"):
        if value is None or isinstance(value, LineRange):
            return value
        if isinstance(value, int):
            return LineRange(value, value)
        start, end = value
        return LineRange(start, end)

    @classmethod
    def examples(cls) -> list[Self]:
        """
        Provides one or more example instances of the error message. Used in documentation.
        Define at least one if `message` needs to be rendered with additional attributes.
        Not needed for static `message` strings.
        """
        return []

    @_ClassOrInstanceMethod
    def dump(
        cls, instance: Self | None = None  # noqa: N805 (bound like a classmethod)
    ) -> dict[str, str | list[str] | None]:
        """
        Generates a dictionary of information to make it easy to dump as JSON.

        Called on the class, it returns static information about the message.
        Called on an instance, it also includes `line_no`: the `[start, end]` lines
        (1-based, inclusive) where that message was found, or `None` if unknown.
        """
        default_path = next(
            (
                f.default
                for f in fields(cls)
                if f.name == "path" and f.default != MISSING
            ),
            "",
        )
        dumped = {
            "name": cls.__name__,
            "identifier": cls.identifier,
            "category": cls.category(),
            "kind": cls.kind,
            "added_in": cls.added_in,
            "deprecated_in": cls.deprecated_in,
            "documentation": cls.documentation(),
            "message": cls.message if isinstance(cls.message, str) else "(dynamic)",
            "examples": [str(example) for example in cls.examples()],
            "path": default_path,
        }
        if instance is not None:
            line_no = instance.line_no
            dumped["line_no"] = list(line_no) if line_no is not None else None
        return dumped

    @classmethod
    def category(cls) -> str:
        """
        Category identifier for this message (e.g. `R` or `CF`).
        """
        return cls.identifier.split("-")[0]

    @classmethod
    def documentation(cls) -> str:
        """
        Returns the docstring text, with rendered variables if any.
        """
        docstring = cleandoc(cls.__doc__)
        if variables := cls._documentation_variables():
            return Template(docstring).safe_substitute(variables)
        return docstring

    @classmethod
    def _documentation_variables(cls) -> dict[str, str]:
        """
        Returns the necessary attributes to render `${...}` variables
        in the docstring, if any.

        Subclass to provide dynamic fields.
        """
        return {}

    def _render(self) -> str:
        """
        Formats the `.message` text by using the dataclass attributes.

        Uses `string.Template.safe_substitute`, so `$name` and `${name}` are
        replacement fields. Curly braces are never interpreted and need no
        escaping. Unrecognised ``$name`` tokens are left as-is by
        ``safe_substitute``, so a bare ``$`` only needs to be written as ``$$``
        when it is immediately followed by a valid identifier that is also a
        key in ``_render_attributes()`` and must not be substituted.
        """
        message = cleandoc(self.message)
        if variables := self._render_attributes():
            return Template(message).safe_substitute(variables)
        return message

    def _render_attributes(self) -> dict[str, str]:
        """
        Returns attributes rendered as strings. Subclass if necessary.
        """
        return asdict(self)

    def __str__(self) -> str:
        return self._render()

    def with_line_no(self) -> str:
        """
        The rendered message, prefixed with `L<line>: ` or `L<start>-L<end>: `
        when the lines are known.
        """
        if self.line_no is None:
            return str(self)
        return f"{self.line_no}: {self}"

    # convenience alias; FIXME: remove once we bump major
    # FIXME: Remove usage from append_if_absent too!
    as_string = __str__

    def append_if_absent(
        self,
        iterable: list,
        test: Literal["isinstance", "str"] = "str",
        as_string: bool = True,
    ) -> None:
        """
        Appends itself to a list if there are no other instances of the message yet.

        The `test` keyword argument offers two modes, passed as strings:

        - `"isinstance"` will only result in an appended item if there are no other
          instances of this class in the list (potentially with other arguments).
        - `"str"` will only result in an appended item if there are no other items
          in the list that match in string representation.

        If `as_string` is True, the appended `LinterMessage` is converted to
        a string (the default).
        """
        if test == "isinstance":
            test = lambda a, b: isinstance(a, b.__class__)
        elif test == "str":
            test = lambda a, b: str(a) == str(b)
        else:
            raise ValueError("`test` must be either 'isinstance' or 'str'")

        if any(test(item, self) for item in iterable):
            return
        # FIXME: Remove this once we remove as_string
        iterable.append(self.as_string() if as_string else self)
