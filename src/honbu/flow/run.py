"""The run: the live half of the lifecycle, and the only thing that writes.

A :class:`~honbu.flow.resolve.Resolution` is pure. Once its target is prepared,
:func:`open_run` builds a :class:`Run` around it, and from then on every write goes
through that one object: the provenance bundle, the manifest, the artifacts, the
hashes deferred until their inputs existed. One writer per mutable artifact, held
structurally rather than by convention.

The bundle is written in three waves, because a single atomic persist is not
achievable:

* before work — the composed configuration, the resolved configuration, and the
  hashes that resolved
* during work — each deferred hash as its inputs materialize, which for a dataset
  scan is minutes in
* at completion — the manifest's final state

Work receives the run, reads ``run.config``, and returns. Returning is completion;
raising is failure; a signal is an interruption. There is no return value, because
the best epoch's metrics are recorded live and *are* the comparison substrate.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from honbu.errors import RefusalError
from honbu.flow.commands import CommandSpec
from honbu.flow.manifest import Manifest
from honbu.flow.project import ProjectSpec
from honbu.flow.resolve import Resolution, anchor
from honbu.core.blocks import CONFIG_HASH_NAME, OutputBlock, OutputLeaf, output_block_fields
from honbu.core.canonical import canonical_bytes, hash_source
from honbu.core.hashes import (
    HashEntry,
    HashRegistry,
    read_hash_entries,
    write_hash_entries,
)
from honbu.core.io import atomic_write_text
from honbu.core.markers import WILDCARD, TemplatedMarker, marked_field_paths
from honbu.core.paths import is_absolute_uri
from honbu.core.targets import (
    RESUMABLE_STATES,
    clear_contents,
    prepare_scope,
    prepare_target,
    read_existing_manifest,
    validate_destructive_target,
)
from honbu.core.templates import template_value_paths

CONFIG_DIRNAME = "config"
COMPOSED_NAME = "composed.yaml"
RESOLVED_NAME = "resolved.yaml"
CLI_TXT_NAME = "cli.txt"


def _dump_yaml(payload: Mapping[str, Any]) -> str:
    """Serialize a configuration for human reading.

    Deliberately not the canonical encoder: that one exists to make bytes
    comparable, this one to make a file readable. ``sort_keys=False`` keeps blocks
    in schema order rather than alphabetized.
    """
    return yaml.safe_dump(dict(payload), sort_keys=False, default_flow_style=False)


def config_dir_for(run_dir: Path, index: int) -> Path:
    """``config/`` for the first configuration, ``config/<N>/`` after that."""
    base = run_dir / CONFIG_DIRNAME
    return base if index == 1 else base / str(index)


def resolved_digest(resolution: Resolution) -> str:
    """The dedup key for a configuration index: the portable view's canonical bytes."""
    return hash_source(resolution.portable.model_dump(mode="json"))


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #


