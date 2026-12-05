"""Preparation: expand a sweep, resolve every child, write them all, run nothing.

Preparation is deliberately a separate act from execution. Everything that can be
wrong about a sweep — a bad path, a gate that gates nothing, two children sharing a
directory — is wrong before any work starts, and finding out at child seven means
seven trainings that have to be thrown away. So the matrix is expanded, every child
resolved (skipping cross-field ``@model_validator`` rejections while refusing
field-level typos), the gate checked across all of them, and only then is anything
written.

What is written is ordinary. A child is a run directory in the ``initialized``
state: a manifest, a configuration bundle, resolved hashes, and nothing else. It is
reachable by exactly the same call as any other run — identify the directory, ask
to resume — which is why execution can be a ``for`` loop and why a scheduler array
over the child directories needs no glue.

Re-preparation is idempotent and extensible in place (D29). An existing child is
left untouched, growing an axis adds only the new children under the same
``sweep_id``, and removing an axis value retires its child in the index without
deleting its directory.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ValidationError

from honbu.core.blocks import CONFIG_HASH_NAME
from honbu.core.canonical import hash_source
from honbu.core.hashes import HashRegistry, project_model
from honbu.core.identifiers import deterministic_id
from honbu.core.io import atomic_write_json, atomic_write_text, read_json
from honbu.core.markers import ContentDigestMarker, marked_field_paths, parse_dotted
from honbu.core.targets import MANIFEST_NAME
from honbu.core.templates import TemplateContext, TemplateRegistry, template_value_paths
from honbu.errors import DeclarationError, RefusalError
from honbu.flow.commands import CommandSpec, TargetSpec, field_default
from honbu.flow.compose import ComposeSpec
from honbu.flow.manifest import Manifest
from honbu.flow.project import ProjectSpec
from honbu.flow.resolve import Resolution, field_values_at, resolve
from honbu.flow.run import (
    COMPOSED_NAME,
    CONFIG_DIRNAME,
    RESOLVED_NAME,
    initialize_run,
)
from honbu.sweeps.definitions import (
    SWEEP_BLOCK,
    Axis,
    Coordinate,
    SweepBlock,
    without_sweep_block,
)
from honbu.sweeps.gate import check_gate, require_gate
from honbu.sweeps.outputs import validate_child_outputs, writable_dirs
from honbu.sweeps.plan import SweepPlan, plan_sweep, sweep_composers

#: The child's own record of what produced it, beside its configuration bundle.
CHILD_COORDINATE_NAME = "sweep.json"

#: The sweep's immutable record of its children.
SWEEP_INDEX_NAME = "index.json"

#: The domain the sweep identity is seeded in, so a path labelled for another
#: purpose cannot collide into the same name.
SWEEP_ID_DOMAIN = "sweep"

#: Composes one child, given the group selections it requires.
ComposeChild = Callable[[Mapping[str, str]], dict[str, Any]]


def _dump_yaml(payload: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(payload), sort_keys=False, default_flow_style=False)


def assign_path(node: dict[str, Any], dotted: str, value: Any) -> None:
    """Set a dotted path (supporting sequence indices) in a composed tree.

    Creating intermediate dicts is safe here only because axis-path validation has
    already run: every concrete container key or sequence index on the path was
    confirmed present in the composed configuration.
    """
    current: Any = node
    segments = parse_dotted(dotted, allow_index=True)
    for segment in segments[:-1]:
        if isinstance(current, list):
            current = current[int(segment)]
        else:
            nxt = current.get(segment)
            if not isinstance(nxt, (dict, list)):
                nxt = {}
                current[segment] = nxt
            current = nxt
    last = segments[-1]
    if isinstance(current, list):
        current[int(last)] = value
    else:
        current[last] = value


def child_configuration(base: Mapping[str, Any], coordinate: Coordinate) -> dict[str, Any]:
    """One child's composed configuration: the base, with its axes applied."""
    config = without_sweep_block(base)
    for path, value in coordinate.assignments.items():
        assign_path(config, path, deepcopy(value))
    return config


@dataclass(frozen=True)
class PreparedChild:
    """One child of a prepared sweep, and where it went."""

    index: int
    coordinate: Coordinate
    gate_value: Any
    run_dir: Path
    identities: Mapping[str, Any]
    #: False when the child already existed and was left untouched.
    created: bool

    def as_index_entry(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "gate": self.gate_value,
            "values": dict(self.coordinate.values),
            "run_dir": str(self.run_dir),
            "identities": dict(self.identities),
            "in_definition": True,
        }


