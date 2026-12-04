"""Passive project declaration bundle (D1, D19).

Eliminates repeating ``(root_type, compose_spec, hashes, templates,
config_hash_name)`` across dozens of call sites without introducing inversion of
control or CLI coupling. Every Honbu operation accepts ``project=PROJECT`` as an
optional convenience alongside direct keyword arguments.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from honbu.core.blocks import CONFIG_HASH_NAME, validate_root_contract
from honbu.core.hashes import HashRegistry, validate_identity_fields
from honbu.core.markers import _direct_models, check_field_path
from honbu.errors import DeclarationError
from honbu.core.templates import TemplateRegistry
from honbu.flow.compose import ComposeSpec


@dataclass(frozen=True)
class ProjectSpec:
    """Passive frozen bundle of a project's shared Honbu declarations.

    Runs :func:`~honbu.core.blocks.validate_root_contract` and
    :func:`~honbu.core.hashes.validate_identity_fields` on construction so schema
    and identity mistakes fail at import time. Holds no command callbacks, owns
    no CLI parser, and never invokes project code.
    """

    root_type: type[BaseModel]
    compose_spec: ComposeSpec
    hashes: HashRegistry = field(default_factory=lambda: HashRegistry([]))
    templates: TemplateRegistry | None = None
    config_hash_name: str = CONFIG_HASH_NAME
    #: Opt in to ``open_run`` writing ``config/cli.txt`` for CLI invocations.
    write_cli_txt: bool = False

    def __post_init__(self) -> None:
        validate_root_contract(self.root_type)
        validate_identity_fields(self.root_type, self.hashes)
        _validate_group_paths(self.root_type, self.compose_spec)


def _validate_group_paths(root_type: type[BaseModel], spec: ComposeSpec) -> None:
    """Every declared group path must name a block-typed field of the root schema."""
    for path, key in spec.group_paths.items():
        if not isinstance(key, str) or not key.strip():
            raise DeclarationError(
                f"ComposeSpec.group_paths[{path!r}] must be a non-empty Hydra group key"
            )
        problem = check_field_path(root_type, path)
        if problem is not None:
            raise DeclarationError(
                f"ComposeSpec.group_paths declares {path!r}, which is not a field of "
                f"{root_type.__name__}: {problem.message}"
            )
        owner: Any = root_type
        *parents, leaf = path.split(".")
        for segment in parents:  # check_field_path confirmed each is one submodel
            owner = _direct_models(owner.model_fields[segment].annotation)[0]
        models = _direct_models(owner.model_fields[leaf].annotation)
        if not models:
            raise DeclarationError(
                f"ComposeSpec.group_paths declares {path!r}, which is not a block-typed "
                f"field of {root_type.__name__}; a group fills a block"
            )
