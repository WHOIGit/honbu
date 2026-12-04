"""Field markers and the walkers that act on them.

A marker is a type-level declaration. Marking a field is the *only* thing a
project does to keep it out of behavioral sources or to have it absolutized — no
hashing module is edited, no list is maintained, so a marked field added next year
is excluded by construction.

The walker's one subtlety is container traversal. A marked field inside
``dict[str, Block]`` or ``list[Block]`` sits one container step below its field,
and a walker that forgets that step emits a path which silently matches nothing
during pruning — the field stays in the digest and nothing complains. Container
steps are therefore represented explicitly as :data:`WILDCARD`, and the pruner
expands them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel


class PathMarker:
    """A portable filesystem path.

    Excluded from every behavioral source and absolutized by the resolver: where
    a run happens to live is not part of what it computes.
    """


class DerivedMarker:
    """A value Honbu generates — an identity, an ID, a digest.

    Excluded from behavioral sources, because including it would hash its own
    inputs a second time and make the identity self-referential.
    """


class DirectiveMarker:
    """An authored instruction to the framework, not an input to the work.

    The other exclusions are all about *provenance* — a value Honbu generated, a
    path, a template. This one is about **audience**. The field is authored by hand
    and stays in the persisted configuration where it is useful provenance; it is
    simply not something the run reads. A sweep block is the case in point: it
    describes how a set of runs is generated, and every run it generates would
    compute exactly the same thing without it.

    Excluding it structurally is what lets a sweep child's digest equal that of the
    same configuration invoked by hand. Preparation strips the block from each
    child, so a hand-run configuration carries one where a child does not; if either
    digest read it the two would differ, and "a child is indistinguishable from a
    hand-run configuration" would fail silently — both runs succeed, and only the
    identities disagree.

    Leaving that to hash include sets would make the guarantee a convention. It
    holds today only because ``include`` is mandatory and no project has yet named
    the block; the first broad include set would break it with nothing to catch the
    break.
    """


class ContentDigestMarker:
    """A reference to a file whose *bytes*, not its location, are the identity.

    For a field naming model weights or another input artifact: when the value
    names an existing local file, every digest source carries the file's SHA-256
    in place of the path string, so the same checkpoint at two locations (another
    checkout, another machine, a copied run) yields one digest, and two different
    files at the same path never share one. A value that is not a local file — a
    remote URI, a hub asset name, an unfilled reference — is hashed verbatim.

    The configuration itself keeps the path; only digest sources substitute it.
    Reading the file is deterministic, so digests that carry the marker stay
    computable during resolution.
    """


class ResolvedOnlyMarker:
    """May be absent from authored configuration; the resolver populates it."""


class TemplatedMarker:
    """This field's own value is a template, rendered in place by the resolver.

    Distinct from an output block's ``dir_template``/``dir`` pair, which is two
    fields because authoring a literal directory is a real alternative. Here there
    is one field and the template *is* the authored form — ``run_id`` is
    ``"{:coolname}"`` in the file and ``"eager-goldfish"`` after resolution.

    Rendering happens before any output path renders, so a run directory may
    reference the value. Such a field is excluded from digests: the authored
    template and the rendered value would otherwise disagree about what the run
    was, and which one a digest saw would depend on phase ordering.
    """


class IdentityMarker:
    """Record this field's value in the run manifest's identities.

    Purely a recording declaration, orthogonal to where the value came from. Not
    every hash warrants an identity, and not every identity derives from a hash —
    a fresh per-invocation ``run_id`` derives from nothing — so the framework
    cannot infer the set and does not try.
    """


class FromHash:
    """This field receives a named hash's digest during resolution.

    Parameterized, unlike the other markers, so one instance exists per use. It
    lives on the field rather than in a side table of dotted paths for three
    reasons: there is no path to mistype, the walkers below already find marked
    fields through containers, and a project subclass that adds one is picked up
    without a further declaration.

    The digest is what lands here. A human-readable form is a template concern —
    ``{runtime.config_hash:coolname}`` — so a separate id field is usually
    redundant and earns its place only when the id is a domain value used outside
    templates.
    """

    __slots__ = ("hash_name",)

    def __init__(self, hash_name: str) -> None:
        self.hash_name = hash_name

    def __repr__(self) -> str:  # pragma: no cover - diagnostics
        return f"FromHash({self.hash_name!r})"


PORTABLE_PATH = PathMarker()
DERIVED = DerivedMarker()
DIRECTIVE = DirectiveMarker()
RESOLVED_ONLY = ResolvedOnlyMarker()
CONTENT_DIGEST = ContentDigestMarker()
TEMPLATED = TemplatedMarker()
IDENTITY = IdentityMarker()

PortablePath = Annotated[Path, PORTABLE_PATH]
ResolvedString = Annotated[str | None, DERIVED, RESOLVED_ONLY]
ResolvedPath = Annotated[Path | None, PORTABLE_PATH, DERIVED, RESOLVED_ONLY]
#: A template rendered in place. Derived, so the template never reaches a digest.
TemplatedString = Annotated[str, DERIVED, TEMPLATED]
#: A template rendered in place and recorded in the manifest as a run identity.
TemplatedIdentity = Annotated[str, DERIVED, TEMPLATED, IDENTITY]

#: One container step — a mapping value or a sequence element.
WILDCARD = "*"

FieldPath = tuple[str, ...]

_EXCLUDED_FROM_SOURCES = (PathMarker, DerivedMarker, DirectiveMarker, TemplatedMarker)


def _unwrap(annotation: Any) -> Any:
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    return annotation


def _has_marker(annotation: Any, marker_type: type) -> bool:
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        if any(isinstance(marker, marker_type) for marker in args[1:]):
            return True
        return _has_marker(args[0], marker_type)
    return any(_has_marker(arg, marker_type) for arg in get_args(annotation))


def _contains_type(annotation: Any, target: type) -> bool:
    annotation = _unwrap(annotation)
    if annotation is target:
        return True
    return any(_contains_type(arg, target) for arg in get_args(annotation))


def _descend(annotation: Any) -> list[tuple[FieldPath, type[BaseModel]]]:
    """Models reachable from ``annotation``, with the path steps to reach them.

    A mapping value or sequence element sits one container step below the field,
    so it contributes a WILDCARD. A union contributes no step.
    """
    annotation = _unwrap(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [((), annotation)]
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (dict, Mapping) and len(args) == 2:
        return [((WILDCARD, *steps), model) for steps, model in _descend(args[1])]
    if origin in (list, tuple, set, frozenset, Sequence):
        return [
            ((WILDCARD, *steps), model)
            for arg in args
            if arg is not Ellipsis
            for steps, model in _descend(arg)
        ]
    if origin in (Union, UnionType):
        return [
            pair
            for arg in args
            if arg is not type(None)
            for pair in _descend(arg)
        ]
    return []


def traversable_submodel(annotation: Any) -> type[BaseModel] | None:
    """The one submodel reachable from ``annotation`` without a container step.

    Used to validate declared dotted paths. Returns None for a container or an
    ambiguous union, so a declaration must name the container field itself rather
    than reaching inside it — anything finer belongs in a project-built source.
    """
    direct = [model for steps, model in _descend(annotation) if not steps]
    return direct[0] if len(direct) == 1 else None


def _direct_models(annotation: Any) -> tuple[type[BaseModel], ...]:
    """Unique direct BaseModel subclasses reachable from ``annotation`` without a container step."""
    return tuple(dict.fromkeys(model for steps, model in _descend(annotation) if not steps))


def container_element_models(annotation: Any) -> tuple[tuple[type[BaseModel], ...], str]:
    """The model(s) a container's entries may be, and whether it is keyed or indexed.

    Returns ``((), "")`` when the annotation is not a container of models.
    Supports union-of-models element types such as ``list[StepA | StepB]`` or
    ``dict[str, HeadA | HeadB]``, unwrapping ``Optional``, unions, and ``Annotated``.
    """
    annotation = _unwrap(annotation)
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (Union, UnionType):
        for arg in args:
            if arg is type(None):
                continue
            models, kind = container_element_models(arg)
            if models:
                return models, kind
        return (), ""
    if origin in (dict, Mapping) and len(args) == 2:
        models = _direct_models(args[1])
        return (models, "key") if models else ((), "")
    if origin in (list, tuple, Sequence):
        collected: list[type[BaseModel]] = []
        for arg in args:
            if arg is Ellipsis:
                continue
            collected.extend(_direct_models(arg))
        models = tuple(dict.fromkeys(collected))
        return (models, "index") if models else ((), "")
    return (), ""


def container_element_model(annotation: Any) -> tuple[type[BaseModel] | None, str]:
    """The single model a container's entries are, and whether it is keyed or indexed.

    Returns ``(None, "")`` when the annotation is not a single-model container.
    The kind matters to the caller, not here: a mapping step consumes a *key* the
    configuration chose, a sequence step consumes an *index*, and the two are
    checked against composed data differently.
    """
    models, kind = container_element_models(annotation)
    if len(models) == 1:
        return models[0], kind
    return None, ""


def _literal_values(annotation: Any) -> tuple[Any, ...] | None:
    """Allowed values if ``annotation`` is a ``Literal[...]``, else None."""
    annotation = _unwrap(annotation)
    if get_origin(annotation) is Literal:
        return get_args(annotation)
    return None


def _matches_literal(value: Any, allowed: tuple[Any, ...]) -> bool:
    return any(
        (type(value) is bool) == (type(option) is bool) and value == option
        for option in allowed
    )


def _arm_matches_data(arm: type[BaseModel], child_node: Any) -> bool:
    """Whether a union arm's ``Literal[...]`` discriminators agree with ``child_node``."""
    if not isinstance(child_node, Mapping):
        return True
    for field_name, field_info in arm.model_fields.items():
        if field_name not in child_node:
            continue
        allowed = _literal_values(field_info.annotation)
        if allowed is not None and not _matches_literal(child_node[field_name], allowed):
            return False
    return True