@dataclass(frozen=True)
class SkippedChild:
    """A sweep combination rejected by a project cross-field model validator."""

    index: int
    values: Mapping[str, Any]
    reason: str

    def as_index_entry(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "values": dict(self.values),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Preparation:
    """The result of preparing a sweep: what exists, and what it is."""

    sweep_id: str
    sweep_hash: str
    gate: str
    sweep_dir: Path
    children: tuple[PreparedChild, ...]
    warnings: tuple[str, ...]
    #: Index entries from a previous definition that this one no longer covers.
    retired: tuple[Mapping[str, Any], ...] = ()
    #: Combinations skipped by project cross-field ``@model_validator`` rejections.
    skipped: tuple[SkippedChild, ...] = ()
    #: Resolution of ``SweepOutputBlock`` when ``sweep_target`` was used.
    sweep_resolution: Resolution | None = None

    def __len__(self) -> int:
        return len(self.children)

    @property
    def created(self) -> tuple[PreparedChild, ...]:
        return tuple(child for child in self.children if child.created)


def sweep_identity(sweep_dir: Path) -> str:
    """A human-readable identity for the sweep living in a directory (D29).

    A sweep is anchored by its directory, never by its definition, so growing an
    axis extends the sweep in place rather than renaming it. Derived from the
    resolved path on first write and persisted in ``config/index.json`` so moving
    the directory later keeps its identity.
    """
    return deterministic_id(SWEEP_ID_DOMAIN, str(Path(sweep_dir).resolve()))


def _is_cross_field_validator_rejection(exc: ValidationError) -> bool:
    """Whether every error in ``exc`` came from a custom ``ValueError`` validator.

    Cross-field ``@model_validator`` rejections produce ``type == "value_error"``
    and represent valid-schema combinations a project rejects (skipped into
    ``Preparation.skipped``). Field-level type, literal, missing, or constraint
    typos produce distinct error types and are refused outright.
    """
    errors = exc.errors()
    return bool(errors) and all(err.get("type") == "value_error" for err in errors)


def _format_validator_reason(exc: ValidationError) -> str:
    messages = [str(err.get("msg", "")) for err in exc.errors()]
    return "; ".join(m for m in messages if m) or str(exc)


def _check_sweep_template_not_swept(
    composed: Mapping[str, Any],
    *,
    root_type: type[BaseModel],
    sweep_target: TargetSpec,
    plan: SweepPlan,
) -> None:
    """Refuse a sweep output template referencing any path varied by a sweep axis."""
    current: Any = composed
    for segment in sweep_target.template.split("."):
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
        else:
            current = None
            break
    template = current if isinstance(current, str) else field_default(root_type, sweep_target.template)
    if not isinstance(template, str):
        return
    swept_paths = {path for axis in plan.axes for path in axis.paths}
    for ref in template_value_paths(template):
        for swept in swept_paths:
            if ref == swept or ref.startswith(f"{swept}.") or swept.startswith(f"{ref}."):
                raise RefusalError(
                    f"sweep output template {template!r} references swept axis path "
                    f"{ref!r} (swept by {swept!r}); a sweep directory must not vary per child"
                )


def _resolve_child(
    config: Mapping[str, Any],
    *,
    sweep_id: str,
    root_type: type[BaseModel],
    command: CommandSpec,
    hashes: HashRegistry,
    context: TemplateContext,
    templates: TemplateRegistry | None,
    cwd: Path | None,
    index: int,
) -> Resolution:
    """Resolve one child with its sweep membership supplied explicitly.

    Each child resolves under its own template context (the invocation's seed
    extended by the child's index), so per-invocation identities such as
    ``runtime.run_id = "{:coolname}"`` differ between children instead of every
    child of one preparation sharing a run identity. The derivation is
    deterministic, so preview and preparation with one context agree.

    ``sweep_id`` is passed via ``resolve(..., sweep_id=...)`` rather than
    authored into ``config`` so ``runtime.sweep_id`` stays strictly resolved-only
    while remaining available to child output templates such as
    ``{runtime.sweep_id}/{runtime.config_id}``. Because ``sweep_id`` derives from
    the sweep directory (D29), growing an axis keeps ``sweep_id`` stable and
    re-preparation adds only newly introduced children.
    """
    return resolve(
        config,
        root_type=root_type,
        command=command,
        hashes=hashes,
        context=child_context(context, index),
        templates=templates,
        cwd=cwd,
        sweep_id=sweep_id,
    )


def child_context(context: TemplateContext, index: int) -> TemplateContext:
    """The template context one sweep child resolves under: same clock, own seed."""
    return replace(context, seed=f"{context.seed}:child:{index}")


def _check_existing_child(
    resolution: Resolution,
    *,
    sweep_id: str,
    gate_value: Any,
    coordinate: Coordinate,
    config_hash_name: str,
    behavioral_digest: str,
) -> Manifest:
    """Refuse to adopt a run directory that is not this sweep's child.

    An existing manifest at a child's target is left untouched as an existing
    child, so it must be one: a hand run, another sweep's child, or a stale
    directory at the same path would otherwise be shared — and later resumed and
    written — by this sweep.
    """
    target = resolution.target
    assert target is not None
    record_path = target / CONFIG_DIRNAME / CHILD_COORDINATE_NAME
    record = read_json(record_path) if record_path.is_file() else None
    if not isinstance(record, dict) or (
        record.get("sweep_id") != sweep_id
        or repr(record.get("gate_value")) != repr(gate_value)
    ):
        owner = (
            f"a child of sweep {record.get('sweep_id')!r}"
            if isinstance(record, dict)
            else "not a sweep child"
        )
        raise RefusalError(
            f"child #{coordinate.index} {dict(coordinate.values)} targets {target}, which "
            f"already holds a run that is {owner}. A sweep only adopts its own children; "
            f"move that directory or choose another sweep.name"
        )

    manifest = Manifest.load(target)
    if config_hash_name in resolution.hashes:
        entry = (manifest.data.get("hashes") or {}).get(config_hash_name)
        stored = entry.get("value") if isinstance(entry, Mapping) else None
    else:
        # Configuration hashes are optional. Use the full marker-aware
        # behavioral projection when the command supplies no config digest.
        stored = record.get("behavioral_digest")
        if stored is None:
            # Children prepared before the projection was persisted.
            snapshot = target / CONFIG_DIRNAME / RESOLVED_NAME
            try:
                previous = type(resolution.portable).model_validate(
                    yaml.safe_load(snapshot.read_text(encoding="utf-8"))
                )
            except (OSError, ValidationError, yaml.YAMLError) as exc:
                raise RefusalError(
                    f"cannot verify existing sweep child at {snapshot}: {exc}"
                ) from None
            source = project_model(previous)
            # A legacy snapshot contains names, not the historical bytes of
            # local files. Hashing today's file twice would always agree.
            for path in marked_field_paths(type(previous), ContentDigestMarker):
                for name, value in field_values_at(source, path):
                    if isinstance(value, str) and value and (
                        "://" not in value or value.lower().startswith("file://")
                    ):
                        raise RefusalError(
                            f"cannot reuse {target}: no historical digest for file reference "
                            f"{name}. Choose a new sweep directory."
                        )
            stored = hash_source(source)
    if stored != behavioral_digest:
        raise RefusalError(
            f"cannot reuse child #{coordinate.index} at {target}: gate value {gate_value!r} "
            f"matches but the behavioral configuration differs (stored {stored}, planned "
            f"{behavioral_digest}). Choose another sweep directory or a gate that distinguishes "
            "these configurations."
        )
    return manifest


@dataclass(frozen=True)
class _Planned:
    """Everything preparation decides before its first write. Shared with preview."""

    block: SweepBlock
    plan: SweepPlan
    gate: str
    sweep_dir: Path
    sweep_id: str
    existing: Mapping[str, Any] | None
    coordinates: tuple[Coordinate, ...]
    configs: tuple[dict[str, Any], ...]
    resolutions: tuple[Resolution, ...]
    skipped: tuple[SkippedChild, ...]
    warnings: tuple[str, ...]
    sweep_resolution: Resolution | None
    hashes: HashRegistry
    config_hash_name: str
    behavioral_digests: tuple[str, ...]


def _plan_preparation(
    composed: Mapping[str, Any],
    *,
    command: CommandSpec,
    sweep_dir: Path | None,
    sweep_target: TargetSpec | None,
    reserved_outputs: Callable[[Path], Iterable[Path]] | None,
    root_type: type[BaseModel] | None,
    hashes: HashRegistry | None,
    context: TemplateContext | None,
    templates: TemplateRegistry | None,
    compose_spec: ComposeSpec | None,
    file_path: Path | str | None,
    extra_dirs: Sequence[Path | str],
    compose_child: ComposeChild | None,
    compose_without: Any,
    overrides: Sequence[str],
    cwd: Path | None,
    block: SweepBlock | None,
    project: ProjectSpec | None,
    config_hash_name: str | None,
) -> _Planned:
    """Expand, validate, resolve, and check the gate — the whole of preparation
    except writing. Refuses exactly as preparation does, and touches no file."""
    from honbu.sweeps.definitions import sweep_block_of

    if sweep_dir is None and sweep_target is None:
        raise RefusalError(
            "prepare_sweep() requires either an explicit sweep_dir or a sweep_target"
        )

    resolved_root = (
        root_type if root_type is not None else (project.root_type if project else None)
    )
    if resolved_root is None:
        raise DeclarationError("prepare_sweep() requires root_type or project")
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
    spec = (
        compose_spec
        if compose_spec is not None
        else (project.compose_spec if project is not None else None)
    )
    ctx = context if context is not None else TemplateContext.now()
    if config_hash_name is None:
        config_hash_name = project.config_hash_name if project else CONFIG_HASH_NAME

    child_cb = compose_child
    without_cb = compose_without
    if (spec is not None or file_path is not None) and (
        child_cb is None or without_cb is None
    ):
        built_child, built_without = sweep_composers(
            spec,
            file_path=file_path,
            overrides=overrides,
            extra_dirs=extra_dirs,
            cwd=cwd,
        )
        if child_cb is None:
            child_cb = built_child
        if without_cb is None:
            without_cb = built_without

    block = block if block is not None else sweep_block_of(composed, root_type=resolved_root)
    if block is None or not block.is_active():
        raise RefusalError(
            f"no active {SWEEP_BLOCK!r} block to prepare: declare at least one axis, "
            f"for example {SWEEP_BLOCK}.axes.epochs=[10,20], and leave "
            f"{SWEEP_BLOCK}.enabled true"
        )

    gate = require_gate(block)
    plan = plan_sweep(
        block,
        root_type=resolved_root,
        composed=composed,
        overrides=overrides,
        compose_spec=spec,
        compose_without=without_cb,
    )

    warnings: list[str] = list(plan.warnings)
    sweep_resolution: Resolution | None = None

    if sweep_dir is None:
        assert sweep_target is not None
        _check_sweep_template_not_swept(
            composed, root_type=resolved_root, sweep_target=sweep_target, plan=plan
        )
        sweep_cmd = CommandSpec(
            name=("sweep",),
            target=sweep_target,
            hashes=command.hashes,
            advances_run=False,
        )
        sweep_resolution = resolve(
            composed,
            root_type=resolved_root,
            command=sweep_cmd,
            hashes=resolved_hashes,
            context=ctx,
            templates=resolved_templates,
            cwd=cwd,
            allow_sweep_block=True,
        )
        assert sweep_resolution.target is not None
        target_sweep_dir = sweep_resolution.target
        warnings.extend(sweep_resolution.warnings)
    else:
        target_sweep_dir = Path(sweep_dir)

    # The identity comes from the directory, never from the definition, so that
    # growing an axis extends this sweep rather than naming a new one (D29).
    existing = load_sweep_index(target_sweep_dir)
    sweep_id = (existing or {}).get("sweep_id") or sweep_identity(target_sweep_dir)

    # --- resolve every child before writing any of them ---------------------
    valid_coordinates: list[Coordinate] = []
    valid_configs: list[dict[str, Any]] = []
    valid_resolutions: list[Resolution] = []
    skipped: list[SkippedChild] = []
    composed_groups: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}

    for coordinate in plan.coordinates:
        if coordinate.selections and child_cb is None:
            raise RefusalError(
                f"axis {sorted(coordinate.selections)} selects configuration-group "
                f"options, which must be applied during composition. Supply "
                f"compose_spec (or compose_child) to prepare a sweep with group axes."
            )
        if coordinate.selections and child_cb is not None:
            key = tuple(sorted(coordinate.selections.items()))
            if key not in composed_groups:
                try:
                    composed_groups[key] = child_cb(coordinate.selections)
                except RefusalError as exc:
                    chosen = ", ".join(
                        f"axis {path!r} option {option!r}"
                        for path, option in coordinate.selections.items()
                    )
                    raise RefusalError(f"cannot compose {chosen}: {exc}") from None
            base = deepcopy(composed_groups[key])
        else:
            base = dict(composed)
        config = child_configuration(base, coordinate)
        try:
            resolution = _resolve_child(
                config,
                sweep_id=sweep_id,
                root_type=resolved_root,
                command=command,
                hashes=resolved_hashes,
                context=ctx,
                templates=resolved_templates,
                cwd=cwd,
                index=coordinate.index,
            )
        except ValidationError as exc:
            if _is_cross_field_validator_rejection(exc):
                reason = _format_validator_reason(exc)
                skipped.append(
                    SkippedChild(
                        index=coordinate.index,
                        values=dict(coordinate.values),
                        reason=reason,
                    )
                )
                warnings.append(
                    f"skipped child #{coordinate.index} {dict(coordinate.values)}: {reason}"
                )
                continue
            raise RefusalError(
                f"child #{coordinate.index} {dict(coordinate.values)} failed schema "
                f"validation: {exc}"
            ) from None

        valid_coordinates.append(coordinate)
        valid_configs.append(config)
        valid_resolutions.append(resolution)
        warnings.extend(resolution.warnings)

    if not valid_resolutions:
        raise RefusalError(
            "all expanded sweep combinations were rejected by model validation; "
            "zero valid children remain"
        )

    def resolve_first(divergent_ctx: TemplateContext) -> Resolution:
        return _resolve_child(
            valid_configs[0],
            sweep_id=sweep_id,
            root_type=resolved_root,
            command=command,
            hashes=resolved_hashes,
            context=divergent_ctx,
            templates=resolved_templates,
            cwd=cwd,
            index=valid_coordinates[0].index,
        )

    _check_gate_over(
        gate, valid_coordinates, valid_resolutions, command, resolve_first
    )

    from honbu.sweeps.gate import read_path

    behavioral_digests = tuple(
        res.hashes[config_hash_name].value if config_hash_name in res.hashes
        else hash_source(project_model(res.portable))
        for res in valid_resolutions
    )
    for coordinate, resolution, digest in zip(
        valid_coordinates, valid_resolutions, behavioral_digests
    ):
        assert resolution.target is not None
        if (resolution.target / MANIFEST_NAME).is_file():
            _check_existing_child(
                resolution,
                sweep_id=sweep_id,
                gate_value=read_path(resolution.portable, gate),
                coordinate=coordinate,
                config_hash_name=config_hash_name,
                behavioral_digest=digest,
            )

    reserved = list(_sweep_metadata(target_sweep_dir))
    if sweep_resolution is not None:
        reserved.extend(writable_dirs(sweep_resolution.config, sweep_resolution.command))
    validate_child_outputs(
        root_type=resolved_root,
        command=command,
        previous=(Path(entry["run_dir"]) for entry in (existing or {}).get("children", ())),
        planned=valid_resolutions,
        reserved=reserved,
        reserved_outputs=reserved_outputs,
    )

    return _Planned(
        block=block,
        plan=plan,
        gate=gate,
        sweep_dir=target_sweep_dir,
        sweep_id=sweep_id,
        existing=existing,
        coordinates=tuple(valid_coordinates),
        configs=tuple(valid_configs),
        resolutions=tuple(valid_resolutions),
        skipped=tuple(skipped),
        warnings=tuple(dict.fromkeys(warnings)),
        sweep_resolution=sweep_resolution,
        hashes=resolved_hashes,
        config_hash_name=config_hash_name,
        behavioral_digests=behavioral_digests,
    )


