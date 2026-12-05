"""Core: the decisions, asserted.

Every test here corresponds to a decision taken during design review. A failure
means a decision was reversed, not merely that code broke.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

import pytest
from pydantic import Field, StringConstraints, ValidationError, model_validator

from honbu import (
    CONTENT_DIGEST,
    DEFER,
    ByteHash,
    CanonicalizationError,
    DeclarationError,
    Deferred,
    DisabledToggle,
    FannedHash,
    FieldHash,
    FromHash,
    HashRegistry,
    PortablePath,
    RefusalError,
    ResolvedString,
    SourceHash,
    StrictModel,
    TemplateError,
    Toggle,
    ToggleBlock,
    backend_kwargs,
    project_fields,
    unmarked_path_fields,
    validate_identity_fields,
)
from honbu.core import (
    MANIFEST_NAME,
    DerivedMarker,
    PathMarker,
    TemplateContext,
    TemplateFunctionSpec,
    TemplateRegistry,
    atomic_write_text,
    canonical_bytes,
    check_field_path,
    collect_toggle_warnings,
    excluded_source_paths,
    hash_source,
    marked_field_paths,
    prepare_scope,
    prepare_target,
    read_hash_entries,
    render_template,
    sanitize_path_component,
    sanitization_warning,
    verify_hash_entries,
    write_hash_entries,
)
from honbu.core.hashes import declared_path_exists

# --------------------------------------------------------------------------- #
# schemas used across the tests
# --------------------------------------------------------------------------- #


class TargetBlock(StrictModel):
    kind: Literal["classification"] = "classification"
    manifest: PortablePath | None = None


class DataBlock(StrictModel):
    root: PortablePath
    targets: dict[str, TargetBlock] = Field(default_factory=dict)


class RuntimeBlock(StrictModel):
    seed: int = 0
    run_id: str = "{:coolname}"
    config_hash: ResolvedString = None


class TrainingBlock(StrictModel):
    epochs: int = 10
    patience: int | Deferred = DEFER


class Root(StrictModel):
    name: str
    runtime: RuntimeBlock = Field(default_factory=RuntimeBlock)
    data: DataBlock
    training: TrainingBlock = Field(default_factory=TrainingBlock)


def make_root(**overrides) -> Root:
    payload = {"name": "exp", "data": {"root": "/data/set"}} | overrides
    return Root.model_validate(payload)


def context() -> TemplateContext:
    return TemplateContext(
        now_local=datetime(2026, 8, 25, 14, 30, 0),
        now_utc=datetime(2026, 8, 25, 18, 30, 0, tzinfo=timezone.utc),
        seed="0123456789abcdef",
        extras={"source_run_dir": "/runs/prior"},
    )


# --------------------------------------------------------------------------- #
# canonical encoding
# --------------------------------------------------------------------------- #


def test_authored_order_is_irrelevant():
    assert hash_source({"a": 1, "b": 2}) == hash_source({"b": 2, "a": 1})


def test_negative_zero_folds():
    assert hash_source({"x": -0.0}) == hash_source({"x": 0.0})


def test_float_quantizes_to_twelve_significant_digits():
    assert canonical_bytes({"x": 0.1 + 0.2}) == canonical_bytes({"x": 0.3})


def test_int_and_float_stay_distinct():
    assert hash_source({"x": 1}) != hash_source({"x": 1.0})


def test_bool_and_int_stay_distinct():
    assert hash_source({"x": True}) != hash_source({"x": 1})


def test_unicode_is_raw_utf8_and_unnormalized():
    composed = unicodedata.normalize("NFC", "cafe\u0301")
    decomposed = unicodedata.normalize("NFD", "cafe\u0301")
    assert composed != decomposed
    assert canonical_bytes({"n": composed}) == b'{"n":"caf\xc3\xa9"}'
    # No NFC pass: a digest means "these bytes", so two renderings of one glyph
    # are two identities. Pinned deliberately rather than by accident.
    assert hash_source({"n": composed}) != hash_source({"n": decomposed})


def test_non_finite_is_refused_with_its_path():
    with pytest.raises(CanonicalizationError, match=r"a\.b: non-finite"):
        canonical_bytes({"a": {"b": math.inf}})


def test_non_string_key_is_refused_not_coerced():
    with pytest.raises(CanonicalizationError, match="not str"):
        canonical_bytes({"m": {1: "a"}})


def test_unencodable_type_names_the_path():
    with pytest.raises(CanonicalizationError, match=r"rows\.1\.when: date"):
        canonical_bytes({"rows": [{}, {"when": datetime(2026, 1, 1).date()}]})


def test_set_is_refused_because_it_has_no_canonical_order():
    with pytest.raises(CanonicalizationError, match="set is not canonically encodable"):
        canonical_bytes({"x": {1, 2}})


def test_pinned_tricky_tree_digest():
    """Pinned cross-project canonical JSON bytes and SHA-256 digest (spec 1.2 / 7.9)."""
    tree = {
        "z_nested": {"b": -0.0, "a": 0.1 + 0.2, "precise": 1.234567890123456},
        "a_unicode": "caf\u00e9 \u672c\u90e8",
        "m_seq": [1, True, False, None, [0.0, -0.0, {"k": "v"}]],
    }
    expected_bytes = (
        b'{"a_unicode":"caf\xc3\xa9 \xe6\x9c\xac\xe9\x83\xa8",'
        b'"m_seq":[1,true,false,null,[0.0,0.0,{"k":"v"}]],'
        b'"z_nested":{"a":0.3,"b":0.0,"precise":1.23456789012}}'
    )
    assert canonical_bytes(tree) == expected_bytes
    assert (
        hash_source(tree)
        == "sha256:0b1ae6ef14e72996abcc79b9a984e196d7c7797905ab511f1fc94cddde7c5822"
    )


# --------------------------------------------------------------------------- #
# model base
# --------------------------------------------------------------------------- #


def test_unknown_field_is_refused():
    with pytest.raises(ValidationError):
        Root.model_validate({"name": "e", "data": {"root": "/d"}, "typo": 1})


def test_assignment_is_validated():
    root = make_root()
    with pytest.raises(ValidationError):
        root.training.epochs = "many"


def test_invalid_default_is_caught_for_callers_who_never_override_it():
    class Bad(StrictModel):
        ratio: float = Field(default=1.5, ge=0.0, lt=1.0)

    with pytest.raises(ValidationError):
        Bad()


def test_whitespace_is_stripped_but_a_field_can_opt_out():
    class Block(StrictModel):
        name: str
        separator: Annotated[str, StringConstraints(strip_whitespace=False)] = " | "

    block = Block(name="  exp  ", separator=" | ")
    assert block.name == "exp"
    assert block.separator == " | "


def test_non_finite_survives_the_dump_so_the_encoder_can_refuse_it():
    class Block(StrictModel):
        x: float

    dumped = Block(x=math.inf).model_dump(mode="json")
    assert dumped["x"] == math.inf  # not None, which exclude_none would drop
    with pytest.raises(CanonicalizationError):
        canonical_bytes(dumped)


def test_deferred_knobs_are_omitted_from_backend_arguments():
    assert backend_kwargs(TrainingBlock()) == {"epochs": 10}
    assert backend_kwargs(TrainingBlock(patience=5)) == {"epochs": 10, "patience": 5}


def test_deferring_and_pinning_are_different_runs():
    assert hash_source(TrainingBlock().model_dump(mode="json")) != hash_source(
        TrainingBlock(patience=100).model_dump(mode="json")
    )


# --------------------------------------------------------------------------- #
# markers and walkers
# --------------------------------------------------------------------------- #


def test_marker_walk_emits_a_container_step():
    paths = marked_field_paths(Root, PathMarker)
    assert ("data", "root") in paths
    assert ("data", "targets", "*", "manifest") in paths


def test_derived_fields_are_excluded_from_sources():
    assert ("runtime", "config_hash") in marked_field_paths(Root, DerivedMarker)


def test_unmarked_path_guard_finds_a_bare_path_field():
    class Sloppy(StrictModel):
        good: PortablePath | None = None
        bad: Path | None = None

    assert unmarked_path_fields(Sloppy) == (("bad",),)


def test_paths_inside_containers_do_not_reach_a_digest():
    """The bug the WILDCARD exists for: exclusion used to silently miss containers."""
    left = make_root(data={"root": "/a", "targets": {"t": {"manifest": "/x/1.csv"}}})
    right = make_root(data={"root": "/b", "targets": {"t": {"manifest": "/y/2.csv"}}})
    declaration = FieldHash(name="config_hash", include=["name", "data", "training"])
    registry = HashRegistry([declaration], root_type=Root)
    assert (
        registry.compute({"config": left}).entries["config_hash"].value
        == registry.compute({"config": right}).entries["config_hash"].value
    )


def test_excluded_source_paths_covers_both_markers():
    paths = excluded_source_paths(Root)
    assert ("data", "root") in paths
    assert ("runtime", "config_hash") in paths


# --------------------------------------------------------------------------- #
# path portability
# --------------------------------------------------------------------------- #


def test_colons_are_sanitized_on_every_platform():
    assert sanitize_path_component("p2:multihead") == "p2_multihead"


def test_reserved_device_stems_are_altered():
    assert sanitize_path_component("NUL") == "_NUL"
    assert sanitize_path_component("com1.txt") == "_com1.txt"


def test_trailing_dots_and_spaces_are_dropped():
    assert sanitize_path_component("run. ") == "run"


def test_sanitization_is_reported():
    assert sanitization_warning("a:b", "a_b") is not None
    assert sanitization_warning("ab", "ab") is None


# --------------------------------------------------------------------------- #
# templates
# --------------------------------------------------------------------------- #


def test_invocation_namespace_renders_clock_and_fresh_identity():
    root = make_root()
    values = root.model_dump(mode="json", exclude_none=True)
    result = render_template(
        "{name}/{:timestamp}_{:coolname}",
        values,
        context=context(),
        registry=TemplateRegistry(),
    )
    assert re.fullmatch(r"exp/2026-08-25_14-30-00_[a-z]+-[a-z]+", result.text)


def test_utc_token_is_marked_as_utc():
    result = render_template(
        "{:timestamp_utc}", {}, context=context(), registry=TemplateRegistry()
    )
    assert result.text == "2026-08-25_18-30-00Z"


def test_a_token_is_stable_within_one_render():
    result = render_template(
        "{:coolname}/{:coolname}", {}, context=context(), registry=TemplateRegistry()
    )
    first, _, second = result.text.partition("/")
    assert first == second


def test_deterministic_identity_from_a_value_is_stable_across_invocations():
    values = {"runtime": {"config_hash": "sha256:abc"}}
    kwargs = {"registry": TemplateRegistry()}
    first = render_template("{runtime.config_hash:coolname}", values, context=context(), **kwargs)
    second = render_template("{runtime.config_hash:coolname}", values, context=context(), **kwargs)
    assert first.text == second.text


def test_unknown_value_raises_instead_of_producing_a_plausible_name():
    with pytest.raises(TemplateError, match="unknown value 'runtime.config_hashh'"):
        render_template(
            "{runtime.config_hashh:coolname}", {}, context=context(), registry=TemplateRegistry()
        )


def test_unregistered_function_raises():
    with pytest.raises(TemplateError, match="unknown function 'nope'"):
        render_template("{:nope}", {}, context=context(), registry=TemplateRegistry())


def test_non_scalar_is_refused():
    values = make_root().model_dump(mode="json", exclude_none=True)
    with pytest.raises(TemplateError, match="not a scalar"):
        render_template("{training}", values, context=context(), registry=TemplateRegistry())


def test_bool_renders():
    result = render_template(
        "{flag}", {"flag": True}, context=context(), registry=TemplateRegistry()
    )
    assert result.text == "True"


def test_substituted_values_are_sanitized_and_warned_about():
    result = render_template(
        "{name}", {"name": "p2:multihead"}, context=context(), registry=TemplateRegistry()
    )
    assert result.text == "p2_multihead"
    assert result.warnings


def test_path_marked_fields_keep_their_separators():
    result = render_template(
        "{data.root}/x",
        {"data": {"root": "/data/set"}},
        context=context(),
        registry=TemplateRegistry(),
        path_fields=frozenset({"data.root"}),
    )
    assert result.text == "/data/set/x"


def test_whole_path_functions_keep_their_separators():
    result = render_template(
        "{:source_run_dir}/exports", {}, context=context(), registry=TemplateRegistry()
    )
    assert result.text == "/runs/prior/exports"


def test_override_policy_belongs_to_the_project():
    with pytest.raises(ValueError, match="does not allow overrides"):
        TemplateRegistry(allow_override=False).register(
            TemplateFunctionSpec("slug", lambda ctx, v: "x")
        )
    permissive = TemplateRegistry(allow_override=True)
    permissive.register(TemplateFunctionSpec("slug", lambda ctx, v: "x"))
    assert permissive.get("slug").function(context(), "anything") == "x"


# --------------------------------------------------------------------------- #
# hash declarations and artifacts
# --------------------------------------------------------------------------- #


def test_declared_path_typo_fails_at_registry_construction():
    with pytest.raises(DeclarationError, match="trainng"):
        HashRegistry([FieldHash(name="config_hash", include=["trainng"])], root_type=Root)


def test_declared_paths_do_not_reach_inside_containers():
    assert declared_path_exists(Root, "data.root")
    assert not declared_path_exists(Root, "data.targets.kind")


def test_command_scoped_include_narrows_the_source():
    declaration = FieldHash(
        name="config_hash",
        include={"train": ["name", "training"], "inspect": ["name"]},
    )
    registry = HashRegistry([declaration], root_type=Root)
    root = make_root()
    train = registry.compute({"config": root, "command": "train"})
    inspect = registry.compute({"config": root, "command": "inspect"})
    assert set(train.entries["config_hash"].source) == {"name", "training"}
    assert train.entries["config_hash"].value != inspect.entries["config_hash"].value


def test_config_identity_carries_no_version_token():
    registry = HashRegistry([FieldHash(name="config_hash", include=["name"])], root_type=Root)
    entry = registry.compute({"config": make_root()}).entries["config_hash"]
    assert entry.version is None
    assert "version" not in entry.source


def test_source_hash_takes_its_version_from_the_source_it_hashed():
    declaration = SourceHash(
        name="target_schema_hash",
        build=lambda ctx: {"version": "2", "box_format": "xyxy"},
        provenance="constant",
    )
    entry = HashRegistry([declaration]).compute({}).entries["target_schema_hash"]
    assert entry.version == "2"
    assert entry.provenance == "constant"


def test_source_hash_without_a_version_is_a_declaration_error():
    declaration = SourceHash(name="bad", build=lambda ctx: {"a": 1})
    with pytest.raises(DeclarationError, match="must declare a version"):
        HashRegistry([declaration]).compute({})


def test_absent_inputs_defer_rather_than_fail(tmp_path):
    declarations = [
        SourceHash(name="dataset_hash", build=lambda ctx: None, reads_inputs=True),
        ByteHash(name="checkpoint_hash", locate=lambda ctx: None),
        FieldHash(name="config_hash", include=["name"]),
    ]
    result = HashRegistry(declarations, root_type=Root).compute(
        {"config": make_root()}, input_reading=True
    )
    assert set(result.deferred) == {"dataset_hash", "checkpoint_hash"}
    assert set(result.entries) == {"config_hash"}


def test_byte_hash_has_no_source_and_is_unverifiable(tmp_path):
    blob = tmp_path / "weights.pt"
    blob.write_bytes(b"weights")
    declaration = ByteHash(name="checkpoint_hash", locate=lambda ctx: blob)
    entries = HashRegistry([declaration]).compute({}, input_reading=True).entries
    assert entries["checkpoint_hash"].source is None
    assert verify_hash_entries(entries) == {"checkpoint_hash": None}


def test_artifacts_round_trip_and_verify(tmp_path):
    declarations = [
        FieldHash(name="config_hash", include=["name", "training"]),
        SourceHash(name="target_schema_hash", build=lambda ctx: {"version": "2", "a": 1}),
    ]
    registry = HashRegistry(declarations, root_type=Root)
    entries = registry.compute({"config": make_root()}).entries
    write_hash_entries(tmp_path, entries)

    assert (tmp_path / "hashes" / "config_hash.json").is_file()
    reloaded = read_hash_entries(tmp_path)
    assert reloaded == entries
    assert verify_hash_entries(reloaded) == {"config_hash": True, "target_schema_hash": True}


def test_a_tampered_source_fails_verification(tmp_path):
    registry = HashRegistry([FieldHash(name="config_hash", include=["name"])], root_type=Root)
    entries = registry.compute({"config": make_root()}).entries
    tampered = {"config_hash": entries["config_hash"].model_copy(update={"source": {"name": "x"}})}
    assert verify_hash_entries(tampered) == {"config_hash": False}


# --------------------------------------------------------------------------- #
# atomic writes
# --------------------------------------------------------------------------- #


def test_atomic_write_replaces_and_leaves_no_residue(tmp_path):
    target = tmp_path / "run_manifest.json"
    atomic_write_text(target, "first")
    atomic_write_text(target, "second")
    assert target.read_text() == "second"
    assert [p.name for p in tmp_path.iterdir()] == ["run_manifest.json"]


def test_a_failed_write_leaves_the_previous_artifact_intact(tmp_path, monkeypatch):
    target = tmp_path / "manifest.json"
    atomic_write_text(target, "original")

    import honbu.core.io as io_module

    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(io_module.os, "replace", explode)
    with pytest.raises(OSError):
        atomic_write_text(target, "replacement")
    assert target.read_text() == "original"
    assert [p.name for p in tmp_path.iterdir()] == ["manifest.json"]


# --------------------------------------------------------------------------- #
# collision-safe targets
# --------------------------------------------------------------------------- #


def test_a_target_outside_the_containment_root_is_refused(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    with pytest.raises(RefusalError, match="outside its containment root"):
        prepare_target(tmp_path / "elsewhere", containment_root=root)


def test_the_containment_root_itself_is_refused(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    with pytest.raises(RefusalError, match="containment root itself"):
        prepare_target(root, containment_root=root)


def test_an_empty_target_is_fine(tmp_path):
    root = tmp_path / "runs"
    target, warnings = prepare_target(root / "exp" / "a", containment_root=root)
    assert target.is_dir()
    assert not warnings


def test_a_non_empty_target_is_refused_and_describes_the_occupant(tmp_path):
    root = tmp_path / "runs"
    target = root / "exp" / "a"
    target.mkdir(parents=True)
    (target / MANIFEST_NAME).write_text(
        '{"state": "failed", "command": ["train"],'
        ' "identities": {"config_id": "brave-otter"}}'
    )
    with pytest.raises(RefusalError, match="holds failed train run"):
        prepare_target(target, containment_root=root)


def test_the_occupant_description_carries_progress_and_best(tmp_path):
    """The refusal must give a human enough to decide without opening the file.

    This replaced --force: a second flag added ceremony, a good description adds
    information.
    """
    root = tmp_path / "runs"
    target = root / "exp" / "a"
    target.mkdir(parents=True)
    (target / MANIFEST_NAME).write_text(
        '{"state": "completed", "command": ["train"], "progress": {"epoch": 40},'
        ' "best": {"metrics": {"map50": 0.613}}}'
    )
    with pytest.raises(RefusalError) as caught:
        prepare_target(target, containment_root=root)
    message = str(caught.value)
    assert "completed train run" in message
    assert "40 epochs" in message
    assert "map50 0.613" in message


def test_clobber_clears_a_run_but_keeps_the_directory(tmp_path):
    root = tmp_path / "runs"
    target = root / "exp" / "a"
    (target / "checkpoints").mkdir(parents=True)
    (target / MANIFEST_NAME).write_text('{"state": "failed"}')
    inode = target.stat().st_ino
    cleared, _ = prepare_target(target, containment_root=root, clobber=True)
    assert list(cleared.iterdir()) == []
    assert cleared.stat().st_ino == inode


def test_clobbering_a_completed_run_no_longer_needs_a_second_flag(tmp_path):
    """--force is gone. It never fired under a timestamped template and fired on
    every deliberate re-run under a deterministic one."""
    root = tmp_path / "runs"
    target = root / "exp" / "a"
    target.mkdir(parents=True)
    (target / MANIFEST_NAME).write_text('{"state": "completed", "command": ["train"]}')
    cleared, _ = prepare_target(target, containment_root=root, clobber=True)
    assert list(cleared.iterdir()) == []


def test_case_colliding_sibling_warns(tmp_path):
    root = tmp_path / "runs"
    (root / "Exp").mkdir(parents=True)
    _, warnings = prepare_target(root / "exp", containment_root=root)
    assert any("differ only in case" in warning for warning in warnings)


# --------------------------------------------------------------------------- #
# augmenting an existing run
# --------------------------------------------------------------------------- #


def _seed_run(root: Path) -> Path:
    run_dir = root / "exp" / "a"
    (run_dir / "checkpoints").mkdir(parents=True)
    (run_dir / "checkpoints" / "last.pt").write_text("weights")
    (run_dir / MANIFEST_NAME).write_text('{"state": "completed", "command": ["train"]}')
    return run_dir


def test_augmenting_requires_an_existing_run(tmp_path):
    root = tmp_path / "runs"
    (root / "exp" / "a").mkdir(parents=True)
    with pytest.raises(RefusalError, match="holds no manifest.json"):
        prepare_scope(root / "exp" / "a", (), containment_root=root)


def test_clobbering_a_leaf_cannot_reach_the_rest_of_the_run(tmp_path):
    """The whole reason scope is declared rather than flagged: rewriting figures
    must not be able to delete checkpoints."""
    root = tmp_path / "runs"
    run_dir = _seed_run(root)
    figures = run_dir / "figures"
    figures.mkdir()
    (figures / "old.png").write_text("stale")

    prepare_scope(run_dir, (figures,), containment_root=root, clobber=True)

    assert list(figures.iterdir()) == []
    assert (run_dir / "checkpoints" / "last.pt").read_text() == "weights"
    assert (run_dir / MANIFEST_NAME).is_file()


def test_a_non_empty_leaf_is_refused_without_clobber(tmp_path):
    root = tmp_path / "runs"
    run_dir = _seed_run(root)
    figures = run_dir / "figures"
    figures.mkdir()
    (figures / "old.png").write_text("stale")
    with pytest.raises(RefusalError, match="not empty"):
        prepare_scope(run_dir, (figures,), containment_root=root)


def test_a_leaf_outside_the_containment_root_is_still_refused(tmp_path):
    root = tmp_path / "runs"
    run_dir = _seed_run(root)
    with pytest.raises(RefusalError, match="outside its containment root"):
        prepare_scope(run_dir, (tmp_path / "elsewhere",), containment_root=root)


# --------------------------------------------------------------------------- #
# fanned-out hashes
# --------------------------------------------------------------------------- #


def _head_sources(ctx):
    """dojo's per-head identity: one entry per key in model.heads."""
    return {
        name: {"version": "1", "head": name, "classes": spec["classes"]}
        for name, spec in ctx["heads"].items()
    }