@dataclass(frozen=True)
class PathProblem:
    """Why a dotted path is not addressable. ``segment`` names the offending step."""

    path: str
    segment: str
    kind: str  # "unknown_field" | "not_traversable" | "missing_key" | "bad_index"
    message: str


def check_field_path(
    model_cls: type[BaseModel],
    dotted: str,
    *,
    data: Mapping[str, Any] | None = None,
    traverse_containers: bool = False,
) -> PathProblem | None:
    """Whether ``dotted`` addresses a real field. Returns None when it does.

    Two checks in one traversal, because they are not separable: the *data* check
    only applies at container steps, and only the schema walk knows which segments
    those are.

    The schema check alone is not enough wherever a container is involved. A
    ``dict[str, Head]`` admits any key, so ``model.heads.speces.network.dropout``
    passes it and would go on to fabricate a head named ``speces`` — surfacing much
    later as a per-child validation failure, which is the wrong error in the wrong
    place. Supplying ``data`` (the composed configuration) catches it here.

    The data check alone is not enough either: a leaf may be schema-defaulted and
    legitimately absent from the composed tree, so presence is required *only* at
    container steps, never at ordinary fields.

    ``traverse_containers`` is False for declarations that must name a whole
    container — a hash's include set, a command's write scope — and True for sweep
    axes, which legitimately address one entry of a mapping the configuration keyed.
    """
    segments = parse_dotted(dotted, allow_index=traverse_containers)
    current: type[BaseModel] | None = model_cls
    node: Any = data
    index = 0

    while index < len(segments):
        segment = segments[index]
        if current is None:
            return PathProblem(
                dotted, segment, "not_traversable",
                f"{dotted!r}: cannot traverse into {segment!r}",
            )
        info = getattr(current, "model_fields", {}).get(segment)
        if info is None:
            return PathProblem(
                dotted, segment, "unknown_field",
                f"{dotted!r}: {current.__name__} has no field {segment!r}",
            )
        if node is not None:
            node = node.get(segment) if isinstance(node, Mapping) else None
        if index == len(segments) - 1:
            return None

        elem_models, kind = container_element_models(info.annotation)
        if not elem_models:
            direct = _direct_models(info.annotation)
            if len(direct) == 1:
                current = direct[0]
                index += 1
                continue
            if len(direct) > 1 and traverse_containers:
                child_data = node if (data is not None and isinstance(node, Mapping)) else None
                return _check_union_arms(
                    dotted,
                    direct,
                    ".".join(segments[index + 1 :]),
                    child_data,
                    mismatch=(segment, f"{segment!r} does not match any of"),
                )
            current = None
            index += 1
            continue

        if not traverse_containers:
            return PathProblem(
                dotted, segment, "not_traversable",
                f"{dotted!r}: {segment!r} is a container; name the container itself",
            )

        index += 1
        entry = segments[index]
        if data is not None:
            problem = _check_entry(dotted, segment, entry, kind, node)
            if problem is not None:
                return problem
            node = node[int(entry)] if kind == "index" else node[entry]
        if index == len(segments) - 1:
            return None
        if len(elem_models) == 1:
            current = elem_models[0]
            index += 1
            continue

        child_data = node if (data is not None and isinstance(node, Mapping)) else None
        return _check_union_arms(
            dotted,
            elem_models,
            ".".join(segments[index + 1 :]),
            child_data,
            mismatch=(entry, f"entry {entry!r} of {segment!r} does not match any of"),
        )

    return None