#: How a previewed child relates to what is on disk.
Disposition = Literal["new", "existing", "retired", "skipped"]


@dataclass(frozen=True)
class PreviewChild:
    """One row of a sweep preview."""

    index: int
    values: Mapping[str, Any]
    gate_value: Any
    #: None for a skipped child, which never resolved to a directory.
    run_dir: Path | None
    disposition: Disposition
    #: Existing and retired children: their manifest state (``missing`` if gone).
    state: str | None = None
    #: Skipped children: the validator's message.
    reason: str | None = None


@dataclass(frozen=True)
class SweepPreview:
    """What :func:`prepare_sweep` would do, computed without writing anything."""

    sweep_dir: Path
    sweep_id: str
    sweep_hash: str
    gate: str
    axes: tuple[Axis, ...]
    children: tuple[PreviewChild, ...]
    warnings: tuple[str, ...]
    #: The resolved sweep-level config when the caller supplied a sweep_target.
    sweep_resolution: Resolution | None = None

    def __len__(self) -> int:
        return len(self.children)

    def of(self, disposition: Disposition) -> tuple[PreviewChild, ...]:
        return tuple(c for c in self.children if c.disposition == disposition)

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for child in self.children:
            counts[child.disposition] = counts.get(child.disposition, 0) + 1
        return counts