def test_a_fanned_declaration_yields_one_entry_per_key():
    registry = HashRegistry([FannedHash(name="head_hash", build=_head_sources)])
    result = registry.compute(
        {"heads": {"dorsal": {"classes": 3}, "caudal": {"classes": 5}}}
    )
    assert set(result.entries) == {"head_hash.dorsal", "head_hash.caudal"}
    assert result.entries["head_hash.dorsal"].key == "dorsal"
    assert result.entries["head_hash.dorsal"].name == "head_hash"


def test_fanned_entries_differ_by_their_own_source():
    registry = HashRegistry([FannedHash(name="head_hash", build=_head_sources)])
    entries = registry.compute(
        {"heads": {"dorsal": {"classes": 3}, "caudal": {"classes": 5}}}
    ).entries
    assert entries["head_hash.dorsal"].value != entries["head_hash.caudal"].value


def test_a_sequence_fans_out_by_index():
    registry = HashRegistry(
        [FannedHash(name="stage_hash", build=lambda ctx: [{"version": "1", "n": 0},
                                                          {"version": "1", "n": 1}])]
    )
    assert set(registry.compute({}).entries) == {"stage_hash.0", "stage_hash.1"}


def test_each_fanned_entry_gets_its_own_artifact(tmp_path):
    registry = HashRegistry([FannedHash(name="head_hash", build=_head_sources)])
    result = registry.compute({"heads": {"dorsal": {"classes": 3}, "caudal": {"classes": 5}}})
    write_hash_entries(tmp_path, result.entries)
    written = sorted(p.name for p in (tmp_path / "hashes").iterdir())
    assert written == ["head_hash.caudal.json", "head_hash.dorsal.json"]

    read_back = read_hash_entries(tmp_path)
    assert set(read_back) == set(result.entries)
    assert all(verify_hash_entries(read_back).values())


