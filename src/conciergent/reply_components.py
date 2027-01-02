"""Let each platform narrow the reply model's components, and rebuild the components that contain them.

The reply model is a tree of Pydantic models::

    Carousel ── options, fallback: Card
    Card ── sections: Section ── facts: Fact
         ├─ links: Link
         └─ suggestions: Suggestion

A platform that can carry less than the model allows, such as Telegram's 64-byte button payload,
narrows the component it cannot carry and hands it to ``ReplyComponents``.
Every component that holds the narrowed one, directly or not, is rebuilt to hold it,
so the agent's output schema states the platform's limit and a reply that breaks it goes back to the agent as a retry.
A narrowed component only adds constraints, so it stays a subclass of its base and every renderer still takes it.
"""

import copy
import dataclasses
import functools
import operator
import types
import typing

import pydantic
from pydantic.fields import FieldInfo


@dataclasses.dataclass(frozen=True)
class Narrow:
    """Constraints a platform adds to one field of a component, with a note telling the agent about them.

    The note joins the field's own description, which is what the agent reads in its output schema.
    """

    constraints: tuple[typing.Any, ...]
    note: str

    def __init__(self, *constraints: typing.Any, note: str) -> None:
        object.__setattr__(self, 'constraints', constraints)
        object.__setattr__(self, 'note', note)


def narrowed[Model: pydantic.BaseModel](base: type[Model], **fields: Narrow) -> type[Model]:
    """Return a subclass of ``base`` whose named fields keep everything they had and add the given constraints.

    A field cannot be loosened or retyped this way, so the subclass can stand wherever ``base`` does.
    """
    unknown = fields.keys() - base.model_fields.keys()
    if unknown:
        raise ValueError(f'{base.__name__} has no fields {sorted(unknown)}')
    overrides: dict[str, typing.Any] = {}
    for name, narrow in fields.items():
        field = _copy_field(base.model_fields[name])
        field.description = f'{field.description} {narrow.note}' if field.description else narrow.note
        annotation = (
            typing.Annotated[(field.annotation, *narrow.constraints)] if narrow.constraints else field.annotation
        )
        overrides[name] = (annotation, field)
    return pydantic.create_model(base.__name__, __base__=base, __module__=base.__module__, **overrides)


def utf8_max_bytes(limit: int) -> pydantic.AfterValidator:
    """A constraint capping a string's UTF-8 length, for a platform that counts bytes rather than characters."""

    def check(value: str) -> str:
        size = len(value.encode())
        if size > limit:
            raise ValueError(f'must be at most {limit} bytes in UTF-8, but is {size}, so write it shorter')
        return value

    return pydantic.AfterValidator(check)


class ReplyComponents:
    """The reply model's components one platform uses, the base ones except those it narrowed.

    ``resolve(Card)`` returns the card the platform's agent fills.
    A component is, in order, the platform's narrowed subclass when it gave one, else its base,
    then rebuilt when any of its fields holds a component that resolves to something else.
    Components left as they are come back as the very same class, so a platform that narrows nothing changes nothing.
    """

    def __init__(self, *narrowed_components: type[pydantic.BaseModel]) -> None:
        self._narrowed: dict[type[pydantic.BaseModel], type[pydantic.BaseModel]] = {}
        for component in narrowed_components:
            base = component.__base__
            if base is None or base is pydantic.BaseModel or not issubclass(base, pydantic.BaseModel):
                raise ValueError(f'{component.__qualname__} must subclass the reply component it narrows')
            if base in self._narrowed:
                raise ValueError(f'{base.__name__} is narrowed twice')
            self._narrowed[base] = component
        self._resolved: dict[type[pydantic.BaseModel], type[pydantic.BaseModel]] = {}
        self._resolving: set[type[pydantic.BaseModel]] = set()

    def resolve[Model: pydantic.BaseModel](self, base: type[Model]) -> type[Model]:
        """Return the class this platform uses for the component ``base``, always ``base`` or a subclass of it."""
        if base in self._resolved:
            return typing.cast(type[Model], self._resolved[base])
        if base in self._resolving:
            raise ValueError(f'{base.__name__} contains itself, which reply components cannot')
        self._resolving.add(base)
        try:
            component = self._narrowed.get(base, base)
            swapped: dict[str, typing.Any] = {}
            for name, field in component.model_fields.items():
                annotation = self._substitute(field.annotation)
                if annotation is not field.annotation:
                    swapped[name] = (annotation, _copy_field(field))
            if swapped:
                component = pydantic.create_model(
                    base.__name__, __base__=component, __module__=component.__module__, **swapped
                )
        finally:
            self._resolving.discard(base)
        self._resolved[base] = component
        return typing.cast(type[Model], component)

    def _substitute(self, annotation: typing.Any) -> typing.Any:
        # Walk a field's type, such as list[Card] or Card | None, and swap every component in it for its resolution.
        # The same object comes back when nothing in it changed, which tells resolve to leave the field alone.
        if isinstance(annotation, type) and issubclass(annotation, pydantic.BaseModel):
            return self.resolve(annotation)
        origin = typing.get_origin(annotation)
        if origin is None:
            return annotation
        args = typing.get_args(annotation)
        if origin is typing.Annotated:
            inner = self._substitute(args[0])
            return annotation if inner is args[0] else typing.Annotated[(inner, *args[1:])]
        swapped = tuple(self._substitute(arg) for arg in args)
        if all(new is old for new, old in zip(swapped, args, strict=True)):
            return annotation
        if origin in (types.UnionType, typing.Union):
            return functools.reduce(operator.or_, swapped)
        return origin[*swapped]


# The components as the reply model declares them, for a platform that carries everything.
DEFAULT_REPLY_COMPONENTS = ReplyComponents()


def _copy_field(field: FieldInfo) -> FieldInfo:
    # A field is rebuilt from its own copy, so a description changed here never leaks into the base class.
    copied = copy.copy(field)
    copied.metadata = list(field.metadata)
    return copied