def _manifest_state(run_dir: Path) -> str:
    path = run_dir / MANIFEST_NAME
    if not path.is_file():
        return "missing"
    data = read_json(path)
    return str(data.get("state", "missing")) if isinstance(data, dict) else "missing"


def _preview_of(planned: _Planned) -> SweepPreview:
    from honbu.sweeps.gate import read_path

    rows: list[PreviewChild] = []
    current_gates: set[str] = set()
    for coordinate, resolution in zip(planned.coordinates, planned.resolutions):
        target = resolution.target
        assert target is not None
        gate_value = read_path(resolution.portable, planned.gate)
        current_gates.add(repr(gate_value))
        exists = (target / MANIFEST_NAME).is_file()
        rows.append(
            PreviewChild(
                index=coordinate.index,
                values=dict(coordinate.values),
                gate_value=gate_value,
                run_dir=target,
                disposition="existing" if exists else "new",
                state=_manifest_state(target) if exists else None,
            )
        )
    for item in planned.skipped:
        rows.append(
            PreviewChild(
                index=item.index,
                values=dict(item.values),
                gate_value=None,
                run_dir=None,
                disposition="skipped",
                reason=item.reason,
            )
        )
    rows.sort(key=lambda row: row.index)
    for entry in (planned.existing or {}).get("children", ()):
        if repr(entry.get("gate")) in current_gates:
            continue
        run_dir = Path(entry["run_dir"])
        rows.append(
            PreviewChild(
                index=int(entry.get("index", -1)),
                values=dict(entry.get("values", {})),
                gate_value=entry.get("gate"),
                run_dir=run_dir,
                disposition="retired",
                state=_manifest_state(run_dir),
            )
        )
    return SweepPreview(
        sweep_dir=planned.sweep_dir,
        sweep_id=planned.sweep_id,
        sweep_hash=planned.plan.digest,
        gate=planned.gate,
        axes=planned.plan.axes,
        children=tuple(rows),
        warnings=planned.warnings,
        sweep_resolution=planned.sweep_resolution,
    )