def test_a_fanned_key_is_sanitized_into_its_filename(tmp_path):
    registry = HashRegistry(
        [FannedHash(name="head_hash", build=lambda ctx: {"a/b": {"version": "1"}})]
    )
    write_hash_entries(tmp_path, registry.compute({}).entries)
    assert [p.name for p in (tmp_path / "hashes").iterdir()] == ["head_hash.a_b.json"]


def test_keys_that_sanitize_alike_are_refused_rather_than_overwriting(tmp_path):
    """Silently overwriting would leave a plausible artifact for a head that never
    got one."""
    registry = HashRegistry(
        [
            FannedHash(
                name="head_hash",
                build=lambda ctx: {"a/b": {"version": "1"}, "a:b": {"version": "1"}},
            )
        ]
    )
    result = registry.compute({})
    with pytest.raises(RefusalError, match="both sanitize to"):
        write_hash_entries(tmp_path, result.entries)


def test_a_fanned_name_may_not_contain_a_dot():
    with pytest.raises(DeclarationError, match="may not contain a dot"):
        FannedHash(name="head.hash", build=lambda ctx: {})


def test_a_fanned_build_returning_the_wrong_shape_is_refused():
    registry = HashRegistry([FannedHash(name="head_hash", build=lambda ctx: "nope")])
    with pytest.raises(DeclarationError, match="must return a mapping or a sequence"):
        registry.compute({})