@dataclass
class Run:
    """A prepared run directory plus the single writer for everything in it."""

    resolution: Resolution
    manifest: Manifest
    run_dir: Path
    config_dir: Path
    hashes: HashRegistry
    invocation: int
    resuming: bool = False
    clobber: bool = False
    warnings: tuple[str, ...] = ()
    _active_step: str | None = field(default=None, repr=False)
    _completed: frozenset[str] = field(default_factory=frozenset, repr=False)

    # ---- reading ----------------------------------------------------------

    @property
    def config(self) -> Any:
        """The absolute view: every output path joined and directly usable."""
        return self.resolution.config

    @property
    def command(self) -> CommandSpec:
        return self.resolution.command

    @property
    def deferred(self) -> tuple[str, ...]:
        """Declared hashes still awaiting their inputs."""
        recorded = self.manifest.data["hashes"]
        return tuple(
            name
            for name in self.resolution.deferred
            if name not in recorded and not any(k.startswith(f"{name}.") for k in recorded)
        )

    @property
    def progress(self) -> Mapping[str, Any]:
        """What the last invocation recorded, so a resumed step knows where it was.

        Honbu does not interpret it: the project chose the keys, and only the
        project knows whether ``epoch`` means "completed" or "in flight".
        """
        return dict(self.manifest.data.get("progress") or {})

    @property
    def best(self) -> Mapping[str, Any] | None:
        return self.manifest.data.get("best")

    def hash_entry(self, name: str) -> HashEntry | None:
        """A resolved or completed hash artifact by entry id, or None if unavailable.

        Symmetric with :meth:`artifact`: works for both Wave 1 resolved hashes and
        Wave 2 deferred hashes completed via :meth:`complete_hash` (including fanned
        ``<name>.<key>`` entries), across fresh runs and ``--resume``.
        """
        entry = read_hash_entries(self.config_dir).get(name)
        if entry is not None:
            return entry
        if name in self.resolution.hashes:
            return self.resolution.hashes[name]
        primary = config_dir_for(self.run_dir, 1)
        if primary != self.config_dir:
            return read_hash_entries(primary).get(name)
        return None

    def hash(self, name: str) -> str | None:
        """The digest string for ``name`` (or ``<name>.<key>``), or None if absent."""
        entry = self.hash_entry(name)
        if entry is not None:
            return entry.value
        recorded = self.manifest.data["hashes"].get(name)
        if isinstance(recorded, Mapping) and recorded.get("value") is not None:
            return str(recorded["value"])
        return None

    def artifact(self, name: str) -> Path | None:
        """A registered artifact as an absolute path, or None if never registered.

        Stored relative and handed back usable, the same asymmetry as the two
        configuration views: the record survives the tree moving, the caller gets
        something it can open.
        """
        stored = self.manifest.data["artifacts"].get(name)
        if stored is None:
            return None
        candidate = Path(stored)
        if candidate.is_absolute() or is_absolute_uri(stored):
            return candidate
        return self.run_dir / candidate

    def skip(self, step: str) -> bool:
        """Whether a resumed run has already completed this step.

        The project checks it, because a context manager cannot decline to run its
        own body::

            for name in ("prepare", "fit", "evaluate"):
                if run.skip(name):
                    continue
                with run.step(name):
                    ...
        """
        self.command.step(step)  # refuse an undeclared name even when skipping
        return self.resuming and step in self._completed

    # ---- steps ------------------------------------------------------------

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        """Enter a declared step: record its boundaries, prepare its scope.

        "Scope" governs what Honbu *clears* for this step and what it records —
        not what the project is able to write. There is no filesystem sandbox here,
        and pretending otherwise would be worse than saying so.

        On resume, whether this step's own prior output survives is the step's
        declared ``on_resume`` policy. ``continue`` (the default) leaves it, which
        is what lets a training step pick up from ``last.pt`` at epoch 10 rather
        than starting over. ``restart`` clears the declared scope, with no further
        override — the run is already recorded as not having completed this step,
        and demanding ``--clobber`` on every resume buys nothing.

        Nesting is refused so that "which steps completed" stays a set membership
        test rather than a tree walk, which is what resume needs.
        """
        spec = self.command.step(name)
        if self._active_step is not None:
            raise RefusalError(
                f"step {name!r} cannot nest inside {self._active_step!r}"
            )

        if self.resuming and spec.on_resume == "restart" and name not in self._completed:
            # Containment-checked, like every other path the framework clears. This
            # was the one destructive path that went straight to clear_contents:
            # `prepare_target` and `prepare_scope` both validate, so a step scope
            # templated outside the containment root was the only way to get the
            # framework to delete something the configuration never authorized.
            containment = _containment_root(self.resolution)
            for leaf in self._scope_paths(spec.scope):
                resolved = validate_destructive_target(leaf, containment_root=containment)
                if resolved.is_dir():
                    clear_contents(resolved)

        self._active_step = name
        self.manifest.record_event(f"step:{name}:started")
        try:
            yield
        except BaseException:
            self.manifest.record_event(f"step:{name}:failed")
            raise
        else:
            self.manifest.record_event(f"step:{name}:completed")
        finally:
            self._active_step = None

    def _scope_paths(self, scope: Sequence[str]) -> tuple[Path, ...]:
        return tuple(scope_dirs(self.resolution.config, scope, enabled_only=True))

    # ---- writing ----------------------------------------------------------

    def complete_hash(
        self,
        name: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        provenance: str | None = None,
    ) -> dict[str, HashEntry]:
        """Compute a deferred hash now that its inputs exist, and persist it.

        This is the second wave of the bundle. The artifacts land beside the ones
        written before work, and the manifest records each value, so a run
        interrupted after the scan still carries the identity it established.

        Returns a mapping keyed by entry id, always — ``{"dataset_hash": …}`` for a
        plain declaration and ``{"head_hash.dorsal": …, "head_hash.caudal": …}`` for
        a fanned one. One shape rather than a union, so no caller has to type-check
        what it got back.
        """
        if name not in self.resolution.deferred:
            raise RefusalError(
                f"{name!r} was not deferred by this resolution; deferred: "
                f"{', '.join(self.resolution.deferred) or '(none)'}"
            )
        context: dict[str, Any] = {
            "config": self.config,
            "command": self.command.slug,
            **(inputs or {}),
        }
        result = self.hashes.compute(context, only=(name,), input_reading=True)
        if not result.entries:
            raise RefusalError(
                f"{name!r} still has no inputs; its declaration returned nothing"
            )
        entries = {
            entry_id: (
                entry if provenance is None else entry.model_copy(update={"provenance": provenance})
            )
            for entry_id, entry in result.entries.items()
        }
        preserve_existing = self.command.mode == "augment"
        if preserve_existing and self.config_dir == config_dir_for(self.run_dir, 1):
            on_disk = read_hash_entries(self.config_dir)
            to_write = {
                entry_id: entry
                for entry_id, entry in entries.items()
                if entry_id not in on_disk
            }
            if to_write:
                write_hash_entries(self.config_dir, to_write)
        else:
            write_hash_entries(self.config_dir, entries)
        existing_hashes = self.manifest.data["hashes"]
        for entry_id, entry in entries.items():
            if preserve_existing and entry_id in existing_hashes:
                continue
            self.manifest.record_hash(
                entry_id,
                entry.value,
                version=entry.version,
                provenance=entry.provenance,
            )
        return entries

    def record_artifact(self, name: str, path: str | Path) -> None:
        """Name something a downstream operation consumes, relative to the run.

        An absolute path inside the run directory is stored relative, so the index
        survives the tree being moved — the same reason the resolved configuration
        keeps its output paths relative.
        """
        candidate = Path(path)
        if candidate.is_absolute():
            try:
                candidate = candidate.relative_to(self.run_dir)
            except ValueError:
                pass
        self.manifest.record_artifact(name, candidate)

    def not_applicable(self, step: str, *, reason: str) -> None:
        """Declare a required step does not apply to this run, with a reason.

        Counts as satisfied, so the run can still complete — but it is *recorded*,
        which is the whole point. Permanently dropping such a step from the required
        set would make "correctly disabled this time" and "a branch nobody meant to
        take" both silent and identical; this way silence still means something is
        wrong, and deliberate omission carries its reason on the timeline.
        """
        self.command.step(step)  # refuse an undeclared name
        if step in self.manifest.completed_steps():
            raise RefusalError(
                f"step {step!r} already completed in this run; it cannot be declared "
                "not applicable"
            )
        self.manifest.record_event(f"step:{step}:not_applicable", reason=reason)

    def outstanding_steps(self) -> tuple[str, ...]:
        """Required steps neither completed nor declared inapplicable."""
        satisfied = self.manifest.satisfied_steps()
        return tuple(
            name for name in self.command.required_steps if name not in satisfied
        )

    def record_identity(self, name: str, value: Any) -> None:
        self.manifest.record_identity(name, value)

    def record_progress(
        self, fields: Mapping[str, Any] | None = None, /, **kwargs: Any
    ) -> None:
        self.manifest.record_progress(fields, **kwargs)

    def set_progress(
        self, fields: Mapping[str, Any] | None = None, /, **kwargs: Any
    ) -> None:
        self.manifest.set_progress(fields, **kwargs)

    def record_best(self, **fields: Any) -> None:
        self.manifest.record_best(**fields)

    def record_event(self, event: str, **extra: Any) -> None:
        self.manifest.record_event(event, **extra)