def _check_union_arms(
    dotted: str,
    arms: Sequence[type[BaseModel]],
    remaining: str,
    child_data: Any,
    *,
    mismatch: tuple[str, str],
) -> PathProblem | None:
    """Check ``remaining`` against every union arm ``child_data`` could be.

    A path through a union (a container of mixed entries, or a ``Toggle[A | B]``)
    is valid when *some* arm whose ``Literal`` discriminators agree with the data
    declares it. The most specific problem is reported otherwise.
    """
    matching = tuple(arm for arm in arms if _arm_matches_data(arm, child_data))
    if not matching:
        names = ", ".join(arm.__name__ for arm in arms)
        segment, lead = mismatch
        return PathProblem(dotted, segment, "unknown_field", f"{dotted!r}: {lead} {names}")
    problems: list[PathProblem] = []
    for arm in matching:
        problem = check_field_path(arm, remaining, data=child_data, traverse_containers=True)
        if problem is None:
            return None
        problems.append(problem)
    chosen = problems[0] if len(matching) == 1 else next(
        (p for p in problems if p.kind != "unknown_field"), None
    )
    if chosen is not None:
        suffix = chosen.message.removeprefix(f"{remaining!r}: ")
        return PathProblem(dotted, chosen.segment, chosen.kind, f"{dotted!r}: {suffix}")
    names = ", ".join(arm.__name__ for arm in matching)
    first = problems[0]
    return PathProblem(
        dotted, first.segment, "unknown_field",
        f"{dotted!r}: none of {names} has field {first.segment!r}",
    )