def preview_sweep(
    composed: Mapping[str, Any],
    *,
    command: CommandSpec,
    sweep_dir: Path | None = None,
    sweep_target: TargetSpec | None = None,
    reserved_outputs: Callable[[Path], Iterable[Path]] | None = None,
    root_type: type[BaseModel] | None = None,
    hashes: HashRegistry | None = None,
    context: TemplateContext | None = None,
    templates: TemplateRegistry | None = None,
    compose_spec: ComposeSpec | None = None,
    file_path: Path | str | None = None,
    extra_dirs: Sequence[Path | str] = (),
    compose_child: ComposeChild | None = None,
    compose_without: Any = None,
    overrides: Sequence[str] = (),
    cwd: Path | None = None,
    argv_text: str = "",
    block: SweepBlock | None = None,
    project: ProjectSpec | None = None,
    config_hash_name: str | None = None,
    argv_prefix: Sequence[str] | None = None,
    resolved_flag: str = "--resolved",
    resume_flag: str = "--resume",
    parent: Mapping[str, Any] | None = None,
) -> SweepPreview:
    """Every check :func:`prepare_sweep` runs, raising the same refusals, writing nothing.

    Accepts exactly :func:`prepare_sweep`'s inputs (the write-only ones —
    ``argv_text``, ``argv_prefix``, the flag spellings, and
    ``parent`` —
    are accepted and ignored), so a caller can preview and then prepare with one
    argument set. Both share one planning core, so preparation then writes exactly
    the children this reports as ``new`` and leaves the rest as reported.
    """
    del argv_text, argv_prefix, resolved_flag, resume_flag, parent
    planned = _plan_preparation(
        composed,
        command=command,
        sweep_dir=sweep_dir,
        sweep_target=sweep_target,
        reserved_outputs=reserved_outputs,
        root_type=root_type,
        hashes=hashes,
        context=context,
        templates=templates,
        compose_spec=compose_spec,
        file_path=file_path,
        extra_dirs=extra_dirs,
        compose_child=compose_child,
        compose_without=compose_without,
        overrides=overrides,
        cwd=cwd,
        block=block,
        project=project,
        config_hash_name=config_hash_name,
    )
    return _preview_of(planned)


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return json.dumps(value, sort_keys=True, default=str)


