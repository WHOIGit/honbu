"""Check physical ownership of sweep output directories before writing or dispatch."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from itertools import chain
from operator import attrgetter
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from honbu.core.blocks import OutputBlock, OutputLeaf
from honbu.core.targets import MANIFEST_NAME
from honbu.errors import RefusalError
from honbu.flow.commands import CommandSpec
from honbu.flow.resolve import Resolution, absolute_output_view
from honbu.flow.run import CONFIG_DIRNAME, RESOLVED_NAME, scope_dirs


def writable_dirs(config: BaseModel, command: CommandSpec) -> Iterator[Path]:
    """Enabled output leaves and declared write scopes in the absolute view."""
    for target in (command.target, command.augment_target):
        if target is None:
            continue
        parent, _, _ = target.resolved.rpartition(".")
        block = attrgetter(parent)(config) if parent else config
        if isinstance(block, OutputBlock):
            for leaf in vars(block).values():
                if isinstance(leaf, OutputLeaf) and leaf.enabled and leaf.dir is not None:
                    yield leaf.dir
    yield from scope_dirs(config, command.scope)
    for step in command.steps:
        yield from scope_dirs(config, step.scope, enabled_only=True)


def _saved_dirs(run_dir: Path, command: CommandSpec, root_type: type[BaseModel]) -> Iterator[Path]:
    # Past invocations may have added outputs under another config index.
    folder = run_dir / CONFIG_DIRNAME
    snapshots = (p for p in folder.glob(f"*/{RESOLVED_NAME}") if p.parent.name.isdecimal())
    for snapshot in chain((folder / RESOLVED_NAME,), snapshots):
        try:
            stored = root_type.model_validate(
                yaml.load(
                    snapshot.read_bytes(), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)
                )
            )
        except (OSError, yaml.YAMLError, ValidationError) as exc:
            raise RefusalError(f"cannot verify sweep child outputs at {snapshot}: {exc}") from exc
        yield from writable_dirs(absolute_output_view(stored, command, target=run_dir), command)


def _symlinks(path: Path) -> Iterator[Path]:
    for part in (path, *path.parents):
        if part.is_symlink():
            yield part.parent.resolve() / part.name


def validate_child_outputs(
    *,
    root_type: type[BaseModel],
    command: CommandSpec,
    previous: Iterable[Path],
    planned: Iterable[Resolution] = (),
    reserved: Iterable[Path] = (),
    reserved_outputs: Callable[[Path], Iterable[Path]] | None = None,
    replay: Resolution | None = None,
) -> frozenset[Path]:
    """A child's run, leaves and step scopes must be disjoint from every other owner's."""
    configs: dict[Path, BaseModel | None] = dict.fromkeys(previous)
    for resolution in planned:
        assert resolution.target is not None
        configs[resolution.target] = resolution.config

    claims: list[tuple[Path, Path | None]] = [(path, None) for path in reserved]
    for run_dir, config in configs.items():
        if reserved_outputs is not None:
            claims.extend((p, None) for p in reserved_outputs(run_dir))
        claims.append((run_dir, run_dir))
        if (run_dir / MANIFEST_NAME).is_file():
            claims.extend((path, run_dir) for path in _saved_dirs(run_dir, command, root_type))
        elif config is not None:
            claims.extend((path, run_dir) for path in writable_dirs(config, command))

    # Ancestors are processed before descendants. Membership tests cost one
    # lookup per path component, even when a sweep has thousands of siblings.
    links: set[tuple[Path, Path | None]] = set()
    physical = []
    for path, owner in set(claims):
        physical.append((path.resolve(), owner))
        links.update((link, owner) for link in _symlinks(path))

    owners: dict[Path, Path | None] = {}
    for path, owner in sorted(physical, key=lambda claim: len(claim[0].parts)):
        for ancestor in (path, *path.parents):
            if ancestor in owners and owners[ancestor] != owner:
                other = owners[ancestor]
                raise RefusalError(
                    f"sweep output directories overlap: {path} ({owner or 'sweep output'}) "
                    f"and {ancestor} ({other or 'sweep output'}). Give each child "
                    "its own run directory and writable output paths."
                )
        owners[path] = owner
    if replay is not None:
        assert replay.target is not None
        target = replay.target.resolve()
        child = owners.get(target)
        if child is None or child.resolve() != target:
            raise RefusalError(f"sweep index does not own the replayed child at {target}")
        for path in writable_dirs(replay.config, command):
            links.update((link, child) for link in _symlinks(path))
            path = path.resolve()
            if not any(owners.get(p) == child for p in (path, *path.parents)):
                raise RefusalError(
                    f"sweep child {target} cannot replay with unassigned writable output {path}. "
                    "Configure external child outputs when preparing the sweep."
                )
    # A link itself can be removed when another child clears its directory.
    # Multiple children may safely traverse a common link outside their scopes.
    for link, owner in links:
        for parent in link.parents:
            if parent in owners and owners[parent] != owner:
                raise RefusalError(
                    f"sweep output directories overlap: {parent} contains output symlink {link}"
                )

    return frozenset(path for path, owner in chain(owners.items(), links) if owner is not None)