def test_a_fanned_source_must_carry_its_version():
    registry = HashRegistry(
        [FannedHash(name="head_hash", build=lambda ctx: {"dorsal": {"classes": 3}})]
    )
    with pytest.raises(DeclarationError, match=r"head_hash\.dorsal: source must declare"):
        registry.compute({})


def test_a_fanned_hash_defers_as_a_whole():
    registry = HashRegistry(
        [FannedHash(name="head_hash", build=lambda ctx: None, reads_inputs=True)]
    )
    result = registry.compute({})
    assert result.deferred == ("head_hash",)
    assert result.entries == {}


def test_a_fanned_hash_cannot_feed_an_identity_field():
    """One field cannot hold many digests."""

    class Block(StrictModel):
        head_hash: Annotated[ResolvedString, FromHash("head_hash")] = None

    class RootF(StrictModel):
        block: Block = Field(default_factory=Block)

    registry = HashRegistry([FannedHash(name="head_hash", build=_head_sources)])
    with pytest.raises(DeclarationError, match="fans out to one entry per key"):
        validate_identity_fields(RootF, registry)


# --------------------------------------------------------------------------- #
# the framework reserves no hash name (D21)
# --------------------------------------------------------------------------- #


def test_the_framework_binds_no_hash_of_its_own_accord():
    """No shipped default may reference a field the framework does not guarantee.

    An earlier version defaulted `config_id` to a template over `config_hash` and
    bound `config_hash` to a reserved declaration to make that default work — which
    made declaring a hash mandatory, contradicting "identities are declared, not
    inferred". Both halves are gone: no binding, and a null default.
    """
    from honbu.core.blocks import RuntimeConfig
    from honbu.core.markers import identity_bindings

    assert identity_bindings(RuntimeConfig) == ()
    assert RuntimeConfig.model_fields["config_id"].default is None
    assert RuntimeConfig().config_hash is None


def test_a_project_declaring_no_hashes_is_valid():
    """A project that hashes nothing is a project, not a misconfiguration."""
    from pathlib import Path

    from pydantic import Field

    from honbu.core.blocks import ExperimentConfig, RuntimeConfig
    class Root(StrictModel):
        experiment: ExperimentConfig
        runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
        output_root: PortablePath = Path("./runs")

    assert validate_identity_fields(Root, HashRegistry([])) == ()