def render_sweep_plan(preview: SweepPreview) -> str:
    """A preview as plain text: counts per disposition, then one row per child."""
    order = ("new", "existing", "retired", "skipped")
    counts = preview.counts()
    tally = ", ".join(f"{counts[d]} {d}" for d in order if counts.get(d))
    noun = "child" if len(preview) == 1 else "children"
    lines = [
        f"sweep {preview.sweep_id} ({preview.sweep_dir})",
        f"{len(preview)} {noun}: {tally}",
    ]
    labels = [axis.label for axis in preview.axes]
    header = ["#", *labels, preview.gate, "disposition"]
    table: list[list[str]] = []
    for child in preview.children:
        status = child.disposition
        if child.state is not None:
            status = f"{status} ({child.state})"
        elif child.reason is not None:
            status = f"{status}: {child.reason}"
        table.append(
            [
                str(child.index),
                *(_cell(child.values.get(label)) for label in labels),
                _cell(child.gate_value),
                status,
            ]
        )
    widths = [
        max(len(row[col]) for row in (header, *table)) for col in range(len(header))
    ]
    for row in (header, *table):
        cells = [cell.ljust(width) for cell, width in zip(row[:-1], widths)]
        lines.append("  ".join([*cells, row[-1]]).rstrip())
    return "\n".join(lines)


#: The ready-to-run list of resume commands a prepared sweep carries.
COMMANDS_NAME = "commands.txt"


def write_commands(
    sweep_dir: Path,
    children: Sequence[PreparedChild],
    *,
    argv_prefix: Sequence[str],
    resolved_flag: str = "--resolved",
    resume_flag: str = "--resume",
) -> Path:
    """Write ``commands.txt``: one shell-quoted resume per active child not complete."""
    from honbu.sweeps.progress import child_argv

    lines = [
        shlex.join(
            [
                *argv_prefix,
                *child_argv(child, resolved_flag=resolved_flag, resume_flag=resume_flag),
            ]
        )
        for child in sorted(children, key=lambda c: c.index)
        if _manifest_state(child.run_dir) != "completed"
    ]
    path = Path(sweep_dir) / COMMANDS_NAME
    atomic_write_text(path, "".join(f"{line}\n" for line in lines))
    return path