def _check_entry(
    dotted: str, container: str, entry: str, kind: str, node: Any
) -> PathProblem | None:
    """Confirm a concrete container entry exists in the composed configuration."""
    if kind == "index":
        if not entry.lstrip("-").isdigit():
            return PathProblem(
                dotted, entry, "bad_index",
                f"{dotted!r}: {container!r} is a sequence, so {entry!r} must be an index",
            )
        if not isinstance(node, (list, tuple)) or not -len(node) <= int(entry) < len(node):
            available = len(node) if isinstance(node, (list, tuple)) else 0
            return PathProblem(
                dotted, entry, "missing_key",
                f"{dotted!r}: {container!r} has {available} entries, so index "
                f"{entry} is out of range",
            )
        return None
    if not isinstance(node, Mapping) or entry not in node:
        available = ", ".join(sorted(map(str, node))) if isinstance(node, Mapping) else ""
        return PathProblem(
            dotted, entry, "missing_key",
            f"{dotted!r}: {container!r} has no entry {entry!r}"
            + (f"; it has: {available}" if available else ""),
        )
    return None


def _walk(
    model_cls: type[BaseModel],
    predicate: Callable[[Any, Any], bool],
    prefix: FieldPath,
    chain: frozenset[type],
) -> Iterator[FieldPath]:
    if model_cls in chain:  # a recursive schema; stop rather than hang
        return
    deeper = chain | {model_cls}
    for name, field in model_cls.model_fields.items():
        here = (*prefix, name)
        if predicate(field, field.annotation):
            yield here  # the whole subtree is marked; do not descend into it
            continue
        for steps, submodel in _descend(field.annotation):
            yield from _walk(submodel, predicate, (*here, *steps), deeper)