# --------------------------------------------------------------------------- #
# opening one
# --------------------------------------------------------------------------- #


def scope_dirs(
    config: BaseModel, scope: Sequence[str], *, enabled_only: bool = False
) -> Iterator[Path]:
    """Absolute directories for declared scope paths.

    Reads the absolute view, so a leaf already joined to its block's directory
    comes back usable rather than as a bare relative name. Disabled leaves
    (``enabled=False``) are skipped. Steps also skip paths inside disabled
    leaves, while an explicit augment scope may target a disabled leaf’s directory.
    """
    for dotted in scope:
        current: Any = config
        for segment in dotted.split("."):
            if current is None or (
                enabled_only and isinstance(current, OutputLeaf) and not current.enabled
            ):
                current = None
                break
            current = getattr(current, segment)
        if isinstance(current, OutputLeaf):
            if current.enabled and current.dir is not None:
                yield current.dir
        elif isinstance(current, OutputBlock):
            if current.dir is not None:
                yield current.dir
        elif isinstance(current, Path):
            yield current


def write_bundle(
    config_dir: Path,
    *,
    composed: Mapping[str, Any],
    resolution: Resolution,
) -> None:
    """The first wave: what was authored, what it resolved to, and the identities."""
    config_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(config_dir / COMPOSED_NAME, _dump_yaml(composed))
    atomic_write_text(
        config_dir / RESOLVED_NAME,
        _dump_yaml(resolution.portable.model_dump(mode="json")),
    )
    if resolution.hashes:
        write_hash_entries(config_dir, resolution.hashes)