def prepare_sweep(
    composed: Mapping[str, Any],
    *,
    command: CommandSpec,
    sweep_dir: Path | None = None,
    sweep_target: TargetSpec | None = None,
    reserved_outputs: Callable[[Path], Iterable[Path]] | None = None,
    root_type: type[BaseModel] | None = None,
    hashes: HashRegistry | None = None,
    context: TemplateContext | None = None,
    templates: TemplateRegistry | None = None,
    compose_spec: ComposeSpec | None = None,
    file_path: Path | str | None = None,
    extra_dirs: Sequence[Path | str] = (),
    compose_child: ComposeChild | None = None,
    compose_without: Any = None,
    overrides: Sequence[str] = (),
    cwd: Path | None = None,
    argv_text: str = "",
    block: SweepBlock | None = None,
    project: ProjectSpec | None = None,
    config_hash_name: str | None = None,
    argv_prefix: Sequence[str] | None = None,
    resolved_flag: str = "--resolved",
    resume_flag: str = "--resume",
    parent: Mapping[str, Any] | None = None,
) -> Preparation:
    """Expand, validate, resolve, check the gate, and write every child.

    Supply either an explicit ``sweep_dir`` (persisting ``config/composed.yaml``
    and ``config/index.json``) or ``sweep_target`` pointing at an opt-in
    :class:`~honbu.sweeps.SweepOutputBlock` (resolving the sweep directory and
    its reporting leaves, and persisting ``config/composed.yaml``,
    ``config/resolved.yaml``, and ``config/index.json``).

    The optional reserved_outputs(child_dir) callback reserves project-owned paths
    that must remain disjoint from child writes, such as lock directories.

    When ``compose_spec`` (or ``project``) is given, group-axis child composition
    and group-shadow validation are wired automatically via
    :func:`~honbu.sweeps.sweep_composers`; explicit ``compose_child`` /
    ``compose_without`` callbacks remain available as escape hatches.

    With ``argv_prefix`` (for example ``["dojo", "train"]``), preparation also
    (re)writes ``commands.txt``: one shell-quoted
    ``<prefix> <resolved_flag> <child> <resume_flag>`` line per active child that is
    not complete. :func:`preview_sweep` runs the same planning without writing.

    ``parent`` (a :func:`~honbu.flow.parent_record`) is recorded as every newly
    written child's ``manifest.parent``, so a sweep forked from a prior run keeps
    that lineage per child exactly as a single forked run would.
    """
    planned = _plan_preparation(
        composed,
        command=command,
        sweep_dir=sweep_dir,
        sweep_target=sweep_target,
        reserved_outputs=reserved_outputs,
        root_type=root_type,
        hashes=hashes,
        context=context,
        templates=templates,
        compose_spec=compose_spec,
        file_path=file_path,
        extra_dirs=extra_dirs,
        compose_child=compose_child,
        compose_without=compose_without,
        overrides=overrides,
        cwd=cwd,
        block=block,
        project=project,
        config_hash_name=config_hash_name,
    )
    target_sweep_dir = planned.sweep_dir

    # --- only now does anything land on disk --------------------------------
    children = tuple(
        _write_child(
            resolution,
            config=config,
            coordinate=coordinate,
            gate=planned.gate,
            sweep_id=planned.sweep_id,
            sweep_hash=planned.plan.digest,
            hashes=planned.hashes,
            argv_text=argv_text,
            config_hash_name=planned.config_hash_name,
            behavioral_digest=digest,
            project=project,
            parent=parent,
        )
        for coordinate, config, resolution, digest in zip(
            planned.coordinates, planned.configs, planned.resolutions, planned.behavioral_digests
        )
    )

    retired = retired_entries((planned.existing or {}).get("children", ()), children)
    sweep_cfg_dir = target_sweep_dir / CONFIG_DIRNAME
    sweep_cfg_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(sweep_cfg_dir / COMPOSED_NAME, _dump_yaml(composed))
    if planned.sweep_resolution is not None:
        atomic_write_text(
            sweep_cfg_dir / RESOLVED_NAME,
            _dump_yaml(planned.sweep_resolution.portable.model_dump(mode="json")),
        )
    write_sweep_index(
        target_sweep_dir,
        sweep_id=planned.sweep_id,
        sweep_hash=planned.plan.digest,
        gate=planned.gate,
        children=children,
        retired=retired,
        skipped=planned.skipped,
        execution=planned.block.execution.model_dump(mode="json"),
    )
    if argv_prefix is not None:
        write_commands(
            target_sweep_dir,
            children,
            argv_prefix=argv_prefix,
            resolved_flag=resolved_flag,
            resume_flag=resume_flag,
        )

    return Preparation(
        sweep_id=planned.sweep_id,
        sweep_hash=planned.plan.digest,
        gate=planned.gate,
        sweep_dir=target_sweep_dir,
        children=children,
        warnings=planned.warnings,
        retired=retired,
        skipped=planned.skipped,
        sweep_resolution=planned.sweep_resolution,
    )


def _check_gate_over(
    gate: str,
    coordinates: Sequence[Coordinate],
    resolutions: Sequence[Resolution],
    command: CommandSpec,
    resolve_first: Callable[[TemplateContext], Resolution],
) -> None:
    """Every gate check, over the whole expansion, before anything is written."""
    from honbu.sweeps.gate import read_path

    if command.target is None:
        raise RefusalError(
            f"{command.invocation} declares no target, so it produces no run "
            f"directory and cannot be swept"
        )

    check_gate(
        gate,
        resolve_with=resolve_first,
        values=[read_path(r.portable, gate) for r in resolutions],
        coordinates=coordinates,
        config=resolutions[0].portable,
        template_field=command.target.template,
        targets=[r.target for r in resolutions],
    )


