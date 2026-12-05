"""The resolver: a composed dict in, a pure :class:`Resolution` out.

Eight phases in a fixed order Honbu owns (D11). The order is the documentation —
printable, with one answer to "what happened when", which matters because the
resolved configuration is an artifact someone reads at 2am asking why a digest
moved. A dependency graph would turn a wrong declaration into a wrong order with
no error; a lazy pull model would give no linear narrative at all.

    1 validate composed -> RootConfig
    2 resolve input paths to absolute
    3 compute config-only hashes for the active command
    4 assign digests into their declared fields
    5 render template-valued fields
    6 render the command's target template
    7 resolve the target's output leaves
    8 revalidate

It holds for every case in the sibling projects, including the one that nearly
breaks it: identities derived from identities. Every id derives from a *hash*,
never from another id, so splitting 3 from 4 leaves phase 4 order-free internally.
Phases 2 and 3 are independent because paths never enter a digest — if they did,
absolutizing one would make digests machine-dependent.

Nothing here writes. Write methods live on the run object the lifecycle builds
around a Resolution once its target is prepared, which is also what makes read-only
inspection honest: it gets a Resolution, and no write is in reach.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from honbu.errors import DeclarationError, RefusalError
from honbu.flow.commands import CommandSpec
from honbu.flow.compose import (
    SWEEP_BLOCK,
    disabled_sweep_paths,
    refuse_active_sweep_block,
    sweep_is_disabled,
)
from honbu.flow.project import ProjectSpec
from honbu.core.blocks import OutputBlock, OutputLeaf, output_block_fields
from honbu.core.hashes import HashEntry, HashRegistry
from honbu.core.markers import (
    WILDCARD,
    PathMarker,
    ResolvedOnlyMarker,
    TemplatedMarker,
    identity_bindings,
    identity_field_names,
    marked_field_paths,
    prune_path,
)
from honbu.core.paths import is_absolute_uri, is_cwd_relative, path_length_refusal
from honbu.core.toggle import ToggleBlock, collect_toggle_warnings
from honbu.core.templates import (
    TemplateContext,
    TemplateRegistry,
    render_template,
    template_value_paths,
)


@dataclass(frozen=True)
class Resolution:
    """One resolved configuration, in both views, plus what resolution learned.

    ``config`` has every output path joined and absolute — it is what work reads,
    and the obvious name is deliberately the usable one. ``portable`` is what gets
    persisted: bare-relative output paths stay relative so a runs tree survives
    being moved. The two are the same configuration, and their digests are equal,
    because paths never enter a digest.
    """

    config: BaseModel
    portable: BaseModel
    command: CommandSpec
    context: TemplateContext
    hashes: Mapping[str, HashEntry] = field(default_factory=dict)
    deferred: tuple[str, ...] = ()
    target: Path | None = None
    warnings: tuple[str, ...] = ()

    @property
    def digests(self) -> dict[str, str]:
        """Every computed hash by entry id. Not identities — see :meth:`identities`."""
        return {name: entry.value for name, entry in self.hashes.items()}

    @property
    def identities(self) -> dict[str, Any]:
        """Values of the fields declared as run identities.

        Deliberately not the hash digests, which an earlier draft conflated with
        this. Not every hash warrants an identity, and not every identity derives
        from a hash — a fresh ``run_id`` derives from nothing — so the set comes
        from declarations rather than from what happened to be computed.
        """
        out: dict[str, Any] = {}
        for name, path in identity_field_names(type(self.portable)):
            if WILDCARD in path:
                continue
            value: Any = self.portable
            for segment in path:
                value = getattr(value, segment, None)
                if value is None:
                    break
            if value is not None:
                out[name] = value
        return out


# --------------------------------------------------------------------------- #
# path helpers
# --------------------------------------------------------------------------- #


def strip_resolved_only(
    composed: Mapping[str, Any], root_type: type[BaseModel]
) -> dict[str, Any]:
    """Drop every resolved-only field from a composed tree.

    This is what separates the two ways of reusing a prior run's configuration.
    Replaying it keeps everything, so its literal output directory wins and the
    invocation lands in that same run. *Continuing* from it must not: the child is a
    new run with its own identity, and inheriting the parent's directory, run id and
    digests would put two configurations' artifacts in one place with no honest
    configuration identity for either.

    So continuing strips the run-specific values and re-resolves, which is the
    resolved-only marker finally doing the job it was declared for.
    """
    from copy import deepcopy

    stripped = deepcopy(dict(composed))
    for path in marked_field_paths(root_type, ResolvedOnlyMarker):
        prune_path(stripped, path)
    return stripped


def _authored(composed: Mapping[str, Any], dotted: str) -> bool:
    """Whether the composed configuration supplied this path at all.

    The both-set refusal has to ask this rather than looking at the validated
    model, because a schema default legitimately provides ``dir_template`` while
    the caller pins ``dir``. Only *authoring* both is ambiguous.
    """
    current: Any = composed
    for segment in dotted.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return False
        current = current[segment]
    return current is not None


def _authored_value(composed: Mapping[str, Any], dotted: str) -> Any:
    current: Any = composed
    for segment in dotted.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return None
        current = current[segment]
    return current


def anchor(value: Path, *, base: Path) -> Path:
    """Join a stored output path to its anchor. Absolute values pass through."""
    if value.is_absolute() or is_absolute_uri(str(value)):
        return value
    return base / value


def _iter_leaves(block: OutputBlock) -> list[tuple[str, OutputLeaf]]:
    return [
        (name, value)
        for name, value in vars(block).items()
        if isinstance(value, OutputLeaf)
    ]


def _get(model: BaseModel, dotted: str) -> Any:
    current: Any = model
    for segment in dotted.split("."):
        current = getattr(current, segment)
    return current


def _set(model: BaseModel, dotted: str, value: Any) -> None:
    segments = dotted.split(".")
    current: Any = model
    for segment in segments[:-1]:
        current = getattr(current, segment)
    setattr(current, segments[-1], value)


def _set_path(model: BaseModel, path: Sequence[str], value: Any) -> None:
    current: Any = model
    for segment in path[:-1]:
        if segment == "*":  # a container step; identity fields inside one are
            return  # addressed by the project, not assigned here
        current = getattr(current, segment)
    setattr(current, path[-1], value)


# --------------------------------------------------------------------------- #
# the phases
# --------------------------------------------------------------------------- #


def field_values_at(
    node: Any, path: Sequence[str], prefix: tuple[str, ...] = ()
) -> list[tuple[str, Any]]:
    """Return non-null (dotted_path, value) entries matching ``path``."""
    if not path:
        return []
    head, *rest = path
    found: list[tuple[str, Any]] = []
    if head == WILDCARD:
        if isinstance(node, Mapping):
            for key, child in node.items():
                found.extend(field_values_at(child, rest, (*prefix, str(key))))
        elif isinstance(node, (list, tuple)):
            for index, child in enumerate(node):
                found.extend(field_values_at(child, rest, (*prefix, str(index))))
        return found
    if not isinstance(node, Mapping) or head not in node:
        return []
    value = node[head]
    here = (*prefix, head)
    if not rest:
        if value is not None:
            found.append((".".join(here), value))
        return found
    return field_values_at(value, rest, here)


def _check_no_authored_resolved_only(
    composed: Mapping[str, Any], root_type: type[BaseModel]
) -> None:
    offenders: list[str] = []
    for path in marked_field_paths(root_type, ResolvedOnlyMarker):
        for dotted_path, _ in field_values_at(composed, path):
            offenders.append(dotted_path)
    if offenders:
        listed = ", ".join(sorted(offenders))
        raise RefusalError(
            f"resolved-only field(s) may not be authored: {listed}. "
            "Resolution populates these fields; omit them or pass replay=True "
            "when replaying a persisted resolved configuration."
        )


def _absolutize_leaf(value: Any, cwd: Path) -> Any:
    if isinstance(value, Path):
        if value.is_absolute() or is_absolute_uri(str(value)):
            return value
        return (cwd / value).resolve()
    if isinstance(value, list):
        return [_absolutize_leaf(item, cwd) for item in value]
    if isinstance(value, tuple):
        return tuple(_absolutize_leaf(item, cwd) for item in value)
    if isinstance(value, dict):
        return {key: _absolutize_leaf(item, cwd) for key, item in value.items()}
    return value


def _absolutize_at(node: Any, path: Sequence[str], cwd: Path) -> None:
    if node is None or not path:
        return
    if isinstance(node, ToggleBlock) and not node.enabled:
        return
    # An output block at any depth (a sweep's ``SweepOutputBlock`` under
    # ``sweep.outputs``) anchors its leaves under its own target, never the cwd.
    if isinstance(node, OutputBlock):
        return
    head, *rest = path
    if head == WILDCARD:
        if isinstance(node, Mapping):
            for child in node.values():
                _absolutize_at(child, rest, cwd)
        elif isinstance(node, (list, tuple)):
            for child in node:
                _absolutize_at(child, rest, cwd)
        return
    if not hasattr(node, head):
        return
    value = getattr(node, head)
    if value is None:
        return
    if not rest:
        updated = _absolutize_leaf(value, cwd)
        if updated != value:
            setattr(node, head, updated)
    else:
        _absolutize_at(value, rest, cwd)


def _phase2_input_paths(config: BaseModel, *, cwd: Path, skip: frozenset[str]) -> None:
    """Absolutize authored input paths, including inside containers.

    Output blocks are skipped here because phases 6 and 7 own their anchoring —
    top-level ones by name, nested ones (a sweep's outputs) by type during the walk.
    """
    for path in marked_field_paths(type(config), PathMarker):
        dotted = ".".join(path)
        if dotted in skip or path[0] in skip:
            continue
        _absolutize_at(config, path, cwd)


def _phase4_identities(
    config: BaseModel,
    entries: Mapping[str, HashEntry],
    deferred: Sequence[str] = (),
) -> tuple[str, ...]:
    """Copy each computed digest into the field that declared it.

    Returns the dotted paths left unassigned *because their hash was deferred* —
    the set a target template may not reference.

    Deliberately not every unassigned path. A field naming a hash nobody declared
    is also unassigned, and reporting it as deferred would be a misleading message
    for a different mistake: that one is refused at import by
    ``validate_identity_fields``, with the null-token refusal as the backstop if a
    caller drives the resolver directly with a mismatched registry.
    """
    postponed = set(deferred)
    unassigned: list[str] = []
    for path, hash_name in identity_bindings(type(config)):
        entry = entries.get(hash_name)
        if entry is None:
            if hash_name in postponed:
                unassigned.append(".".join(path))
            continue
        _set_path(config, path, entry.value)
    return tuple(unassigned)


def _phase5_templated(
    config: BaseModel,
    *,
    context: TemplateContext,
    registry: TemplateRegistry,
) -> tuple[str, ...]:
    """Render every template-valued field in place.

    Before the target renders, because a run directory routinely references
    ``{runtime.run_id}``. These fields are derived, so the template they were
    authored with never reached a digest and rendering cannot move one.

    Nothing about the invocation is written *into* the configuration here. The
    active command reaches templates as ``{:command}`` instead: a configuration is
    not per-command, and recording one in it would fork the configuration index
    between two commands reading the same authored file.
    """
    warnings: list[str] = []
    root_type = type(config)

    for path in marked_field_paths(root_type, TemplatedMarker):
        if WILDCARD in path:
            continue  # a templated field inside a container is the project's to fill
        current: Any = config
        missing = False
        for segment in path:
            if (
                current is None
                or (isinstance(current, ToggleBlock) and not current.enabled)
                or not hasattr(current, segment)
            ):
                missing = True
                break
            current = getattr(current, segment)
        if missing:
            continue
        dotted = ".".join(path)
        value = current
        if not isinstance(value, str) or "{" not in value:
            continue
        rendered = render_template(
            value,
            config.model_dump(mode="json"),
            context=context,
            registry=registry,
        )
        warnings.extend(rendered.warnings)
        _set(config, dotted, rendered.text)
    return tuple(warnings)


def _phase6_target(
    config: BaseModel,
    command: CommandSpec,
    composed: Mapping[str, Any],
    *,
    context: TemplateContext,
    registry: TemplateRegistry,
    unassigned: tuple[str, ...],
    replay: bool,
    cwd: Path,
) -> tuple[Path | None, tuple[str, ...]]:
    """Render the active command's target directory. Only the active one."""
    if command.target is None:
        return None, ()

    spec = command.target
    literal = _get(config, spec.resolved)
    template = _get(config, spec.template)

    if (
        not replay
        and _authored(composed, spec.resolved)
        and _authored(composed, spec.template)
    ):
        raise RefusalError(
            f"{spec.resolved} and {spec.template} are both authored; supply one or "
            "the other. (A replayed resolved configuration legitimately carries "
            "both, and is exempt.)"
        )

    root = _get(config, spec.root)
    if root is None:
        raise RefusalError(f"{spec.root} is required to place output")
    root = Path(root)

    warnings: list[str] = []
    if literal is not None:
        # Read the authored text where available: pathlib has already discarded a
        # leading "./" from the validated value.
        authored = _authored_value(composed, spec.resolved)
        text = str(authored) if authored is not None else str(literal)
    elif template is not None:
        # Before rendering, against the template actually in force. The registry's
        # import-time check only sees the committed schema default, so a composed
        # configuration that overrides the template escapes it entirely — and an
        # earlier version of this check ran *after* rendering and compared dotted
        # paths against the rendered text, which can never match.
        referenced = template_value_paths(template)
        for dotted in unassigned:
            if dotted in referenced:
                raise RefusalError(
                    f"{command.invocation} target template names {dotted!r}, which is "
                    "unassigned because its hash was not produced during resolution "
                    "(deferred or unavailable). The output directory must be knowable "
                    "before work begins."
                )
        rendered = render_template(
            template,
            config.model_dump(mode="json"),
            context=context,
            registry=registry,
            path_fields=frozenset(
                ".".join(p) for p in marked_field_paths(type(config), PathMarker)
            ),
        )
        warnings.extend(rendered.warnings)
        text = rendered.text
    else:
        raise RefusalError(f"one of {spec.resolved} or {spec.template} must be set")

    rendered_value = (cwd / text).resolve() if is_cwd_relative(text) else Path(text)

    _set(config, spec.resolved, rendered_value)
    absolute = anchor(rendered_value, base=root)

    refusal = path_length_refusal(absolute)
    if refusal is not None:
        raise RefusalError(refusal)
    return absolute, tuple(warnings)


def _phase6_augment_target(
    config: BaseModel,
    command: CommandSpec,
    composed: Mapping[str, Any],
    *,
    existing_target: Path,
    context: TemplateContext,
    registry: TemplateRegistry,
    unassigned: tuple[str, ...],
    replay: bool,
    cwd: Path,
) -> tuple[str, ...]:
    """Resolve an augmenting command's nested ``augment_target`` relative to ``existing_target``."""
    aug_spec = command.augment_target
    if aug_spec is None:
        return ()

    literal = _get(config, aug_spec.resolved)
    template = _get(config, aug_spec.template)

    if (
        not replay
        and _authored(composed, aug_spec.resolved)
        and _authored(composed, aug_spec.template)
    ):
        raise RefusalError(
            f"{aug_spec.resolved} and {aug_spec.template} are both authored; supply one or "
            "the other. (A replayed resolved configuration legitimately carries "
            "both, and is exempt.)"
        )

    warnings: list[str] = []
    if literal is not None:
        authored = _authored_value(composed, aug_spec.resolved)
        text = str(authored) if authored is not None else str(literal)
    elif template is not None:
        referenced = template_value_paths(template)
        for dotted in unassigned:
            if dotted in referenced:
                raise RefusalError(
                    f"{command.invocation} augment target template names {dotted!r}, which is "
                    "unassigned because its hash was not produced during resolution "
                    "(deferred or unavailable). The output directory must be knowable "
                    "before work begins."
                )
        rendered = render_template(
            template,
            config.model_dump(mode="json"),
            context=context,
            registry=registry,
            path_fields=frozenset(
                ".".join(p) for p in marked_field_paths(type(config), PathMarker)
            ),
        )
        warnings.extend(rendered.warnings)
        text = rendered.text
    else:
        raise RefusalError(
            f"one of {aug_spec.resolved} or {aug_spec.template} must be set"
        )

    existing_abs = existing_target.resolve()
    if is_cwd_relative(text):
        resolved_path = (cwd / text).resolve()
        try:
            aug_rel = resolved_path.relative_to(existing_abs)
        except ValueError:
            aug_rel = resolved_path
    else:
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                aug_rel = candidate.resolve().relative_to(existing_abs)
            except ValueError:
                aug_rel = candidate
        else:
            aug_rel = candidate

    _set(config, aug_spec.resolved, aug_rel)
    refusal = path_length_refusal(anchor(aug_rel, base=existing_target))
    if refusal is not None:
        raise RefusalError(refusal)
    return tuple(warnings)


def _override_keys(overrides: Sequence[str]) -> frozenset[str]:
    keys: set[str] = set()
    for token in overrides:
        body = token.lstrip("+~")
        if not body:
            continue
        key = body.split("=", 1)[0].strip()
        if "@" in key:
            key = key.split("@", 1)[0]
        key = key.replace("/", ".")
        if key:
            keys.add(key)
    return frozenset(keys)


def _phase7_leaves(
    config: BaseModel,
    command: CommandSpec,
    composed: Mapping[str, Any],
    *,
    target: Path | None,
    context: TemplateContext,
    registry: TemplateRegistry,
    replay: bool,
    cwd: Path,
    overridden_keys: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Resolve the target (and optional augment_target) block's leaves. Each stays relative."""
    blocks: list[tuple[str, Path | None]] = []
    seen_blocks: set[str] = set()
    if command.target is not None:
        t_block = command.target.resolved.rsplit(".", 1)[0]
        blocks.append((t_block, target))
        seen_blocks.add(t_block)
    if command.augment_target is not None:
        a_block = command.augment_target.resolved.rsplit(".", 1)[0]
        if a_block not in seen_blocks:
            aug_stored = _get(config, command.augment_target.resolved)
            aug_anchor = (
                anchor(Path(aug_stored), base=target)
                if target is not None and aug_stored is not None
                else (Path(aug_stored) if aug_stored is not None else target)
            )
            blocks.append((a_block, aug_anchor))
            seen_blocks.add(a_block)

    if not blocks:
        return ()

    path_fields = frozenset(
        ".".join(p) for p in marked_field_paths(type(config), PathMarker)
    )
    scope_set = set(command.scope)
    warnings: list[str] = []

    for block_path, block_anchor in blocks:
        block = _get(config, block_path)
        if not isinstance(block, OutputBlock):
            continue

        for name, leaf in _iter_leaves(block):
            leaf_path = f"{block_path}.{name}"
            dir_path = f"{leaf_path}.dir"
            tpl_path = f"{leaf_path}.dir_template"
            authored_dir = _authored(composed, dir_path)
            authored_tpl = _authored(composed, tpl_path)

            if not replay and authored_dir and authored_tpl:
                raise RefusalError(
                    f"{leaf_path} sets both dir and dir_template; author one"
                )

            in_scope = (
                leaf_path in scope_set
                or dir_path in scope_set
                or block_path in scope_set
            )
            augment_rerender = (
                replay
                and command.mode == "augment"
                and in_scope
                and leaf.dir_template is not None
                and dir_path not in overridden_keys
            )
            should_render = (
                augment_rerender
                or (
                    not replay
                    and authored_tpl
                    and not authored_dir
                    and leaf.dir_template is not None
                )
                or (leaf.dir is None and leaf.dir_template is not None)
            )

            if should_render:
                assert leaf.dir_template is not None
                rendered = render_template(
                    leaf.dir_template,
                    config.model_dump(mode="json"),
                    context=context,
                    registry=registry,
                    path_fields=path_fields,
                )
                warnings.extend(rendered.warnings)
                text = rendered.text
                leaf.dir = (cwd / text).resolve() if is_cwd_relative(text) else Path(text)
            elif leaf.dir is not None:
                authored = _authored_value(composed, dir_path)
                text = str(authored) if authored is not None else str(leaf.dir)
                if is_cwd_relative(text):
                    leaf.dir = (cwd / text).resolve()

            if leaf.enabled and leaf.dir is None:
                raise RefusalError(
                    f"{leaf_path} is enabled but has no directory; give it a "
                    "dir or a dir_template, or disable it"
                )

            if block_anchor is not None and leaf.dir is not None:
                anchored = anchor(leaf.dir, base=block_anchor)
                refusal = path_length_refusal(anchored)
                if refusal is not None:
                    raise RefusalError(refusal)

    return tuple(warnings)


def absolute_output_view(
    portable: BaseModel, command: CommandSpec, *, target: Path | None
) -> BaseModel:
    """The same configuration with output paths joined.

    A deep copy plus a rewrite of the paths the walkers already know about — fifteen
    lines, no new types, and no interaction with validation. A path type carrying
    its own anchor was considered and rejected: the anchor is context rather than
    data, so it does not survive ``model_validate`` or ``model_copy`` and vanishes
    silently.
    """
    absolute = portable.model_copy(deep=True)
    if command.target is None or target is None:
        return absolute

    spec = command.target
    _set(absolute, spec.resolved, target)

    target_block_path = spec.resolved.rsplit(".", 1)[0]
    block = _get(absolute, target_block_path)
    if isinstance(block, OutputBlock):
        for _, leaf in _iter_leaves(block):
            if leaf.dir is not None:
                leaf.dir = anchor(leaf.dir, base=target)

    if command.augment_target is not None:
        aug_spec = command.augment_target
        aug_block_path = aug_spec.resolved.rsplit(".", 1)[0]
        if aug_block_path != target_block_path:
            aug_stored = _get(absolute, aug_spec.resolved)
            if aug_stored is not None:
                aug_abs = anchor(Path(aug_stored), base=target)
                _set(absolute, aug_spec.resolved, aug_abs)
                aug_block = _get(absolute, aug_block_path)
                if isinstance(aug_block, OutputBlock):
                    for _, leaf in _iter_leaves(aug_block):
                        if leaf.dir is not None:
                            leaf.dir = anchor(leaf.dir, base=aug_abs)
    return absolute


# --------------------------------------------------------------------------- #
# the resolver
# --------------------------------------------------------------------------- #


def _disabled_sweep_warning(config: BaseModel, paths: Sequence[str]) -> str:
    """One warning naming each path a disabled sweep would vary and its base value."""
    dumped: Any = config.model_dump(mode="json")
    shown: list[str] = []
    for path in paths:
        node: Any = dumped
        for segment in path.split("."):
            if isinstance(node, Mapping) and segment in node:
                node = node[segment]
            elif isinstance(node, list) and segment.lstrip("-").isdigit() and -len(node) <= int(segment) < len(node):
                node = node[int(segment)]
            else:
                node = "<unset>"
                break
        text = json.dumps(node, sort_keys=True, default=str) if not isinstance(node, str) else node
        if len(text) > 60:
            text = text[:57] + "..."
        shown.append(f"{path}={text}")
    return f"{SWEEP_BLOCK} is disabled; running base values: {', '.join(shown)}"


def resolve(
    composed: Mapping[str, Any],
    *,
    command: CommandSpec,
    root_type: type[BaseModel] | None = None,
    hashes: HashRegistry | None = None,
    context: TemplateContext | None = None,
    templates: TemplateRegistry | None = None,
    project: ProjectSpec | None = None,
    cwd: Path | None = None,
    existing_target: Path | None = None,
    replay: bool = False,
    sweep_id: str | None = None,
    overrides: Sequence[str] = (),
    allow_sweep_block: bool = False,
) -> Resolution:
    """Walk the eight phases and return a pure :class:`Resolution`.

    ``existing_target`` is how an augmenting command inherits its run directory
    rather than re-rendering the template — which is also what lets configuration
    indices deduplicate, since a re-rendered ``{:timestamp}`` would make every
    invocation's resolved configuration unique.

    ``context`` defaults to :meth:`TemplateContext.now` when omitted.
    ``sweep_id`` assigns ``runtime.sweep_id`` explicitly during phase 4 so sweep
    preparation never has to smuggle a resolved-only field into ``composed``.

    An *active* sweep block is refused: one command has one target. A *disabled*
    block (``sweep.enabled=false``) is stripped before validation, so the resolved
    configuration carries no sweep (exactly like a prepared child), and one warning
    names every path it would have swept with the base value used instead.

    ``allow_sweep_block`` is internal: sweep preparation, preview, and inspection
    pass it to resolve a base configuration while an active block is still present.
    It is not for ordinary producing commands, which must refuse instead.
    """
    resolved_root = (
        root_type if root_type is not None else (project.root_type if project else None)
    )
    if resolved_root is None:
        raise DeclarationError("resolve() requires root_type or project")
    resolved_hashes = (
        hashes
        if hashes is not None
        else (project.hashes if project is not None else HashRegistry([]))
    )
    resolved_templates = (
        templates
        if templates is not None
        else (project.templates if project is not None else None)
    )
    registry = resolved_templates or TemplateRegistry()
    ctx = context if context is not None else TemplateContext.now()
    if "command" not in ctx.extras:
        ctx = replace(ctx, extras={**ctx.extras, "command": command.slug})
    base = (cwd or Path.cwd()).resolve()
    warnings: list[str] = []

    if not allow_sweep_block:
        refuse_active_sweep_block(composed, invocation=command.invocation)
    swept_paths: tuple[str, ...] = ()
    if sweep_is_disabled(composed):
        swept_paths = disabled_sweep_paths(composed)
        composed = {k: v for k, v in composed.items() if k != SWEEP_BLOCK}

    if not replay:
        _check_no_authored_resolved_only(composed, resolved_root)

    # 1 — validate
    config = resolved_root.model_validate(dict(composed))
    warnings.extend(collect_toggle_warnings(config))
    if swept_paths:
        warnings.append(_disabled_sweep_warning(config, swept_paths))

    # 2 — input paths. Output blocks are skipped; 6 and 7 own those.
    # Recognition goes through the shared walker rather than a local isinstance test:
    # a narrower test misses `Block | None` and `Annotated[Block, ...]`, and the
    # consequence is silent — phase 2 absolutizes the block's directory against the
    # working directory, phase 6 then reads it as a pinned literal, and the run lands
    # next to the shell instead of under the output root.
    _phase2_input_paths(
        config, cwd=base, skip=frozenset(output_block_fields(resolved_root))
    )

    # 3 — config-only hashes for this command
    result = resolved_hashes.compute(
        {"config": config, "command": command.slug},
        only=tuple(command.hashes) or None,
        input_reading=False,
    )

    # 4 — identities into their declared fields
    unassigned = _phase4_identities(config, result.entries, result.deferred)
    if sweep_id is not None and hasattr(config, "runtime") and hasattr(config.runtime, "sweep_id"):
        config.runtime.sweep_id = sweep_id

    # 5 — template-valued fields, so the target may reference them
    warnings.extend(_phase5_templated(config, context=ctx, registry=registry))

    # 6 — the target
    if command.mode == "augment":
        if existing_target is None:
            raise RefusalError(
                f"{command.invocation} augments an existing run; its directory must "
                "be supplied rather than rendered"
            )
        target: Path | None = existing_target
        if command.target is not None:
            root_value = Path(_get(config, command.target.root))
            try:
                stored = existing_target.relative_to(root_value.resolve())
            except ValueError:
                stored = existing_target
            _set(config, command.target.resolved, stored)
            # The template is left exactly as authored. Nulling it to signal "not
            # rendered" would both discard the authored record and fork the
            # configuration index: an augmenting command over an unchanged
            # configuration must land on the same index as the run that produced it.
        if command.augment_target is not None and (
            command.target is None
            or command.augment_target.resolved != command.target.resolved
        ):
            warnings.extend(
                _phase6_augment_target(
                    config,
                    command,
                    composed,
                    existing_target=existing_target,
                    context=ctx,
                    registry=registry,
                    unassigned=unassigned,
                    replay=replay,
                    cwd=base,
                )
            )
    else:
        target, target_warnings = _phase6_target(
            config,
            command,
            composed,
            context=ctx,
            registry=registry,
            unassigned=unassigned,
            replay=replay,
            cwd=base,
        )
        warnings.extend(target_warnings)

    # 7 — leaves under the target
    warnings.extend(
        _phase7_leaves(
            config,
            command,
            composed,
            target=target,
            context=ctx,
            registry=registry,
            replay=replay,
            cwd=base,
            overridden_keys=_override_keys(overrides),
        )
    )

    # 8 — revalidate. Project validators run a second time here, against a tree
    # whose identities are set and whose input paths are absolute.
    portable = resolved_root.model_validate(config.model_dump(mode="python"))

    root_dir = (
        Path(_get(portable, command.target.root)).resolve()
        if command.target is not None
        else base
    )
    stored = _get(portable, command.target.resolved) if command.target else None
    absolute = absolute_output_view(
        portable, command, target=anchor(Path(stored), base=root_dir) if stored is not None else None
    )

    return Resolution(
        config=absolute,
        portable=portable,
        command=command,
        context=ctx,
        hashes=result.entries,
        deferred=result.deferred,
        target=target,
        warnings=tuple(warnings),
    )