def initialize_run(
    resolution: Resolution,
    *,
    composed: Mapping[str, Any],
    hashes: HashRegistry | None = None,
    argv_text: str = "",
    clobber: bool = False,
    parent: Mapping[str, Any] | None = None,
    config_hash_name: str | None = None,
    cli_hint: str | None = None,
    project: ProjectSpec | None = None,
    write_cli_txt: bool | None = None,
) -> Run:
    """Prepare the target and persist the bundle, without starting work.

    The run is left in ``initialized``, so a later invocation resumes it and runs
    the first step. Without this, ``initialized`` would exist only for the
    milliseconds between creating the manifest and recording ``started`` — and
    "set the run directory up now, train in tonight's allocation" would have no
    spelling.

    Returns the run rather than yielding it: nothing is running, so there is no
    completion to record and no exception to classify.
    """
    return _prepare(
        resolution,
        composed=composed,
        hashes=hashes,
        argv_text=argv_text,
        clobber=clobber,
        resume=False,
        parent=parent,
        allow_config_drift=False,
        config_hash_name=config_hash_name,
        cli_hint=cli_hint,
        project=project,
        write_cli_txt=write_cli_txt,
    )


@contextmanager
def open_run(
    resolution: Resolution,
    *,
    composed: Mapping[str, Any],
    hashes: HashRegistry | None = None,
    argv_text: str = "",
    clobber: bool = False,
    resume: bool = False,
    parent: Mapping[str, Any] | None = None,
    allow_config_drift: bool = False,
    config_hash_name: str | None = None,
    cli_hint: str | None = None,
    project: ProjectSpec | None = None,
    write_cli_txt: bool | None = None,
) -> Iterator[Run]:
    """Prepare the target, persist the bundle, and yield the live run.

    On exit the manifest is closed out: returning is completion, a signal is an
    interruption, anything else raised is a failure. The distinction is *who
    stopped it*, not whether it can be resumed — an OOM crash often can be.

    A caveat worth stating: SIGTERM does not raise in Python by default, so a run
    killed by a scheduler stays ``running`` unless the project installs a handler.
    Honbu does not install one, because a framework that rewires signal handling
    out from under its host is worse than an occasionally stale state. ``running``
    is resumable for exactly this reason: the next allocation picks up where the
    last one was cut off.

    ``write_cli_txt`` (defaulting to ``project.write_cli_txt``, else ``False``)
    opts in to atomically writing ``cli.txt`` beside ``composed.yaml`` when
    ``argv_text`` is non-empty, so a project never writes into ``config/`` itself.
    It records the invocation that first produced that configuration; later
    invocations sharing it (a resume, say) are recorded in the manifest instead.
    """
    run = _prepare(
        resolution,
        composed=composed,
        hashes=hashes,
        argv_text=argv_text,
        clobber=clobber,
        resume=resume,
        parent=parent,
        allow_config_drift=allow_config_drift,
        config_hash_name=config_hash_name,
        cli_hint=cli_hint,
        project=project,
        write_cli_txt=write_cli_txt,
    )
    manifest = run.manifest

    if not resolution.command.advances_run:
        # The invocation records itself and nothing about the run's state. Two
        # shapes share this branch: a command preparing a run for later work, which
        # leaves it initialized, and an augmenting command, which adds to a run
        # someone else produced. A failed evaluation has not un-trained a run, and
        # recording `failed` would destroy the fact that its artifacts are complete.
        manifest.record_event("invocation:started")
        try:
            yield run
        except BaseException as exc:
            manifest.record_event(
                "invocation:failed", kind=type(exc).__name__, message=str(exc)
            )
            raise
        else:
            manifest.record_event("invocation:finished")
        return

    manifest.record_lifecycle_event("resumed" if resume else "started")
    try:
        yield run
    except (KeyboardInterrupt, SystemExit) as exc:
        manifest.record_failure(
            kind=type(exc).__name__, message=str(exc) or "stopped", interrupted=True
        )
        raise
    except BaseException as exc:
        manifest.record_failure(
            kind=type(exc).__name__, message=str(exc), interrupted=False
        )
        raise
    else:
        manifest.record_outcome(outstanding=run.outstanding_steps())