def _write_child(
    resolution: Resolution,
    *,
    config: Mapping[str, Any],
    coordinate: Coordinate,
    gate: str,
    sweep_id: str,
    sweep_hash: str,
    hashes: HashRegistry,
    argv_text: str,
    config_hash_name: str,
    behavioral_digest: str,
    project: ProjectSpec | None = None,
    parent: Mapping[str, Any] | None = None,
) -> PreparedChild:
    """Write one child in the initialized state, or leave an existing one alone."""
    from honbu.sweeps.gate import read_path

    target = resolution.target
    assert target is not None
    gate_value = read_path(resolution.portable, gate)

    if (target / MANIFEST_NAME).is_file():
        # The child's own identities, not this invocation's fresh resolution of
        # it: an existing child keeps the run_id it was prepared (and ran) with.
        manifest = _check_existing_child(
            resolution,
            sweep_id=sweep_id,
            gate_value=gate_value,
            coordinate=coordinate,
            config_hash_name=config_hash_name,
            behavioral_digest=behavioral_digest,
        )
        return PreparedChild(
            index=coordinate.index,
            coordinate=coordinate,
            gate_value=gate_value,
            run_dir=target,
            identities=dict(manifest.data.get("identities") or {}),
            created=False,
        )

    run = initialize_run(
        resolution,
        composed=config,
        hashes=hashes,
        argv_text=argv_text,
        config_hash_name=config_hash_name,
        project=project,
        parent=parent,
    )
    run.manifest.record_event(
        "sweep:member",
        sweep_id=sweep_id,
        sweep_hash=sweep_hash,
        index=coordinate.index,
        values=dict(coordinate.values),
    )
    record = {
        "sweep_id": sweep_id,
        "sweep_hash": sweep_hash,
        "index": coordinate.index,
        "gate": gate,
        "gate_value": gate_value,
        "values": dict(coordinate.values),
    }
    if config_hash_name not in resolution.hashes:
        record["behavioral_digest"] = behavioral_digest
    atomic_write_json(target / CONFIG_DIRNAME / CHILD_COORDINATE_NAME, record)
    return PreparedChild(
        index=coordinate.index,
        coordinate=coordinate,
        gate_value=gate_value,
        run_dir=target,
        identities=dict(resolution.identities),
        created=True,
    )


def retired_entries(
    previous: Sequence[Mapping[str, Any]], children: Sequence[PreparedChild]
) -> tuple[dict[str, Any], ...]:
    """Index entries the current definition no longer covers."""
    current = {repr(child.gate_value) for child in children}
    return tuple(
        {**dict(entry), "in_definition": False}
        for entry in previous
        if repr(entry.get("gate")) not in current
    )


def write_sweep_index(
    sweep_dir: Path,
    *,
    sweep_id: str,
    sweep_hash: str,
    gate: str,
    children: Sequence[PreparedChild],
    retired: Sequence[Mapping[str, Any]] = (),
    skipped: Sequence[SkippedChild] = (),
    execution: Mapping[str, Any] | None = None,
) -> Path:
    """Persist ``config/index.json``: active children, retired entries, skipped
    combos, and the validated execution policy (so a project's subclassed default
    is recorded, not just what was authored)."""
    path = sweep_dir / CONFIG_DIRNAME / SWEEP_INDEX_NAME
    payload: dict[str, Any] = {
        "sweep_id": sweep_id,
        "sweep_hash": sweep_hash,
        "gate": gate,
        "children": [
            *(child.as_index_entry() for child in children),
            *(dict(entry) for entry in retired),
        ],
    }
    if skipped:
        payload["skipped"] = [item.as_index_entry() for item in skipped]
    if execution is not None:
        payload["execution"] = dict(execution)
    atomic_write_json(path, payload)
    return path


def read_sweep_index(sweep_dir: Path) -> dict[str, Any]:
    """The index, or a refusal naming what is missing."""
    path = sweep_dir / CONFIG_DIRNAME / SWEEP_INDEX_NAME
    if not path.is_file():
        raise RefusalError(f"no sweep index at {path}")
    data = read_json(path)
    if not isinstance(data, dict):
        raise RefusalError(f"{path} is not a sweep index")
    return data


def is_sweep_dir(path: Path | str) -> bool:
    """Whether ``path`` holds a prepared sweep (its ``config/index.json``).

    Lets a project route a directory given as a replay source to sweep execution
    rather than single-run replay.
    """
    return (Path(path) / CONFIG_DIRNAME / SWEEP_INDEX_NAME).is_file()


def load_sweep_index(sweep_dir: Path) -> dict[str, Any] | None:
    """The index if the directory holds one, else None. Never refuses."""
    path = sweep_dir / CONFIG_DIRNAME / SWEEP_INDEX_NAME
    return read_sweep_index(sweep_dir) if path.is_file() else None


def _sweep_metadata(sweep_dir: Path) -> tuple[Path, ...]:
    return tuple(sweep_dir / name for name in (CONFIG_DIRNAME, MANIFEST_NAME, COMMANDS_NAME))


def check_prepared_sweep_outputs(
    sweep_dir: Path,
    *,
    root_type: type[BaseModel],
    command: CommandSpec,
    reserved: Iterable[Path] = (),
    replay: Resolution | None = None,
) -> frozenset[Path]:
    """Return child-owned paths, refusing overlaps before resuming a prepared sweep."""
    index = read_sweep_index(sweep_dir)
    return validate_child_outputs(
        root_type=root_type,
        command=command,
        previous=(Path(entry["run_dir"]) for entry in index["children"]),
        reserved=(*_sweep_metadata(sweep_dir), *reserved),
        replay=replay,
    )