def test_binding_a_configuration_identity_is_two_lines():
    """The opt-in the adoption guide leads with, exercised as documentation."""
    from pathlib import Path
    from pydantic import Field

    from honbu.core.blocks import CONFIG_HASH_NAME, ExperimentConfig, RuntimeConfig
    from honbu.core.markers import TemplatedIdentity

    class Runtime(RuntimeConfig):
        config_hash: Annotated[ResolvedString, FromHash(CONFIG_HASH_NAME)] = None
        config_id: TemplatedIdentity | None = "{runtime.config_hash:coolname}"

    class Root(StrictModel):
        experiment: ExperimentConfig
        runtime: Runtime = Field(default_factory=Runtime)
        output_root: PortablePath = Path("./runs")

    registry = HashRegistry([FieldHash(name=CONFIG_HASH_NAME, include=["experiment"])])
    assert validate_identity_fields(Root, registry) == ((("runtime", "config_hash"), "config_hash"),)


def test_sweep_membership_cannot_enter_a_digest():
    """A sweep child's digest must equal the same configuration run by hand.

    `sweep_id` is assigned rather than authored, so it carries the derived and
    resolved-only markers. Before it did, a project that included the runtime block
    in a field hash got a child whose digest incorporated its sweep membership —
    making it incomparable to a hand-run baseline, silently.
    """
    from pathlib import Path

    from pydantic import Field

    from honbu.core.blocks import ExperimentConfig, RuntimeConfig
    class Root(StrictModel):
        experiment: ExperimentConfig
        runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
        output_root: PortablePath = Path("./runs")

    declaration = FieldHash(name="config_hash", include=["experiment", "runtime"])
    in_sweep = Root(
        experiment={"name": "x"}, runtime=RuntimeConfig(seed=7, sweep_id="brave-otter")
    )
    by_hand = Root(experiment={"name": "x"}, runtime=RuntimeConfig(seed=7))

    assert project_fields(declaration, {"config": in_sweep}) == project_fields(
        declaration, {"config": by_hand}
    )


def test_continuing_from_a_sweep_child_does_not_inherit_membership():
    """Resolved-only, so the continuation is a new run rather than a member."""
    from honbu.flow.resolve import strip_resolved_only
    from pathlib import Path

    from pydantic import Field

    from honbu.core.blocks import ExperimentConfig, RuntimeConfig
    class Root(StrictModel):
        experiment: ExperimentConfig
        runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
        output_root: PortablePath = Path("./runs")

    parent = {"experiment": {"name": "x"}, "runtime": {"seed": 7, "sweep_id": "brave-otter"}}
    assert "sweep_id" not in strip_resolved_only(parent, Root)["runtime"]


# --------------------------------------------------------------------------- #
# addressable field paths: the two checks a sweep axis needs
# --------------------------------------------------------------------------- #


class Network(StrictModel):
    hidden_dims: list[int] = Field(default_factory=lambda: [512])
    dropout: float = 0.1


class HeadBlock(StrictModel):
    target: str
    network: Network = Field(default_factory=Network)


class Source(StrictModel):
    uri: str


class ModelBlock(StrictModel):
    backbone: str
    heads: dict[str, HeadBlock] = Field(default_factory=dict)
    sources: list[Source] = Field(default_factory=list)


class Axes(StrictModel):
    model: ModelBlock
    epochs: int = 10


COMPOSED_AXES = {
    "model": {
        "backbone": "resnet50",
        "heads": {"species": {"target": "species"}, "damage": {"target": "damage"}},
        "sources": [{"uri": "a"}, {"uri": "b"}],
    }
}


def _problem(dotted, **kwargs):
    return check_field_path(Axes, dotted, **kwargs)


def test_an_ordinary_path_is_addressable():
    assert _problem("epochs") is None
    assert _problem("model.backbone") is None


def test_an_unknown_field_names_the_segment():
    problem = _problem("model.bakcbone")
    assert problem.kind == "unknown_field" and problem.segment == "bakcbone"


def test_a_container_is_not_traversed_unless_asked():
    """Declarations that must name a whole container keep their old behavior."""
    problem = _problem("model.heads.species.target")
    assert problem.kind == "not_traversable"
    assert declared_path_exists(Axes, "model.heads.species.target") is False
    assert declared_path_exists(Axes, "model.heads") is True


def test_a_container_step_is_traversable_wherever_it_occurs():
    """Not merely the first one, and the path continues past it."""
    assert _problem("model.heads.species.target", traverse_containers=True) is None
    assert (
        _problem("model.heads.species.network.dropout", traverse_containers=True) is None
    )
    assert (
        _problem("model.heads.species.network.hidden_dims", traverse_containers=True)
        is None
    )


def test_the_schema_check_catches_a_misspelled_leaf_below_a_container():
    problem = _problem("model.heads.species.network.dropuot", traverse_containers=True)
    assert problem.kind == "unknown_field" and problem.segment == "dropuot"


def test_only_the_data_check_catches_a_misspelled_container_key():
    """A mapping's schema admits any key, so the schema check cannot see this.

    Without the data check the axis would fabricate a head named 'speces', which
    surfaces much later as a per-child validation failure.
    """
    dotted = "model.heads.speces.network.dropout"
    assert _problem(dotted, traverse_containers=True) is None  # schema alone: fine
    problem = _problem(dotted, data=COMPOSED_AXES, traverse_containers=True)
    assert problem.kind == "missing_key" and problem.segment == "speces"
    assert "species" in problem.message  # names what is actually there


def test_presence_is_required_only_at_container_steps():
    """A schema-defaulted leaf is legitimately absent from the composed tree."""
    assert "network" not in COMPOSED_AXES["model"]["heads"]["species"]
    assert (
        _problem(
            "model.heads.species.network.dropout",
            data=COMPOSED_AXES,
            traverse_containers=True,
        )
        is None
    )


def test_a_sequence_is_addressed_by_index():
    assert _problem("model.sources.0.uri", data=COMPOSED_AXES, traverse_containers=True) is None
    out_of_range = _problem(
        "model.sources.7.uri", data=COMPOSED_AXES, traverse_containers=True
    )
    assert out_of_range.kind == "missing_key" and "2 entries" in out_of_range.message
    not_a_number = _problem(
        "model.sources.first.uri", data=COMPOSED_AXES, traverse_containers=True
    )
    assert not_a_number.kind == "bad_index"


def test_the_container_key_itself_may_be_the_leaf():
    assert _problem("model.heads.species", data=COMPOSED_AXES, traverse_containers=True) is None


# --------------------------------------------------------------------------- #
# Phase 1 additions: HashedRuntimeConfig, 7.9, 7.12, 5.1
# --------------------------------------------------------------------------- #