def _rewrite_minted_run_id(model: Any, *, minted: str, saved: str) -> None:
    """Replace a freshly minted ``run_id`` with ``saved`` in templated fields and leaves."""
    model_type = type(model)
    for path in marked_field_paths(model_type, TemplatedMarker):
        if WILDCARD in path or path == ("runtime", "run_id"):
            continue
        parent: Any = model
        for segment in path[:-1]:
            parent = getattr(parent, segment, None)
            if parent is None:
                break
        if parent is None or not hasattr(parent, path[-1]):
            continue
        value = getattr(parent, path[-1])
        if isinstance(value, str) and minted in value:
            setattr(parent, path[-1], value.replace(minted, saved))

    for block_name in output_block_fields(model_type):
        block = getattr(model, block_name, None)
        if not isinstance(block, OutputBlock):
            continue
        for candidate in vars(block).values():
            if not isinstance(candidate, OutputLeaf):
                continue
            if candidate.dir is None or not isinstance(candidate.dir_template, str):
                continue
            if "runtime.run_id" not in template_value_paths(candidate.dir_template):
                continue
            dir_text = str(candidate.dir)
            if minted in dir_text:
                candidate.dir = Path(dir_text.replace(minted, saved))


def _preserve_resumed_run_id(
    resolution: Resolution,
    manifest: Manifest,
    composed: Mapping[str, Any],
) -> Resolution:
    """Keep the run's recorded ``run_id`` on resume unless explicitly pinned.

    Prevents resuming a deterministic-target run from default configuration from
    minting a fresh random ``run_id`` and allocating a spurious ``config/2/``.
    """
    saved_run_id = (manifest.data.get("identities") or {}).get("run_id")
    if saved_run_id is None:
        return resolution
    runtime_composed = composed.get("runtime")
    authored_run_id = (
        runtime_composed.get("run_id") if isinstance(runtime_composed, Mapping) else None
    )
    # Respect an explicit literal override (e.g. runtime.run_id=custom), while
    # preserving the recorded run_id when omitted or still a template string.
    if authored_run_id is not None and "{" not in str(authored_run_id):
        return resolution
    if not (
        hasattr(resolution.portable, "runtime")
        and hasattr(resolution.portable.runtime, "run_id")
    ):
        return resolution
    minted = resolution.portable.runtime.run_id
    if minted == saved_run_id:
        return resolution
    portable = resolution.portable.model_copy(deep=True)
    portable.runtime.run_id = saved_run_id
    config = resolution.config.model_copy(deep=True)
    config.runtime.run_id = saved_run_id
    if isinstance(minted, str) and minted and isinstance(saved_run_id, str):
        _rewrite_minted_run_id(portable, minted=minted, saved=saved_run_id)
        _rewrite_minted_run_id(config, minted=minted, saved=saved_run_id)
    return replace(resolution, portable=portable, config=config)


