"""Toggle blocks: optional configuration blocks that switch off cleanly.

A ``ToggleBlock`` (or a ``Toggle[A | B]`` discriminated union of them) can be
disabled by a single override (``block.enabled=false``) even when the composed
configuration still carries settings for the block. Keys declared by the block
(or by any variant in a ``Toggle[...]`` union) are discarded while disabled;
undeclared keys are still refused so typos are caught whether the block is on or
off.

Every disabled form of a toggle dumps to ``{"enabled": False}`` only, so
leftover settings and schema defaults never reach behavioral digests or
``resolved.yaml``. Discarded keys are recorded on the validated instance and
collected by resolution as one warning per block.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import UnionType
from typing import Annotated, Any, Literal, Self, Union, get_args, get_origin

from pydantic import (
    BaseModel,
    Discriminator,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    model_serializer,
    model_validator,
)
from pydantic.fields import FieldInfo

from honbu.core.model import StrictModel

_BOOL_ADAPTER: TypeAdapter[bool] = TypeAdapter(bool)


class ToggleBlock(StrictModel):
    """Strict model base for a block that can be switched off.

    Subclasses inherit ``enabled: bool = True`` (and may override the default to
    ``False``). When disabled:

    * Declared keys other than ``enabled`` are accepted and discarded, and their
      names are recorded in ``_discarded_keys`` for resolution to warn about.
    * Undeclared keys are refused via standard ``extra="forbid"`` validation.
    * Serialization yields ``{"enabled": False}`` only.

    When enabled, serialization delegates to Pydantic's handler via
    ``mode="wrap"``, preserving caller ``exclude`` and ``exclude_none`` options.

    For a field that is required only while enabled, declare it as
    ``X | None = None`` and enforce presence in a ``@model_validator(mode="after")``
    guarded by ``if self.enabled:``.
    """

    enabled: bool = True
    _discarded_keys: tuple[str, ...] = PrivateAttr(default=())

    @model_validator(mode="wrap")
    @classmethod
    def _validate_toggle(
        cls, data: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        if isinstance(data, Mapping):
            if "enabled" in data:
                try:
                    enabled = _BOOL_ADAPTER.validate_python(data["enabled"])
                except ValidationError:
                    return handler(data)
            else:
                enabled = cls.model_fields["enabled"].default
            if enabled is False:
                declared = set(cls.model_fields)
                unknown = {k: v for k, v in data.items() if k not in declared}
                if unknown:
                    return handler({"enabled": False, **unknown})
                discarded = tuple(sorted(str(k) for k in data if k != "enabled"))
                instance = handler({"enabled": False})
                instance._discarded_keys = discarded
                return instance
        return handler(data)

    @model_serializer(mode="wrap")
    def _serialize_toggle(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False}
        return handler(self)


class DisabledToggle(ToggleBlock):
    """The validated form of a disabled :class:`Toggle` variant union."""

    enabled: Literal[False] = False


def _unwrap_annotated(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    metadata: list[Any] = []
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        current = args[0]
        metadata.extend(args[1:])
    return current, tuple(metadata)


def _literal_values(annotation: Any) -> tuple[Any, ...] | None:
    inner, _ = _unwrap_annotated(annotation)
    if get_origin(inner) is Literal:
        return get_args(inner)
    return None


def _detect_discriminator(variants: tuple[type[ToggleBlock], ...]) -> str | None:
    if len(variants) < 2:
        return None
    common = set(variants[0].model_fields)
    for variant in variants[1:]:
        common &= set(variant.model_fields)
    common.discard("enabled")

    candidates: list[str] = []
    for name in sorted(common):
        seen: set[Any] = set()
        disjoint = True
        for variant in variants:
            vals = _literal_values(variant.model_fields[name].annotation)
            if not vals:
                disjoint = False
                break
            if any(v in seen for v in vals):
                disjoint = False
                break
            seen.update(vals)
        if disjoint:
            candidates.append(name)
    return candidates[0] if len(candidates) == 1 else None


def _extract_discriminator_meta(metadata: tuple[Any, ...]) -> Any | None:
    for item in metadata:
        if isinstance(item, Discriminator):
            return item
        if isinstance(item, FieldInfo) and item.discriminator is not None:
            return item
    return None


def _extract_variants(item: Any) -> tuple[tuple[type[ToggleBlock], ...], Any | None]:
    inner, metadata = _unwrap_annotated(item)
    disc_meta = _extract_discriminator_meta(metadata)

    origin = get_origin(inner)
    if origin in (Union, UnionType):
        raw_members = get_args(inner)
    else:
        raw_members = (inner,)

    variants: list[type[ToggleBlock]] = []
    for member in raw_members:
        unwrapped, _ = _unwrap_annotated(member)
        if unwrapped is DisabledToggle:
            continue
        if not (isinstance(unwrapped, type) and issubclass(unwrapped, ToggleBlock)):
            raise TypeError(
                f"Toggle[...] variants must be ToggleBlock subclasses; got {member!r}"
            )
        if unwrapped not in variants:
            variants.append(unwrapped)

    if not variants:
        raise TypeError("Toggle[...] requires at least one ToggleBlock variant")
    return tuple(variants), disc_meta


def _union_type(members: tuple[Any, ...]) -> Any:
    if len(members) == 1:
        return members[0]
    return Union[members]  # noqa: UP007 - dynamic tuple of types


class Toggle:
    """Annotation factory for a toggle whose enabled form is a variant union.

    Example::

        class CosineScheduler(ToggleBlock):
            type: Literal["cosine"] = "cosine"
            warmup_epochs: int = 0

        class StepScheduler(ToggleBlock):
            type: Literal["step"] = "step"
            step_size: int = 10

        class Root(StrictModel):
            scheduler: Toggle[CosineScheduler | StepScheduler] = Field(
                default_factory=DisabledToggle
            )

    When ``enabled`` is false, input keys are checked against the union of all
    variants' declared fields: known keys are discarded and recorded for a
    resolution warning, unknown keys are refused, and the value validates as
    :class:`DisabledToggle`. When enabled, the discriminated variant union
    validates normally.
    """

    def __class_getitem__(cls, item: Any) -> Any:
        variants, disc_meta = _extract_variants(item)

        if len(variants) == 1:
            enabled_target: Any = variants[0]
        else:
            union_variants = _union_type(variants)
            if disc_meta is not None:
                enabled_target = Annotated[union_variants, disc_meta]
            else:
                detected = _detect_discriminator(variants)
                if detected is not None:
                    enabled_target = Annotated[
                        union_variants, Field(discriminator=detected)
                    ]
                else:
                    enabled_target = union_variants

        enabled_adapter: TypeAdapter[Any] = TypeAdapter(enabled_target)
        all_declared = frozenset().union(
            *(variant.model_fields.keys() for variant in variants)
        ) | {"enabled"}

        def _validate_toggle_union(
            value: Any, handler: ValidatorFunctionWrapHandler
        ) -> Any:
            if isinstance(value, Mapping):
                if "enabled" in value:
                    try:
                        enabled = _BOOL_ADAPTER.validate_python(value["enabled"])
                    except ValidationError:
                        return enabled_adapter.validate_python(value)
                    if enabled is False:
                        unknown = {
                            k: v for k, v in value.items() if k not in all_declared
                        }
                        if unknown:
                            return DisabledToggle.model_validate(
                                {"enabled": False, **unknown}
                            )
                        discarded = tuple(
                            sorted(str(k) for k in value if k != "enabled")
                        )
                        inst = DisabledToggle()
                        inst._discarded_keys = discarded
                        return inst
                result = enabled_adapter.validate_python(value)
                if (
                    isinstance(result, ToggleBlock)
                    and not result.enabled
                    and not isinstance(result, DisabledToggle)
                ):
                    inst = DisabledToggle()
                    inst._discarded_keys = result._discarded_keys
                    return inst
                return result
            return handler(value)

        full_union = Union[DisabledToggle, enabled_target]  # noqa: UP007
        return Annotated[full_union, WrapValidator(_validate_toggle_union)]


def collect_toggle_warnings(model: BaseModel) -> tuple[str, ...]:
    """Collect one resolution warning per disabled toggle that discarded keys."""
    warnings: list[str] = []

    def walk(node: Any, prefix: tuple[str, ...]) -> None:
        if isinstance(node, ToggleBlock):
            if not node.enabled:
                if node._discarded_keys:
                    path = ".".join(prefix) or type(node).__name__
                    keys = ", ".join(node._discarded_keys)
                    warnings.append(f"{path} is disabled; ignored: {keys}")
                return
        if isinstance(node, BaseModel):
            for name in type(node).model_fields:
                walk(getattr(node, name), (*prefix, name))
        elif isinstance(node, Mapping):
            for key, value in node.items():
                walk(value, (*prefix, str(key)))
        elif isinstance(node, (list, tuple)):
            for index, value in enumerate(node):
                walk(value, (*prefix, str(index)))

    walk(model, ())
    return tuple(warnings)