def test_hashed_runtime_config_preset_wires_config_hash_and_config_id():
    from honbu.core import (
        CONFIG_HASH_NAME,
        ExperimentConfig,
        HashedRuntimeConfig,
        OutputBlock,
        RuntimeConfig,
        identity_bindings,
        validate_root_contract,
    )

    assert CONFIG_HASH_NAME == "config_hash"
    assert identity_bindings(RuntimeConfig) == ()
    assert identity_bindings(HashedRuntimeConfig) == ((("config_hash",), "config_hash"),)
    assert HashedRuntimeConfig.model_fields["config_id"].default == "{runtime.config_hash:coolname}"

    class PresetRoot(StrictModel):
        experiment: ExperimentConfig
        runtime: HashedRuntimeConfig = Field(default_factory=HashedRuntimeConfig)
        output_root: PortablePath = Path("./runs")
        outputs: OutputBlock = Field(default_factory=OutputBlock)

    validate_root_contract(PresetRoot)
    registry = HashRegistry([FieldHash(name=CONFIG_HASH_NAME, include=["experiment"])])
    assert validate_identity_fields(PresetRoot, registry) == (
        (("runtime", "config_hash"), "config_hash"),
    )


def test_source_hash_and_fanned_hash_versioned_opt_out():
    unversioned = SourceHash(
        name="config_hash",
        build=lambda ctx: {"epochs": 10},
        versioned=False,
    )
    optional_version = SourceHash(
        name="custom_cfg",
        build=lambda ctx: {"version": "3", "epochs": 10},
        versioned=False,
    )
    fanned_unversioned = FannedHash(
        name="head_hash",
        build=lambda ctx: {"a": {"classes": 2}, "b": {"classes": 4}},
        versioned=False,
    )
    result = HashRegistry([unversioned, optional_version, fanned_unversioned]).compute({})
    assert result.entries["config_hash"].version is None
    assert result.entries["custom_cfg"].version == "3"
    assert result.entries["head_hash.a"].version is None
    assert result.entries["head_hash.b"].version is None


def test_from_hash_cannot_target_deferred_input_reading_hash():
    class BadBlock(StrictModel):
        dataset_hash: Annotated[ResolvedString, FromHash("dataset_hash")] = None

    class BadRoot(StrictModel):
        block: BadBlock = Field(default_factory=BadBlock)

    registry = HashRegistry(
        [
            SourceHash(
                name="dataset_hash",
                build=lambda ctx: {"version": "1", "rows": 1},
                reads_inputs=True,
            )
        ]
    )
    with pytest.raises(DeclarationError, match="deferred past resolution"):
        validate_identity_fields(BadRoot, registry)


def test_project_model_applies_marker_exclusions_on_submodels_and_containers():
    from honbu.core import DIRECTIVE, project_model

    class Sub(StrictModel):
        manifest: PortablePath
        layers: int = 4
        note: Annotated[str | None, DIRECTIVE] = "ignore-me"
        computed: ResolvedString = None

    class Parent(StrictModel):
        sub: Sub
        subs: dict[str, Sub] = Field(default_factory=dict)
        keep: str = "yes"
        drop_me: str = "no"

    parent = Parent(
        sub=Sub(manifest=Path("/a/b"), layers=4, note="x", computed="sha256:1"),
        subs={"h1": Sub(manifest=Path("/c/d"), layers=8)},
    )
    assert project_model(parent.sub) == {"layers": 4}
    assert project_model(parent, exclude=("drop_me",)) == {
        "sub": {"layers": 4},
        "subs": {"h1": {"layers": 8}},
        "keep": "yes",
    }
    assert project_model(parent, include=("sub", "keep")) == {
        "sub": {"layers": 4},
        "keep": "yes",
    }


def test_deterministic_id_is_thread_safe():
    from concurrent.futures import ThreadPoolExecutor

    from honbu.core import deterministic_id

    inputs = [(f"domain-{i % 3}", f"value-{i}") for i in range(40)]
    expected = [deterministic_id(d, v) for d, v in inputs]

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(deterministic_id, d, v) for d, v in inputs * 4]
        actual = [f.result() for f in futures]

    assert actual == expected * 4


def test_output_block_and_leaf_dir_template_are_directive_excluded():
    from honbu.core import OutputBlock, OutputLeaf

    class Outputs(OutputBlock):
        leaf: OutputLeaf = Field(default_factory=OutputLeaf)

    class R(StrictModel):
        outputs: Outputs = Field(default_factory=Outputs)
        epochs: int = 10

    excluded = excluded_source_paths(R)
    assert ("outputs", "dir_template") in excluded
    assert ("outputs", "leaf", "dir_template") in excluded
    assert ("outputs", "dir") in excluded
    assert ("outputs", "leaf", "dir") in excluded

    decl = FieldHash("cfg", include=["outputs", "epochs"])
    a = R(outputs=Outputs(dir_template="a/{runtime.run_id}", leaf=OutputLeaf(dir_template="x")))
    b = R(outputs=Outputs(dir_template="b/{runtime.run_id}", leaf=OutputLeaf(dir_template="y")))
    assert project_fields(decl, {"config": a}) == project_fields(decl, {"config": b})


def test_backend_kwargs_python_json_and_recursive_modes():
    class Nested(StrictModel):
        lr: float = 0.01
        momentum: float | Deferred = DEFER

    class Block(StrictModel):
        size: tuple[int, int] = (224, 224)
        cache: Path = Path("/tmp/cache")
        patience: int | Deferred = DEFER
        nested: Nested = Field(default_factory=Nested)

    block = Block()
    py = backend_kwargs(block)
    assert py["size"] == (224, 224) and isinstance(py["size"], tuple)
    assert py["cache"] == Path("/tmp/cache") and isinstance(py["cache"], Path)
    assert "patience" not in py
    assert py["nested"]["momentum"] == DEFER

    rec = backend_kwargs(block, recursive=True)
    assert "momentum" not in rec["nested"]
    assert rec["nested"]["lr"] == 0.01

    js = backend_kwargs(block, mode="json", recursive=True)
    assert js["size"] == [224, 224]
    assert js["cache"] == "/tmp/cache"
    assert "momentum" not in js["nested"]


def test_minor_version_discipline_guard():
    """Task 5.1 / D7: a minor framework version never changes encoder or recipe versions."""
    import tomllib

    import honbu
    from honbu.core import CANONICAL_ENCODER_VERSION

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert honbu.__version__ == parsed["project"]["version"]
    assert CANONICAL_ENCODER_VERSION == "1"

    # Hash entries record encoder_version and per-hash recipe version, never honbu.__version__.
    registry = HashRegistry([FieldHash("config_hash", include=["name"])], root_type=Root)
    entry = registry.compute({"config": make_root()}).entries["config_hash"]
    assert entry.encoder_version == CANONICAL_ENCODER_VERSION
    assert honbu.__version__ not in str(entry.source)
    assert entry.value == hash_source({"name": "exp"})


def test_template_context_now_and_edge_cases():
    ctx = TemplateContext.now(extras={"command": "train"})
    assert ctx.extras["command"] == "train"
    assert len(ctx.seed) == 16

    # Sequence index lookup in templates
    res = render_template(
        "{items.1.name}",
        {"items": [{"name": "first"}, {"name": "second"}]},
        context=ctx,
        registry=TemplateRegistry(),
    )
    assert res.text == "second"

    # Misspelled template function / invalid format specifier wraps into TemplateError
    with pytest.raises(TemplateError, match="neither a registered template function"):
        render_template(
            "{name:slugg}",
            {"name": "reef"},
            context=ctx,
            registry=TemplateRegistry(),
        )