@lru_cache(maxsize=None)
def marked_field_paths(model_cls: type[BaseModel], marker_type: type) -> tuple[FieldPath, ...]:
    """Every field carrying ``marker_type``, by dotted path with container steps.

    Memoized: schemas are static after import, and sweeps re-resolve per child.
    """

    def carries(field: Any, annotation: Any) -> bool:
        return any(isinstance(m, marker_type) for m in field.metadata) or _has_marker(
            annotation, marker_type
        )

    return tuple(_walk(model_cls, carries, (), frozenset()))


def _marker_of(field: Any, annotation: Any, marker_type: type) -> Any | None:
    """The marker instance on a field, wherever it was attached."""
    for marker in field.metadata:
        if isinstance(marker, marker_type):
            return marker
    stack = [annotation]
    while stack:
        current = stack.pop()
        if get_origin(current) is Annotated:
            args = get_args(current)
            for marker in args[1:]:
                if isinstance(marker, marker_type):
                    return marker
            stack.append(args[0])
        else:
            stack.extend(get_args(current))
    return None


def field_marker(info: Any, marker_type: type) -> Any | None:
    """The marker of a given type on one field, or None.

    A field may carry a marker two ways — in the annotation
    (``Annotated[X, DERIVED]``) or in the field's own metadata — and which one a
    project used is not something a caller should have to know. Asking about a
    single declared field, rather than walking a whole model for every field
    carrying a marker, is what :func:`marked_field_paths` does not do.
    """
    return _marker_of(info, info.annotation, marker_type)


def _walk_marked(
    model_cls: type[BaseModel],
    marker_type: type,
    prefix: FieldPath,
    chain: frozenset[type],
) -> Iterator[tuple[FieldPath, Any]]:
    if model_cls in chain:
        return
    deeper = chain | {model_cls}
    for name, field in model_cls.model_fields.items():
        here = (*prefix, name)
        marker = _marker_of(field, field.annotation, marker_type)
        if marker is not None:
            yield here, marker
            continue
        for steps, submodel in _descend(field.annotation):
            yield from _walk_marked(submodel, marker_type, (*here, *steps), deeper)


@lru_cache(maxsize=None)
def identity_bindings(model_cls: type[BaseModel]) -> tuple[tuple[FieldPath, str], ...]:
    """Every field declaring a hash it receives, as (path, hash name).

    The resolver's phase 4 is a loop over this. Memoized like the other walks,
    since schemas are static after import and sweeps re-resolve per child.
    """
    return tuple(
        (path, marker.hash_name)
        for path, marker in _walk_marked(model_cls, FromHash, (), frozenset())
    )


