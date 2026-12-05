"""The ``@tool`` decorator: JSON Schema from pydantic models."""

from __future__ import annotations

import inspect
import re
import typing
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ValidationError

from sluice.core.model import JSON, Level, ToolSpec
from sluice.tools.adapter import ToolArgsInvalid

T = TypeVar("T")

_ADAPTER_METHODS = ("target", "read_version", "execute", "reconcile")


@dataclass(frozen=True, slots=True)
class ToolDef:
    """A registrable tool.

    Attributes:
        name: Tool name.
        level: Read or write.
        description: First docstring line.
        input_schema: JSON Schema of the arguments.
        validate: Returns the normalized arguments or raises ToolArgsInvalid.
        impl: For reads, a callable taking normalized args and returning text.
            For writes, a WriteAdapter (a class until registered as an instance).
    """

    name: str
    level: Level
    description: str
    input_schema: dict[str, JSON]
    validate: Callable[[dict[str, JSON]], dict[str, JSON]]
    impl: object

    @property
    def spec(self) -> ToolSpec:
        """The model-facing description of this tool."""
        return ToolSpec(self.name, self.level, self.description, self.input_schema)


def tool_def(obj: object) -> ToolDef:
    """Return the ToolDef attached by ``@tool`` to a function, class or instance."""
    found = getattr(obj, "__sluice_tool__", None)
    if not isinstance(found, ToolDef):
        raise TypeError(f"{obj!r} is not decorated with @tool")
    return found


def _first_doc_line(obj: Any) -> str:
    doc = inspect.cleandoc(obj.__doc__ or "")
    line = doc.splitlines()[0].strip() if doc else ""
    if not line:
        raise TypeError(f"{obj.__qualname__}: a docstring is required (it is the tool description)")
    return line


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _pydantic_validator(model: type[BaseModel]) -> Callable[[dict[str, JSON]], dict[str, JSON]]:
    # Normalized args use the field aliases, the names the JSON Schema shows the model, so
    # the same dict validates again (the read impl does) and reads back under those names.
    def validate(raw: dict[str, JSON]) -> dict[str, JSON]:
        try:
            normalized = model.model_validate(raw).model_dump(mode="json", by_alias=True)
            return typing.cast("dict[str, JSON]", normalized)
        except ValidationError as exc:
            parts = [
                f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
                for err in exc.errors()
            ]
            raise ToolArgsInvalid("; ".join(parts)) from None

    return validate


def _schema(model: type[BaseModel]) -> dict[str, JSON]:
    return typing.cast("dict[str, JSON]", model.model_json_schema())


def _decorate_function(fn: Callable[..., str], name: str | None) -> ToolDef:
    qual = fn.__qualname__
    description = _first_doc_line(fn)
    params = list(inspect.signature(fn).parameters.values())
    if len(params) != 1:
        raise TypeError(f"{qual}: a read tool has exactly one parameter, found {len(params)}")
    hints = typing.get_type_hints(fn)
    model = hints.get(params[0].name)
    if not (isinstance(model, type) and issubclass(model, BaseModel)):
        raise TypeError(
            f"{qual}: the parameter must be annotated with a pydantic BaseModel subclass"
        )
    if hints.get("return") is not str:
        raise TypeError(f"{qual}: a read tool must return str")
    validate = _pydantic_validator(model)

    def impl(args: dict[str, JSON]) -> str:
        return fn(model.model_validate(args))

    return ToolDef(name or fn.__name__, Level.READ, description, _schema(model), validate, impl)


def _decorate_class(cls: type, name: str | None) -> ToolDef:
    qual = cls.__qualname__
    description = _first_doc_line(cls)
    model = getattr(cls, "Args", None)
    if not (isinstance(model, type) and issubclass(model, BaseModel)):
        raise TypeError(f"{qual}: a write tool needs a class attribute Args (a pydantic BaseModel)")
    for method in _ADAPTER_METHODS:
        if not callable(getattr(cls, method, None)):
            raise TypeError(f"{qual}: a write tool must implement {method}()")
    return ToolDef(
        name or _snake(cls.__name__),
        Level.WRITE,
        description,
        _schema(model),
        _pydantic_validator(model),
        cls,
    )


def tool(*, level: Literal["read", "write"], name: str | None = None) -> Callable[[T], T]:
    """Mark a function (read) or class (write) as a tool.

    Args:
        level: ``"read"`` for functions, ``"write"`` for classes.
        name: Tool name; defaults to the function name or the snake_case class name.

    Returns:
        A decorator that attaches ``__sluice_tool__`` and returns the object unchanged.
    """

    def decorate(obj: T) -> T:
        if level == "read":
            if not inspect.isfunction(obj):
                raise TypeError(f"{obj!r}: level='read' decorates a function")
            definition = _decorate_function(obj, name)
        elif level == "write":
            if not inspect.isclass(obj):
                raise TypeError(f"{obj!r}: level='write' decorates a class")
            definition = _decorate_class(obj, name)
        else:
            raise TypeError(f"level must be 'read' or 'write', got {level!r}")
        obj.__sluice_tool__ = definition  # type: ignore[attr-defined]
        return obj

    return decorate