def test_target_refusals_are_flag_agnostic_with_optional_cli_hint_and_file_leaf(tmp_path):
    root = tmp_path / "runs"
    target = root / "exp" / "a"
    target.mkdir(parents=True)
    (target / MANIFEST_NAME).write_text('{"state": "completed", "command": ["train"]}')

    with pytest.raises(RefusalError) as default_err:
        prepare_target(target, containment_root=root)
    assert "--clobber" not in str(default_err.value)
    assert "clobber=True" in str(default_err.value)

    with pytest.raises(RefusalError) as hinted_err:
        prepare_target(target, containment_root=root, cli_hint="--overwrite to replace")
    assert "--overwrite to replace" in str(hinted_err.value)

    # prepare_scope handles a regular file at a leaf path (matching prepare_target)
    leaf_file = target / "figures"
    leaf_file.write_text("not-a-dir")
    with pytest.raises(RefusalError, match="exists as a file"):
        prepare_scope(target, (leaf_file,), containment_root=root)
    prepare_scope(target, (leaf_file,), containment_root=root, clobber=True)
    assert leaf_file.is_dir()


def test_union_container_check_field_path_and_discriminated_arms():
    from honbu.core import container_element_model, container_element_models

    class StepA(StrictModel):
        kind: Literal["a"] = "a"
        alpha: float = 0.5

    class StepB(StrictModel):
        kind: Literal["b"] = "b"
        beta: int = 2

    class HeadA(StrictModel):
        mode: Literal["cls"] = "cls"
        classes: int = 3

    class HeadB(StrictModel):
        mode: Literal["reg"] = "reg"
        bins: int = 10

    class PipelineRoot(StrictModel):
        steps: list[StepA | StepB] = Field(default_factory=list)
        heads: dict[str, HeadA | HeadB] = Field(default_factory=dict)

    # container_element_models returns all union arms; container_element_model stays single-model.
    assert container_element_models(list[StepA | StepB]) == ((StepA, StepB), "index")
    assert container_element_models(dict[str, HeadA | HeadB] | None) == ((HeadA, HeadB), "key")
    assert container_element_model(list[StepA | StepB]) == (None, "")
    assert container_element_model(list[StepA]) == (StepA, "index")

    # Container traversal off refuses reaching inside union containers.
    closed = check_field_path(PipelineRoot, "heads.species.classes")
    assert closed is not None and closed.kind == "not_traversable"
    with pytest.raises(ValueError, match="dotted field path"):
        check_field_path(PipelineRoot, "steps.0.alpha")

    # Schema-only check (data=None) accepts fields from either union arm, refuses typos.
    assert check_field_path(PipelineRoot, "steps.0.alpha", traverse_containers=True) is None
    assert check_field_path(PipelineRoot, "steps.0.beta", traverse_containers=True) is None
    typo = check_field_path(PipelineRoot, "steps.0.gamma", traverse_containers=True)
    assert typo is not None and typo.kind == "unknown_field" and typo.segment == "gamma"

    # With data supplied, Literal discriminators narrow validation to the matching arm.
    data = {
        "steps": [{"kind": "a", "alpha": 0.2}, {"kind": "b", "beta": 4}],
        "heads": {"species": {"mode": "cls", "classes": 5}, "size": {"mode": "reg", "bins": 8}},
    }
    assert (
        check_field_path(PipelineRoot, "steps.0.alpha", data=data, traverse_containers=True)
        is None
    )
    assert (
        check_field_path(PipelineRoot, "steps.1.beta", data=data, traverse_containers=True)
        is None
    )
    assert check_field_path(
        PipelineRoot, "heads.species.classes", data=data, traverse_containers=True
    ) is None
    assert check_field_path(
        PipelineRoot, "heads.size.bins", data=data, traverse_containers=True
    ) is None

    wrong_arm = check_field_path(PipelineRoot, "steps.0.beta", data=data, traverse_containers=True)
    assert wrong_arm is not None
    assert wrong_arm.kind == "unknown_field" and wrong_arm.segment == "beta"

    wrong_map_arm = check_field_path(
        PipelineRoot, "heads.species.bins", data=data, traverse_containers=True
    )
    assert wrong_map_arm is not None and wrong_map_arm.kind == "unknown_field"


def test_project_model_rejects_unknown_or_invalid_include_and_exclude_paths():
    from honbu import project_model

    root = make_root()
    with pytest.raises(DeclarationError, match="not a field"):
        project_model(root, include=("name", "typo_field"))
    with pytest.raises(DeclarationError, match="not a field"):
        project_model(root, exclude=("training.nope",))
    with pytest.raises(DeclarationError, match="invalid path"):
        project_model(root, include=("",))


# --------------------------------------------------------------------------- #
# toggle blocks
# --------------------------------------------------------------------------- #

class EarlyStop(ToggleBlock):
    enabled: bool = False
    monitor: str | None = None
    patience: int = 10
    dropout: float | None = None


class Adapter(ToggleBlock):
    """Default-on, with a field required only while enabled."""

    out_dim: int | None = None

    @model_validator(mode="after")
    def _need_out_dim(self):
        if self.enabled and self.out_dim is None:
            raise ValueError("out_dim is required when the adapter is enabled")
        return self


class Cosine(ToggleBlock):
    type: Literal["cosine"] = "cosine"
    warmup: int = 0
    dropout: float | None = None


class StepLR(ToggleBlock):
    type: Literal["step"] = "step"
    step_size: int = 10


class ToggleRoot(StrictModel):
    early_stop: EarlyStop = Field(default_factory=EarlyStop)
    adapter: Adapter = Field(default_factory=lambda: Adapter(enabled=False))
    scheduler: Toggle[Cosine | StepLR] = Field(default_factory=DisabledToggle)


def test_an_enabled_block_switches_off_by_a_single_override():
    root = ToggleRoot.model_validate(
        {"early_stop": {"enabled": False, "monitor": "val/loss", "patience": 3}}
    )
    assert root.early_stop.enabled is False
    assert root.model_dump(mode="json")["early_stop"] == {"enabled": False}


def test_a_disabled_block_dumps_only_its_switch_whatever_its_defaults():
    assert EarlyStop().model_dump() == {"enabled": False}
    assert ToggleRoot().model_dump(mode="json") == {
        "early_stop": {"enabled": False},
        "adapter": {"enabled": False},
        "scheduler": {"enabled": False},
    }


def test_a_typo_in_a_disabled_block_is_still_refused():
    with pytest.raises(ValidationError, match="patiense"):
        ToggleRoot.model_validate({"early_stop": {"enabled": False, "patiense": 3}})


def test_a_typo_in_a_disabled_variant_union_is_refused():
    with pytest.raises(ValidationError, match="bogus"):
        ToggleRoot.model_validate({"scheduler": {"enabled": False, "bogus": 1}})


def test_a_disabled_variant_union_discards_fields_only_one_variant_declares():
    root = ToggleRoot.model_validate(
        {"scheduler": {"enabled": False, "type": "step", "step_size": 4}}
    )
    assert isinstance(root.scheduler, DisabledToggle)
    assert root.scheduler.model_dump() == {"enabled": False}