def _prepare(
    resolution: Resolution,
    *,
    composed: Mapping[str, Any],
    hashes: HashRegistry | None,
    argv_text: str,
    clobber: bool,
    resume: bool,
    parent: Mapping[str, Any] | None,
    allow_config_drift: bool,
    config_hash_name: str | None,
    cli_hint: str | None,
    project: ProjectSpec | None,
    write_cli_txt: bool | None = None,
) -> Run:
    """Everything both entry points do: target, manifest, bundle, invocation."""
    command = resolution.command
    if resolution.target is None:
        raise RefusalError(
            f"{command.invocation} declares no target, so it has no run to open"
        )
    if clobber and resume:
        raise RefusalError("clobber and resume are mutually exclusive; choose one")
    if command.mode == "augment" and resume:
        raise RefusalError(
            f"{command.invocation} is an augmenting command and cannot use resume=True"
        )

    resolved_hashes = (
        hashes
        if hashes is not None
        else (project.hashes if project is not None else HashRegistry([]))
    )
    hash_name = (
        config_hash_name
        if config_hash_name is not None
        else (project.config_hash_name if project is not None else CONFIG_HASH_NAME)
    )

    run_dir = resolution.target
    containment = _containment_root(resolution)
    warnings = list(resolution.warnings)

    if command.mode == "augment":
        warnings.extend(
            prepare_scope(
                run_dir,
                _scope_paths_for(resolution, command.scope),
                containment_root=containment,
                clobber=clobber,
                cli_hint=cli_hint,
            )
        )
        manifest = Manifest.load(run_dir)
    elif resume:
        existing = read_existing_manifest(run_dir)
        if existing is None:
            raise RefusalError(f"nothing to resume in {run_dir}")
        manifest = Manifest.load(run_dir)
        state = manifest.state
        if state not in RESUMABLE_STATES:
            raise RefusalError(
                f"cannot resume a {state} run in {run_dir}; start a fresh run from "
                f"{run_dir / CONFIG_DIRNAME / COMPOSED_NAME}"
            )
        if not allow_config_drift:
            recorded = (manifest.data.get("hashes") or {}).get(hash_name)
            recorded_value = (
                recorded.get("value") if isinstance(recorded, Mapping) else None
            )
            current_value = resolution.digests.get(hash_name)
            if (
                recorded_value is not None
                and current_value is not None
                and recorded_value != current_value
            ):
                raise RefusalError(
                    f"cannot resume {run_dir}: behavioral {hash_name} changed "
                    f"({recorded_value} -> {current_value}). Fork from this run "
                    "(--fork-from) to start a new run with lineage, clobber "
                    "(--clobber) to replace it, or pass allow_config_drift=True."
                )
        resolution = _preserve_resumed_run_id(resolution, manifest, composed)
    else:
        run_dir, target_warnings = prepare_target(
            run_dir,
            containment_root=containment,
            clobber=clobber,
            cli_hint=cli_hint,
        )
        warnings.extend(target_warnings)
        manifest = Manifest.create(
            run_dir, command=command.name, identities=resolution.identities
        )

    index, is_new = manifest.config_index_for(resolved_digest(resolution))
    config_dir = config_dir_for(run_dir, index)
    if is_new or not (config_dir / RESOLVED_NAME).is_file():
        write_bundle(config_dir, composed=composed, resolution=resolution)
    wants_cli_txt = (
        write_cli_txt
        if write_cli_txt is not None
        else (project.write_cli_txt if project is not None else False)
    )
    if wants_cli_txt and argv_text.strip():
        cli_path = config_dir / CLI_TXT_NAME
        if is_new or not cli_path.is_file():
            atomic_write_text(cli_path, argv_text.rstrip("\n") + "\n")

    preserve_existing = command.mode == "augment"
    existing_hashes = manifest.data["hashes"]
    for name, entry in resolution.hashes.items():
        if preserve_existing and name in existing_hashes:
            continue
        manifest.record_hash(
            name, entry.value, version=entry.version, provenance=entry.provenance
        )

    invocation = manifest.record_invocation(
        command=command.name,
        argv=argv_text,
        config_index=index,
        config_hash=resolution.digests.get(hash_name),
    )
    if parent is not None:
        manifest.record_parent(**dict(parent))

    return Run(
        resolution=resolution,
        manifest=manifest,
        run_dir=run_dir,
        config_dir=config_dir,
        hashes=resolved_hashes,
        invocation=invocation,
        resuming=resume,
        clobber=clobber,
        warnings=tuple(warnings),
        _completed=manifest.satisfied_steps(),
    )


def _containment_root(resolution: Resolution) -> Path:
    spec = resolution.command.target
    assert spec is not None  # open_run refused a targetless command already
    current: Any = resolution.config
    for segment in spec.root.split("."):
        current = getattr(current, segment)
    return Path(current).resolve()


def _scope_paths_for(resolution: Resolution, scope: Sequence[str]) -> tuple[Path, ...]:
    base = (
        resolution.target.resolve()
        if resolution.command.mode == "augment" and resolution.target is not None
        else _containment_root(resolution)
    )
    return tuple(anchor(path, base=base) for path in scope_dirs(resolution.config, scope))


def bundle_bytes(resolution: Resolution) -> bytes:
    """Exposed for a project asserting that two resolutions are the same run."""
    return canonical_bytes(resolution.portable.model_dump(mode="json"))