@lru_cache(maxsize=None)
def identity_field_names(model_cls: type[BaseModel]) -> tuple[tuple[str, FieldPath], ...]:
    """Identity fields as (recorded name, path), refusing duplicate leaf names.

    Recorded under the leaf name rather than the dotted path, because the manifest
    is the file people grep. Two identity fields sharing a leaf are refused so the
    keys stay unambiguous — two fields both called ``run_id`` in different blocks
    is confusing on its own terms.
    """
    found: list[tuple[str, FieldPath]] = []
    seen: dict[str, FieldPath] = {}
    for path, _ in _walk_marked(model_cls, IdentityMarker, (), frozenset()):
        leaf = path[-1]
        if leaf in seen:
            raise ValueError(
                f"{model_cls.__name__}: identity fields {dotted(seen[leaf])!r} and "
                f"{dotted(path)!r} share the name {leaf!r}; rename one"
            )
        seen[leaf] = path
        found.append((leaf, path))
    return tuple(found)


def is_resolved_only(model_cls: type[BaseModel], path: FieldPath) -> bool:
    """Whether ``path`` carries the resolved-only marker.

    Assigning an *authored* field during resolution would let the recorded digest
    describe a configuration that never ran, so identity fields are checked against
    this at construction rather than trusted.
    """
    current: Any = model_cls
    for index, segment in enumerate(path):
        if segment == WILDCARD:
            return False
        fields = getattr(current, "model_fields", None)
        if not fields or segment not in fields:
            return False
        field = fields[segment]
        if index == len(path) - 1:
            return _marker_of(field, field.annotation, ResolvedOnlyMarker) is not None
        current = traversable_submodel(field.annotation)
        if current is None:
            return False
    return False


@lru_cache(maxsize=None)
def excluded_source_paths(model_cls: type[BaseModel]) -> tuple[FieldPath, ...]:
    """Paths never permitted in a behavioral source: portable paths and derived ids."""
    return tuple(
        path for marker in _EXCLUDED_FROM_SOURCES for path in marked_field_paths(model_cls, marker)
    )


@lru_cache(maxsize=None)
def unmarked_path_fields(model_cls: type[BaseModel]) -> tuple[FieldPath, ...]:
    """Path-typed fields missing the portable-path marker.

    A guard, meant to be asserted empty in a project's test suite: without it a
    newly added path field enters behavioral sources silently. Note it only has
    teeth once paths are typed as ``Path``; a path held in a bare ``str`` is
    invisible here.
    """

    def offending(field: Any, annotation: Any) -> bool:
        return _contains_type(annotation, Path) and not (
            any(isinstance(m, PathMarker) for m in field.metadata)
            or _has_marker(annotation, PathMarker)
        )

    return tuple(_walk(model_cls, offending, (), frozenset()))


def prune_path(node: Any, path: FieldPath) -> None:
    """Remove ``path`` from a dumped tree in place, expanding WILDCARD steps."""
    if not path:
        return
    head, rest = path[0], path[1:]
    if head == WILDCARD:
        if isinstance(node, Mapping):
            children: Any = node.values()
        elif isinstance(node, list):
            children = node
        else:
            return
        for child in children:
            prune_path(child, rest)
        return
    if not isinstance(node, dict) or head not in node:
        return
    if rest:
        prune_path(node[head], rest)
    else:
        node.pop(head)


def dotted(path: FieldPath) -> str:
    return ".".join(path)


_IDENTIFIER_SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


_INDEX_SEGMENT = re.compile(r"-?[0-9]+$")


def parse_dotted(value: str, *, allow_index: bool = False) -> FieldPath:
    """Parse a declared dotted path, rejecting anything that is not field names.

    ``allow_index`` additionally permits a purely numeric segment, for paths that
    address a sequence entry. Off by default: a hash's include set and a command's
    scope are pruned and traversed by field name, and a numeric segment there would
    silently match nothing.
    """
    segments = tuple(value.split("."))
    for segment in segments:
        if _IDENTIFIER_SEGMENT.match(segment):
            continue
        if allow_index and _INDEX_SEGMENT.match(segment):
            continue
        raise ValueError(f"{value!r} is not a dotted field path")
    return segments