def test_an_enabled_variant_union_validates_the_discriminated_variant():
    root = ToggleRoot.model_validate({"scheduler": {"type": "step", "step_size": 4}})
    assert isinstance(root.scheduler, StepLR)
    assert root.scheduler.step_size == 4
    with pytest.raises(ValidationError, match="warmup"):
        ToggleRoot.model_validate({"scheduler": {"type": "step", "warmup": 4}})


def test_a_required_when_enabled_field_is_not_required_while_disabled():
    assert ToggleRoot.model_validate({"adapter": {"enabled": False}}).adapter.enabled is False
    with pytest.raises(ValidationError, match="out_dim is required"):
        ToggleRoot.model_validate({"adapter": {"enabled": True}})
    enabled = ToggleRoot.model_validate({"adapter": {"out_dim": 8}})
    assert enabled.adapter.model_dump() == {"enabled": True, "out_dim": 8}


def test_an_enabled_toggle_keeps_caller_dump_exclusions():
    root = ToggleRoot.model_validate(
        {"early_stop": {"enabled": True, "patience": 3, "dropout": 0.5}}
    )
    dumped = root.early_stop.model_dump(mode="json", exclude={"dropout"}, exclude_none=True)
    assert dumped == {"enabled": True, "patience": 3}


def test_dump_exclusions_reach_through_a_variant_union():
    root = ToggleRoot.model_validate({"scheduler": {"type": "cosine", "dropout": 0.2}})
    dumped = root.model_dump(
        mode="json", exclude={"scheduler": {"dropout"}}, exclude_none=True
    )
    assert dumped["scheduler"] == {"enabled": True, "type": "cosine", "warmup": 0}
    nones = ToggleRoot.model_validate({"scheduler": {"type": "cosine"}})
    assert "dropout" not in nones.model_dump(mode="json", exclude_none=True)["scheduler"]


def test_settings_inside_a_disabled_block_never_change_its_dump_or_digest():
    a = ToggleRoot.model_validate(
        {
            "early_stop": {"enabled": False, "patience": 3},
            "scheduler": {"enabled": False, "type": "cosine", "warmup": 2},
        }
    )
    b = ToggleRoot.model_validate(
        {
            "early_stop": {"enabled": False, "patience": 30, "monitor": "x"},
            "scheduler": {"enabled": False, "type": "step", "step_size": 9},
        }
    )
    assert a.model_dump(mode="json") == b.model_dump(mode="json")
    registry = HashRegistry([FieldHash(name="h", include=["early_stop", "scheduler"])])
    digest = lambda root: registry.compute({"config": root}).entries["h"].value  # noqa: E731
    assert digest(a) == digest(b) == digest(ToggleRoot())


def test_settings_inside_an_enabled_block_reach_the_digest():
    registry = HashRegistry([FieldHash(name="h", include=["early_stop"])])
    digest = lambda patience: registry.compute(  # noqa: E731
        {"config": ToggleRoot.model_validate({"early_stop": {"enabled": True, "patience": patience}})}
    ).entries["h"].value
    assert digest(3) != digest(30)


def test_discarded_keys_are_collected_as_one_warning_per_block():
    root = ToggleRoot.model_validate(
        {
            "early_stop": {"enabled": False, "patience": 3, "monitor": "val/loss"},
            "scheduler": {"enabled": False, "type": "step"},
        }
    )
    assert collect_toggle_warnings(root) == (
        "early_stop is disabled; ignored: monitor, patience",
        "scheduler is disabled; ignored: type",
    )
    assert collect_toggle_warnings(ToggleRoot()) == ()


def test_toggle_requires_toggle_block_variants():
    with pytest.raises(TypeError, match="ToggleBlock"):
        Toggle[Cosine | Root]  # noqa: B018


# --------------------------------------------------------------------------- #
# content-digest references
# --------------------------------------------------------------------------- #

class Weights(StrictModel):
    uri: Annotated[str | None, CONTENT_DIGEST] = None


class WeightsRoot(StrictModel):
    weights: Weights = Field(default_factory=Weights)
    heads: dict[str, Weights] = Field(default_factory=dict)


def _weights_digest(uri, heads=None):
    root = WeightsRoot.model_validate({"weights": {"uri": uri}, "heads": heads or {}})
    registry = HashRegistry([FieldHash(name="h", include=["weights", "heads"])])
    entry = registry.compute({"config": root}).entries["h"]
    return entry.value, entry.source


def test_a_local_file_reference_hashes_by_content_not_location(tmp_path):
    a = tmp_path / "a" / "best.ckpt"
    b = tmp_path / "elsewhere" / "copy.ckpt"
    for path in (a, b):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"same weights")
    digest_a, source = _weights_digest(str(a))
    assert source["weights"]["uri"].startswith("sha256:")
    assert digest_a == _weights_digest(str(b))[0]
    b.write_bytes(b"different weights")
    assert digest_a != _weights_digest(str(b))[0]


def test_a_relative_reference_resolves_against_the_working_directory(tmp_path, monkeypatch):
    (tmp_path / "w.ckpt").write_bytes(b"w")
    monkeypatch.chdir(tmp_path)
    assert _weights_digest("w.ckpt")[0] == _weights_digest(str(tmp_path / "w.ckpt"))[0]


def test_non_file_references_hash_verbatim(tmp_path):
    for value in ("hf://org/model", "s3://bucket/w.ckpt", str(tmp_path / "missing.ckpt")):
        assert _weights_digest(value)[1]["weights"]["uri"] == value


def test_marked_references_inside_containers_are_digested(tmp_path):
    ckpt = tmp_path / "h.ckpt"
    ckpt.write_bytes(b"head")
    source = _weights_digest(None, heads={"x": {"uri": str(ckpt)}})[1]
    assert source["heads"]["x"]["uri"].startswith("sha256:")


def test_the_configuration_keeps_the_path(tmp_path):
    ckpt = tmp_path / "w.ckpt"
    ckpt.write_bytes(b"w")
    root = WeightsRoot.model_validate({"weights": {"uri": str(ckpt)}})
    assert root.model_dump()["weights"]["uri"] == str(ckpt)


def test_a_rewrite_keeping_size_and_mtime_is_not_served_from_the_cache(tmp_path):
    import os

    ckpt = tmp_path / "w.ckpt"
    ckpt.write_bytes(b"AAAA")
    first = _weights_digest(str(ckpt))[0]
    stat = ckpt.stat()
    ckpt.write_bytes(b"BBBB")  # same length
    os.utime(ckpt, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # mtime preserved
    fresh = tmp_path / "fresh.ckpt"
    fresh.write_bytes(b"BBBB")
    assert _weights_digest(str(ckpt))[0] == _weights_digest(str(fresh))[0] != first


def test_a_file_uri_hashes_like_its_local_path(tmp_path):
    ckpt = tmp_path / "w.ckpt"
    ckpt.write_bytes(b"w")
    assert _weights_digest(ckpt.as_uri())[0] == _weights_digest(str(ckpt))[0]
    assert _weights_digest(ckpt.as_uri())[1]["weights"]["uri"].startswith("sha256:")
