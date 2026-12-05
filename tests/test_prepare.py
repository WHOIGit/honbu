"""Preparation: every child written in the initialized state, and nothing run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import Field

from honbu import (
    CONTENT_DIGEST,
    ExperimentConfig,
    FieldHash,
    FromHash,
    HashRegistry,
    OutputBlock,
    OutputLeaf,
    PortablePath,
    RefusalError,
    ResolvedString,
    RuntimeConfig,
    StrictModel,
    TemplatedIdentity,
)
from honbu.core import TemplateContext
from honbu.sweeps import (
    CHILD_COORDINATE_NAME,
    SWEEP_INDEX_NAME,
    SweepBlock,
    SweepDeclaration,
    assign_path,
    child_configuration,
    prepare_sweep,
    read_sweep_index,
    sweep_identity,
)
from honbu.sweeps import Coordinate
from honbu.flow import (
    CONFIG_DIRNAME,
    CommandSpec,
    ComposeSpec,
    Manifest,
    TargetSpec,
    compose_config,
    refuse_active_sweep_block,
    sweep_is_active,
)

from datetime import datetime, timezone

CONTEXT = TemplateContext(
    now_local=datetime(2026, 8, 28, 9, 0, 0),
    now_utc=datetime(2026, 8, 28, 13, 0, 0, tzinfo=timezone.utc),
    seed="fixedseed",
)


class Runtime(RuntimeConfig):
    config_hash: Annotated[ResolvedString, FromHash("config_hash")] = None
    config_id: TemplatedIdentity | None = "{runtime.config_hash:coolname}"


class Outputs(OutputBlock):
    dir_template: str | None = "{runtime.sweep_id}/{runtime.config_id}"


class Root(StrictModel):
    experiment: ExperimentConfig
    runtime: Runtime = Field(default_factory=Runtime)
    epochs: int = 10
    lr: float = 0.1
    output_root: PortablePath = Path("./runs")
    outputs: Outputs = Field(default_factory=Outputs)
    sweep: SweepDeclaration = Field(default_factory=SweepBlock)


TARGET = TargetSpec(
    template="outputs.dir_template", resolved="outputs.dir", root="output_root"
)
TRAIN = CommandSpec(name=("train",), target=TARGET, hashes=("config_hash",))
HASHES = HashRegistry([FieldHash(name="config_hash", include=["experiment", "epochs", "lr"])])


def base(tmp_path, **extra):
    return {
        "experiment": {"name": "reef"},
        "epochs": 10,
        "lr": 0.1,
        "output_root": str(tmp_path / "runs"),
        "sweep": {"gate": "runtime.config_id", "axes": {}, "covariant_axes": {}},
        **extra,
    }


def prepare(composed, tmp_path, **kwargs):
    kwargs.setdefault("sweep_dir", tmp_path / "sweeps" / "one")
    return prepare_sweep(
        composed,
        root_type=Root,
        command=TRAIN,
        hashes=HASHES,
        context=CONTEXT,
        cwd=tmp_path,
        argv_text="sweep prepare",
        **kwargs,
    )


def swept(tmp_path, axes, **extra):
    composed = base(tmp_path)
    composed["sweep"] = {"gate": "runtime.config_id", "axes": axes, **extra}
    return composed


# --- what preparation writes -------------------------------------------------


def test_every_child_is_written_in_the_initialized_state(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20], "lr": [0.1, 0.2]}), tmp_path)
    assert len(result) == 4
    for child in result.children:
        assert child.created
        assert Manifest.load(child.run_dir).state == "initialized"


def test_every_child_holds_its_configuration_bundle(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    for child in result.children:
        config_dir = child.run_dir / CONFIG_DIRNAME
        names = {path.name for path in config_dir.iterdir()}
        assert "composed.yaml" in names
        assert "resolved.yaml" in names


def test_preparation_runs_nothing(tmp_path):
    """No step is recorded, and no work output exists."""
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    for child in result.children:
        manifest = Manifest.load(child.run_dir)
        assert manifest.completed_steps() == frozenset()
        assert manifest.data["best"] is None


def test_children_land_in_distinct_directories(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20], "lr": [0.1, 0.2]}), tmp_path)
    assert len({child.run_dir for child in result.children}) == 4


class LeafOutputs(Outputs):
    scores: OutputLeaf = Field(default_factory=lambda: OutputLeaf(dir=Path("scores")))


class LeafRoot(Root):
    outputs: LeafOutputs = Field(default_factory=LeafOutputs)


def leaf_sweep(composed, tmp_path, fn=prepare_sweep, command=TRAIN):
    return fn(
        composed, root_type=LeafRoot, command=command, hashes=HASHES,
        context=CONTEXT, cwd=tmp_path, sweep_dir=tmp_path / "sweep",
    )


@pytest.mark.parametrize("entry_point", ["preview", "prepare"])
def test_children_with_shared_enabled_leaves_are_refused_before_writing(tmp_path, entry_point):
    from honbu.sweeps import preview_sweep

    composed = swept(tmp_path, {"epochs": [10, 20]})
    composed["outputs"] = {"scores": {"dir": str(tmp_path / "shared")}}
    with pytest.raises(RefusalError, match="output directories overlap"):
        leaf_sweep(composed, tmp_path, preview_sweep if entry_point == "preview" else prepare_sweep)
    assert list(tmp_path.iterdir()) == []


def test_disabled_shared_leaf_and_distinct_external_paths_are_allowed(tmp_path):
    first = swept(tmp_path, {"epochs": [10, 20]})
    first["outputs"] = {"scores": {"enabled": False, "dir": str(tmp_path / "ignored")}}
    from dataclasses import replace
    from honbu.flow import StepSpec

    command = replace(TRAIN, steps=(StepSpec("score", scope=("outputs.scores.dir",), on_resume="restart"),))
    leaf_sweep(first, tmp_path, command=command)
    second = swept(tmp_path, {"epochs": [30, 40]})
    second["outputs"] = {"scores": {"dir_template": str(tmp_path / "external" / "{epochs}")}}
    assert len(leaf_sweep(second, tmp_path).created) == 2


@pytest.mark.parametrize("epochs", [[20], [10, 20]])
def test_saved_child_keeps_ownership_of_external_outputs_on_reprepare(tmp_path, epochs):
    first = swept(tmp_path, {"epochs": [10]})
    first["outputs"] = {"scores": {"dir": str(tmp_path / "shared")}}
    existing = leaf_sweep(first, tmp_path)
    index = existing.sweep_dir / CONFIG_DIRNAME / SWEEP_INDEX_NAME
    before = index.read_bytes()

    # The existing child keeps 'shared' in its saved snapshot even if its new
    # definition drops that path or removes the child from the current expansion.
    changed = swept(tmp_path, {"epochs": epochs})
    changed["outputs"] = {"scores": {"dir_template": str(tmp_path / "shared" / "{epochs}")}}
    with pytest.raises(RefusalError, match="output directories overlap"):
        leaf_sweep(changed, tmp_path)
    assert index.read_bytes() == before


def test_symlink_inside_a_retired_child_cannot_become_another_childs_output(tmp_path):
    old = leaf_sweep(swept(tmp_path, {"epochs": [10]}), tmp_path).children[0]
    link = old.run_dir / "alias"
    link.symlink_to(tmp_path / "external", target_is_directory=True)
    new = swept(tmp_path, {"epochs": [20]})
    new["outputs"] = {"scores": {"dir": str(link / "scores")}}
    with pytest.raises(RefusalError, match="contains output symlink"):
        leaf_sweep(new, tmp_path)


def test_step_scope_outside_the_target_block_participates_in_child_isolation(tmp_path):
    from dataclasses import replace
    from honbu.flow import StepSpec
    from honbu.sweeps import preview_sweep

    class WithExport(LeafRoot):
        export_dir: PortablePath

    command = replace(TRAIN, steps=(StepSpec("export", scope=("export_dir",)),))
    composed = swept(tmp_path, {"epochs": [10, 20]})
    composed["export_dir"] = str(tmp_path / "external")
    with pytest.raises(RefusalError, match="output directories overlap"):
        preview_sweep(composed, root_type=WithExport, command=command, hashes=HASHES,
                      context=CONTEXT, cwd=tmp_path, sweep_dir=tmp_path / "sweep")


def test_the_child_records_the_axis_values_that_produced_it(tmp_path):
    """In the configuration directory: it is the desugared form of the axes,
    legible without re-deriving the matrix."""
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    child = result.children[0]
    record = json.loads((child.run_dir / CONFIG_DIRNAME / CHILD_COORDINATE_NAME).read_text())
    assert record["values"] == {"epochs": 10}
    assert record["index"] == 0
    assert record["gate"] == "runtime.config_id"


def test_the_child_manifest_records_its_membership(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    manifest = Manifest.load(result.children[1].run_dir)
    events = [e for e in manifest.data["timeline"] if e["event"] == "sweep:member"]
    assert len(events) == 1
    assert events[0]["sweep_id"] == result.sweep_id
    assert events[0]["values"] == {"epochs": 20}


def test_the_sweep_identity_reaches_the_child_manifest(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    manifest = Manifest.load(result.children[0].run_dir)
    assert manifest.data["identities"]["sweep_id"] == result.sweep_id


def test_children_live_under_the_sweep_when_the_template_names_it(tmp_path):
    """Which is what feeding sweep_id to the resolver buys."""
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    for child in result.children:
        assert child.run_dir.parent.name == result.sweep_id


# --- a child is an ordinary run ----------------------------------------------


def test_a_child_carries_no_sweep_block(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    composed = (result.children[0].run_dir / CONFIG_DIRNAME / "composed.yaml").read_text()
    assert "sweep:" not in composed


def test_a_child_digest_equals_the_same_configuration_run_by_hand(tmp_path):
    """The guarantee. Both the stripping and the marker are doing work here."""
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    child = Manifest.load(result.children[0].run_dir)

    by_hand = Root.model_validate({**base(tmp_path), "epochs": 10})
    expected = HASHES.compute({"config": by_hand}).entries["config_hash"].value
    assert child.data["hashes"]["config_hash"]["value"] == expected


# --- idempotence -------------------------------------------------------------


def test_re_preparing_leaves_existing_children_untouched(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    stamps = {c.run_dir: (c.run_dir / "manifest.json").stat().st_mtime_ns for c in first.children}

    second = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert [c.created for c in second.children] == [False, False]
    for child in second.children:
        assert (child.run_dir / "manifest.json").stat().st_mtime_ns == stamps[child.run_dir]


def test_non_hash_gate_refuses_behavioral_drift_before_writing(tmp_path):
    composed = swept(tmp_path, {"epochs": [10, 20]}, gate="epochs")
    composed["outputs"] = {"dir_template": "{runtime.sweep_id}/{epochs}"}
    prepare(composed, tmp_path)
    before = _tree(tmp_path)
    composed["lr"] = 0.7
    # A new first coordinate must not be created before the existing one is checked.
    composed["sweep"]["axes"]["epochs"] = [30, 10]
    for action in (preview, prepare):
        with pytest.raises(RefusalError, match="gate value 10.*behavioral configuration differs"):
            action(composed, tmp_path)
        assert _tree(tmp_path) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_reuse_without_a_declared_config_hash(tmp_path, legacy):
    from honbu.sweeps import preview_sweep

    class UnhashedRoot(Root):
        runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)

    composed = swept(tmp_path, {"epochs": [10, 20]}, gate="epochs")
    composed["outputs"] = {"dir_template": "{runtime.sweep_id}/{epochs}"}
    options = dict(
        root_type=UnhashedRoot,
        command=CommandSpec(name=("train",), target=TARGET),
        sweep_dir=tmp_path / "sweep",
    )
    first = prepare_sweep(composed, **options)
    if legacy:
        for child in first.children:
            path = child.run_dir / CONFIG_DIRNAME / CHILD_COORDINATE_NAME
            record = json.loads(path.read_text())
            del record["behavioral_digest"]
            path.write_text(json.dumps(record))
    assert all(not c.created for c in prepare_sweep(composed, **options).children)
    composed["lr"] = 0.7
    with pytest.raises(RefusalError, match="behavioral configuration differs"):
        preview_sweep(composed, **options)


def test_reuse_honors_the_projects_config_hash_and_the_callers_override(tmp_path):
    from honbu.flow import ProjectSpec
    from honbu.sweeps import preview_sweep

    hashes = HashRegistry([
        FieldHash("config_hash", include=["epochs"]),
        FieldHash("fit_hash", include=["epochs", "lr"]),
    ])
    project = ProjectSpec(
        root_type=Root, compose_spec=ComposeSpec(), hashes=hashes, config_hash_name="fit_hash"
    )
    options = dict(
        project=project,
        sweep_dir=tmp_path / "sweep",
        command=CommandSpec(name=("train",), target=TARGET, hashes=hashes.names),
    )
    composed = swept(tmp_path, {"epochs": [10, 20]})
    prepare_sweep(composed, **options)
    composed["lr"] = 0.7
    with pytest.raises(RefusalError, match="behavioral configuration differs"):
        preview_sweep(composed, **options)
    override = preview_sweep(composed, **options, config_hash_name="config_hash")
    assert len(override.of("existing")) == 2


def test_hashless_reuse_needs_evidence_of_the_original_file_bytes(tmp_path):
    from honbu.sweeps import preview_sweep

    class FileRoot(Root):
        runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
        weights: Annotated[str, CONTENT_DIGEST]

    weights = tmp_path / "weights"
    weights.write_bytes(b"original")
    composed = swept(tmp_path, {"epochs": [10]}, gate="epochs")
    composed.update(weights=str(weights), outputs={"dir_template": "{runtime.sweep_id}/{epochs}"})
    options = dict(
        root_type=FileRoot,
        command=CommandSpec(name=("train",), target=TARGET),
        sweep_dir=tmp_path / "sweep",
    )
    child = prepare_sweep(composed, **options).children[0]
    weights.write_bytes(b"replacement")
    with pytest.raises(RefusalError, match="behavioral configuration differs"):
        preview_sweep(composed, **options)
    path = child.run_dir / CONFIG_DIRNAME / CHILD_COORDINATE_NAME
    legacy = json.loads(path.read_text())
    del legacy["behavioral_digest"]
    path.write_text(json.dumps(legacy))
    with pytest.raises(RefusalError, match="no historical digest for file reference weights"):
        preview_sweep(composed, **options)


def test_growing_a_sweep_prepares_only_the_child_it_gained(tmp_path):
    """The case re-preparation exists for: add a value, run the one child you got.

    A sweep is added to, the way an evaluation is added to a run. This holds even
    though the child template names the sweep, because the sweep's identity comes
    from its directory rather than from its definition.
    """
    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    second = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    assert len(second) == 3
    assert sum(child.created for child in second.children) == 1


def test_growing_a_sweep_leaves_existing_children_where_they_are(tmp_path):
    """What the directory-anchored identity buys, stated as the filesystem fact.

    Under a definition-derived identity these directories all moved, orphaning
    whatever had already run — which is precisely the situation re-preparation is
    supposed to handle.
    """
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    second = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    assert {c.run_dir for c in first.children} < {c.run_dir for c in second.children}


def test_growing_a_sweep_keeps_its_identity_and_changes_its_hash(tmp_path):
    """The two the glossary distinguishes, and which an earlier version collapsed.

    ``sweep_id`` says which sweep this is; ``sweep_hash`` says what its definition
    currently is. Growing an axis changes the second and must not touch the first.
    """
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    second = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    assert first.sweep_id == second.sweep_id
    assert first.sweep_hash != second.sweep_hash


def test_two_sweep_directories_are_two_sweeps(tmp_path):
    """The identity is the directory, so one definition prepared twice in two places
    is two sweeps rather than one confused one."""
    here = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path,
                   sweep_dir=tmp_path / "sweeps" / "here")
    there = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path,
                    sweep_dir=tmp_path / "sweeps" / "there")
    assert here.sweep_id != there.sweep_id
    assert here.sweep_hash == there.sweep_hash


def test_a_sweep_keeps_its_identity_if_its_directory_moves(tmp_path):
    """Derived from the path on first write, then persisted — so a move does not
    silently rename the sweep."""
    original = tmp_path / "sweeps" / "one"
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path, sweep_dir=original)

    moved = tmp_path / "sweeps" / "moved"
    original.rename(moved)
    again = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path, sweep_dir=moved)
    assert again.sweep_id == result.sweep_id
    assert again.sweep_id != sweep_identity(moved)


# --- shrinking: nothing is deleted -------------------------------------------


def test_removing_an_axis_value_retires_its_child_rather_than_dropping_it(tmp_path):
    """A completed child holds results. An index that stopped mentioning it would
    leave the directory on disk and unreferenced — the silent omission the index
    exists to prevent."""
    first = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    dropped = first.children[2]

    second = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert len(second) == 2
    assert len(second.retired) == 1
    assert second.retired[0]["run_dir"] == str(dropped.run_dir)
    assert second.retired[0]["in_definition"] is False


def test_a_retired_child_stays_in_the_index_and_on_disk(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    dropped = first.children[2].run_dir
    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)

    assert (dropped / "manifest.json").is_file()
    index = read_sweep_index(tmp_path / "sweeps" / "one")
    entries = {e["run_dir"]: e for e in index["children"]}
    assert entries[str(dropped)]["in_definition"] is False
    assert sum(e["in_definition"] for e in index["children"]) == 2


def test_restoring_a_removed_value_un_retires_its_child(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    third = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)

    assert third.retired == ()
    assert len(third) == 3
    # And the child that came back is the one that was there, not a new one.
    assert {c.run_dir for c in third.children} == {c.run_dir for c in first.children}
    assert not any(c.created for c in third.children)


def test_a_completed_child_survives_re_preparation(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    manifest = Manifest.load(first.children[0].run_dir)
    manifest.record_lifecycle_event("started")
    manifest.record_outcome()
    assert manifest.state == "completed"

    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert Manifest.load(first.children[0].run_dir).state == "completed"


def test_the_sweep_identity_is_stable_across_preparations(tmp_path):
    """A fresh identity would make re-preparation produce a second sweep pointing at
    the same children, and the second one would look empty."""
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    second = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert first.sweep_id == second.sweep_id


# --- nothing is written until every check passes ------------------------------


def test_a_gate_collision_leaves_no_child_behind(tmp_path):
    """A collision found after eight children exist is eight directories to reason
    about. So the check runs over the whole expansion, before anything lands."""
    composed = swept(tmp_path, {"epochs": [10, 20]})
    composed["sweep"]["gate"] = "experiment.name"
    composed["outputs"] = {"dir_template": "{runtime.sweep_id}/{experiment.name:slug}"}

    with pytest.raises(RefusalError, match="does not distinguish"):
        prepare(composed, tmp_path)
    assert not (tmp_path / "runs").exists() or not list((tmp_path / "runs").rglob("manifest.json"))


def test_an_unstable_gate_is_refused_before_anything_is_written(tmp_path):
    composed = swept(tmp_path, {"epochs": [10, 20]})
    composed["sweep"]["gate"] = "runtime.run_id"
    composed["outputs"] = {"dir_template": "{runtime.sweep_id}/{runtime.run_id}"}

    with pytest.raises(RefusalError, match="not stable"):
        prepare(composed, tmp_path)
    assert not list(tmp_path.rglob("manifest.json"))


def test_a_bad_axis_path_is_refused_before_anything_is_written(tmp_path):
    with pytest.raises(RefusalError, match="fails the schema check"):
        prepare(swept(tmp_path, {"epcohs": [10, 20]}), tmp_path)
    assert not list(tmp_path.rglob("manifest.json"))


def test_a_sweep_with_no_gate_is_refused(tmp_path):
    composed = swept(tmp_path, {"epochs": [10, 20]})
    composed["sweep"]["gate"] = None
    with pytest.raises(RefusalError, match="declares no gate"):
        prepare(composed, tmp_path)


def test_preparing_an_inactive_block_is_refused(tmp_path):
    with pytest.raises(RefusalError, match="no active 'sweep' block"):
        prepare(base(tmp_path), tmp_path)


# --- the sweep index ---------------------------------------------------------


def test_the_index_records_every_child_and_where_it_went(tmp_path):
    sweep_dir = tmp_path / "sweeps" / "one"
    result = prepare(
        swept(tmp_path, {"epochs": [10, 20]}), tmp_path, sweep_dir=sweep_dir
    )
    index = read_sweep_index(sweep_dir)
    assert index["sweep_id"] == result.sweep_id
    assert index["gate"] == "runtime.config_id"
    assert len(index["children"]) == 2
    for entry, child in zip(index["children"], result.children):
        assert entry["run_dir"] == str(child.run_dir)
        assert entry["values"] == dict(child.coordinate.values)


def test_the_index_lands_in_the_sweep_configuration_directory(tmp_path):
    sweep_dir = tmp_path / "sweeps" / "one"
    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path, sweep_dir=sweep_dir)
    assert (sweep_dir / CONFIG_DIRNAME / SWEEP_INDEX_NAME).is_file()


def test_a_missing_index_is_a_refusal_naming_the_path(tmp_path):
    with pytest.raises(RefusalError, match="no sweep index"):
        read_sweep_index(tmp_path / "nowhere")


def test_the_index_records_the_current_definition_digest(tmp_path):
    """It is allowed to change; the identity beside it is not."""
    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    grown = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    index = read_sweep_index(tmp_path / "sweeps" / "one")
    assert index["sweep_hash"] == grown.sweep_hash
    assert index["sweep_id"] == grown.sweep_id


# --- group axes need the compositor ------------------------------------------


def test_a_group_axis_without_a_compositor_is_refused(tmp_path):
    """A group selection carries a whole file and cannot be applied to a dict."""

    class Data(StrictModel):
        uri: str = "a"

    class WithData(Root):
        data: Data = Field(default_factory=Data)

    composed = swept(tmp_path, {"data": ["alpha", "beta"]})
    composed["data"] = {"uri": "a"}
    with pytest.raises(RefusalError, match="must be applied during composition"):
        prepare_sweep(
            composed,
            root_type=WithData,
            command=TRAIN,
            hashes=HASHES,
            context=CONTEXT,
            cwd=tmp_path,
            sweep_dir=tmp_path / "sweeps" / "blind",
        )


def test_a_group_axis_composes_each_child_through_the_compositor(tmp_path):
    """End to end, with real configuration files."""
    configs = tmp_path / "configs"
    (configs / "data").mkdir(parents=True)
    (configs / "config.yaml").write_text(
        "defaults:\n  - data: alpha\n  - _self_\n"
        "experiment:\n  name: reef\n"
        "epochs: 10\n"
        f"output_root: {tmp_path / 'runs'}\n"
        "outputs:\n  dir_template: '{runtime.sweep_id}/{runtime.config_id}'\n"
        "sweep:\n  gate: runtime.config_id\n  axes: {}\n  covariant_axes: {}\n"
    )
    (configs / "data" / "alpha.yaml").write_text("uri: /alpha\n")
    (configs / "data" / "beta.yaml").write_text("uri: /beta\n")

    class Data(StrictModel):
        uri: str

    class WithData(Root):
        data: Data

    # The identity must read what the sweep varies, or every child is the same
    # configuration and the gate says so. See the test below.
    hashes = HashRegistry([FieldHash(name="config_hash", include=["experiment", "epochs", "data"])])
    spec = ComposeSpec(packaged=None, local="configs")

    def compose_child(selections):
        tokens = [f"{group}={option}" for group, option in selections.items()]
        return compose_config(spec, overrides=tokens, cwd=tmp_path)

    composed = compose_config(
        spec, overrides=["sweep.axes.data=[alpha,beta]"], cwd=tmp_path
    )
    result = prepare_sweep(
        composed,
        root_type=WithData,
        command=TRAIN,
        hashes=hashes,
        context=CONTEXT,
        cwd=tmp_path,
        sweep_dir=tmp_path / "sweeps" / "groups",
        compose_child=compose_child,
    )
    assert len(result) == 2
    uris = set()
    for child in result.children:
        text = (child.run_dir / CONFIG_DIRNAME / "resolved.yaml").read_text()
        uris.add("/alpha" if "/alpha" in text else "/beta")
    assert uris == {"/alpha", "/beta"}


def test_a_gate_blind_to_what_the_sweep_varies_is_caught(tmp_path):
    """Sweeping something the configuration identity does not read produces
    children that are, by that identity, the same run. The gate says so — which is
    a real diagnosis and not an artifact of the check.
    """
    composed = swept(tmp_path, {"epochs": [10, 20]})
    blind = HashRegistry([FieldHash(name="config_hash", include=["experiment"])])
    with pytest.raises(RefusalError, match="varies by \\['epochs'\\]"):
        prepare_sweep(
            composed,
            root_type=Root,
            command=TRAIN,
            hashes=blind,
            context=CONTEXT,
            cwd=tmp_path,
            sweep_dir=tmp_path / "sweeps" / "blind",
        )


# --- applying an axis to a composed tree -------------------------------------


def test_assign_path_sets_a_nested_leaf():
    node = {"model": {"backbone": "a"}}
    assign_path(node, "model.backbone", "b")
    assert node == {"model": {"backbone": "b"}}


def test_assign_path_creates_a_leaf_absent_because_it_was_schema_defaulted():
    node = {"model": {}}
    assign_path(node, "model.dropout", 0.5)
    assert node == {"model": {"dropout": 0.5}}


def test_child_configuration_drops_the_block_and_applies_the_axes():
    coordinate = Coordinate(
        index=0, values={"epochs": 20}, assignments={"epochs": 20}, selections={}
    )
    config = child_configuration({"epochs": 10, "sweep": {"axes": {}}}, coordinate)
    assert config == {"epochs": 20}


def test_the_base_is_not_mutated_by_building_a_child():
    original = {"model": {"heads": {"a": {"n": 1}}}, "sweep": {"axes": {}}}
    coordinate = Coordinate(
        index=0,
        values={"model.heads.a.n": 9},
        assignments={"model.heads.a.n": 9},
        selections={},
    )
    child_configuration(original, coordinate)
    assert original["model"]["heads"]["a"]["n"] == 1


# --- a producing command refuses a sweep -------------------------------------


def test_an_active_block_is_recognized_without_the_schema():
    assert sweep_is_active({"sweep": {"axes": {"epochs": [1, 2]}}})
    assert sweep_is_active({"sweep": {"covariant_axes": {"arch": [{}, {}]}}})


def test_a_gate_alone_is_inert():
    assert not sweep_is_active({"sweep": {"gate": "runtime.config_id", "axes": {}}})
    assert not sweep_is_active({"sweep": {}})
    assert not sweep_is_active({})


def test_a_producing_command_refuses_an_active_block():
    with pytest.raises(RefusalError, match="describes more than one run") as caught:
        refuse_active_sweep_block(
            {"sweep": {"axes": {"epochs": [1, 2]}}}, invocation="train"
        )
    assert "Prepare the sweep instead" in str(caught.value)


def test_a_producing_command_runs_normally_with_an_inert_block():
    refuse_active_sweep_block({"sweep": {"gate": "runtime.config_id"}}, invocation="train")


# --- 7.10 prepare_sweep upgrades ---------------------------------------------


def test_assign_path_supports_sequence_indices():
    node = {"items": [{"lr": 0.1}, {"lr": 0.2}]}
    assign_path(node, "items.1.lr", 0.5)
    assert node == {"items": [{"lr": 0.1}, {"lr": 0.5}]}


def test_cross_field_validator_rejection_skips_while_field_typo_refuses(tmp_path):
    from pydantic import model_validator

    class ValidatedRoot(Root):
        batch_size: int = 4

        @model_validator(mode="after")
        def _check_combo(self) -> ValidatedRoot:
            if self.epochs == 20 and self.batch_size == 8:
                raise ValueError("epochs=20 incompatible with batch_size=8")
            return self

    hashes = HashRegistry(
        [FieldHash("config_hash", include=["experiment", "epochs", "lr", "batch_size"])],
        root_type=ValidatedRoot,
    )
    composed = {
        "experiment": {"name": "reef"},
        "epochs": 10,
        "lr": 0.1,
        "batch_size": 4,
        "sweep": {
            "gate": "runtime.config_id",
            "axes": {"epochs": [10, 20], "batch_size": [4, 8]},
        },
    }
    sweep_dir = tmp_path / "sweeps" / "skip_test"
    prep = prepare_sweep(
        composed,
        sweep_dir=sweep_dir,
        root_type=ValidatedRoot,
        command=TRAIN,
        hashes=hashes,
        cwd=tmp_path,  # also exercises default context=None
    )
    assert len(prep.children) == 3
    assert len(prep.skipped) == 1
    assert prep.skipped[0].values == {"epochs": 20, "batch_size": 8}
    assert any("skipped child" in w for w in prep.warnings)
    index = read_sweep_index(sweep_dir)
    assert len(index["skipped"]) == 1
    assert (sweep_dir / CONFIG_DIRNAME / "composed.yaml").is_file()

    # Zero valid combinations refused
    all_bad = {
        **composed,
        "sweep": {
            "gate": "runtime.config_id",
            "axes": {"epochs": [20], "batch_size": [8]},
        },
    }
    with pytest.raises(RefusalError, match="zero valid children remain"):
        prepare_sweep(
            all_bad,
            sweep_dir=tmp_path / "sweeps" / "all_bad",
            root_type=ValidatedRoot,
            command=TRAIN,
            hashes=hashes,
            cwd=tmp_path,
        )

    # Field-level type typo is STILL refused outright (not skipped)
    typo = {
        **composed,
        "sweep": {"gate": "runtime.config_id", "axes": {"epochs": [10, "not-an-int"]}},
    }
    with pytest.raises(RefusalError, match="failed schema validation"):
        prepare_sweep(
            typo,
            sweep_dir=tmp_path / "sweeps" / "typo",
            root_type=ValidatedRoot,
            command=TRAIN,
            hashes=hashes,
            cwd=tmp_path,
        )


def test_sweep_output_block_target_resolution_and_swept_axis_refusal(tmp_path):
    from honbu import OutputLeaf
    from honbu.sweeps import SweepOutputBlock

    class MySweepOutputs(SweepOutputBlock):
        dir_template: str | None = "sweeps/{experiment.name:slug}"
        summary: OutputLeaf = Field(default_factory=lambda: OutputLeaf(dir="summary"))
        plots: OutputLeaf = Field(default_factory=lambda: OutputLeaf(enabled=False, dir="plots"))

    class SweepOutRoot(Root):
        sweep_outputs: MySweepOutputs = Field(default_factory=MySweepOutputs)

    sweep_target = TargetSpec(
        "sweep_outputs.dir_template", "sweep_outputs.dir", "output_root"
    )
    composed = {
        "experiment": {"name": "reef v3"},
        "epochs": 10,
        "lr": 0.1,
        "sweep": {"gate": "runtime.config_id", "axes": {"epochs": [10, 20]}},
    }
    prep = prepare_sweep(
        composed,
        sweep_target=sweep_target,
        root_type=SweepOutRoot,
        command=TRAIN,
        hashes=HASHES,
        cwd=tmp_path,
    )
    assert prep.sweep_dir == (tmp_path / "runs" / "sweeps" / "reef-v3").resolve()
    assert prep.sweep_resolution is not None
    assert (prep.sweep_dir / "config" / "composed.yaml").is_file()
    assert (prep.sweep_dir / "config" / "resolved.yaml").is_file()
    assert (prep.sweep_dir / "config" / "index.json").is_file()

    # Refuses sweep_outputs.dir_template referencing a swept axis path
    bad_tpl = {
        **composed,
        "sweep_outputs": {"dir_template": "sweeps/{epochs}"},
    }
    with pytest.raises(RefusalError, match="references swept axis path"):
        prepare_sweep(
            bad_tpl,
            sweep_target=sweep_target,
            root_type=SweepOutRoot,
            command=TRAIN,
            hashes=HASHES,
            cwd=tmp_path,
        )


def test_prepare_sweep_built_in_compose_spec_and_child_warnings_deduplicated(tmp_path):
    class DataCfg(StrictModel):
        name: str
        uri: PortablePath

    class GroupRoot(Root):
        data: DataCfg

    (tmp_path / "configs" / "data").mkdir(parents=True)
    (tmp_path / "configs" / "config.yaml").write_text(
        "defaults:\n  - _self_\n  - data: a\nexperiment:\n  name: 'bad:name'\nepochs: 10\nlr: 0.1\n"
    )
    (tmp_path / "configs" / "data" / "a.yaml").write_text("name: a\nuri: /data/a\n")
    (tmp_path / "configs" / "data" / "b.yaml").write_text("name: b\nuri: /data/b\n")

    class WarnOutputs(OutputBlock):
        dir_template: str | None = "{experiment.name}/{runtime.config_id}"

    class WarnGroupRoot(GroupRoot):
        outputs: WarnOutputs = Field(default_factory=WarnOutputs)

    spec = ComposeSpec(packaged=None, local="configs")
    hashes = HashRegistry(
        [FieldHash("config_hash", include=["experiment", "epochs", "lr", "data"])],
        root_type=WarnGroupRoot,
    )
    # Non-sweep override lr=0.25 must be forwarded to every child!
    composed = compose_config(
        spec,
        overrides=["lr=0.25", "sweep.gate=runtime.config_id", "sweep.axes.data=[a,b]"],
        cwd=tmp_path,
    )
    prep = prepare_sweep(
        composed,
        sweep_dir=tmp_path / "sweeps" / "grp",
        root_type=WarnGroupRoot,
        command=TRAIN,
        hashes=hashes,
        compose_spec=spec,
        overrides=["lr=0.25", "sweep.gate=runtime.config_id", "sweep.axes.data=[a,b]"],
        cwd=tmp_path,
    )
    # Child warnings preserved and deduplicated (bad:name sanitized across children)
    sanit_warnings = [w for w in prep.warnings if "bad:name" in w]
    assert len(sanit_warnings) == 1
    # Verify non-sweep override lr=0.25 reached every child
    for child in prep.children:
        resolved_text = (child.run_dir / "config" / "resolved.yaml").read_text()
        assert "lr: 0.25" in resolved_text


def test_prepare_sweep_and_plan_sweep_support_authored_file_path_with_group_axes(tmp_path):
    from honbu.errors import DeclarationError
    from honbu.flow import compose_file
    from honbu.sweeps import plan_sweep, sweep_composers

    with pytest.raises(DeclarationError, match="requires compose_spec or file_path"):
        sweep_composers()

    class DataCfg(StrictModel):
        name: str
        uri: PortablePath

    class FileGroupRoot(Root):
        data: DataCfg

    # Packaged/local fallback tree holds group options; standalone file lives elsewhere.
    (tmp_path / "configs" / "data").mkdir(parents=True)
    (tmp_path / "configs" / "data" / "alpha.yaml").write_text("name: alpha\nuri: /data/alpha\n")
    (tmp_path / "configs" / "data" / "beta.yaml").write_text("name: beta\nuri: /data/beta\n")

    study = tmp_path / "studies" / "exp_a.yaml"
    study.parent.mkdir(parents=True)
    study.write_text(
        "defaults:\n  - _self_\n  - data: alpha\n"
        "experiment:\n  name: study-a\n"
        "epochs: 15\n"
        "lr: 0.1\n"
        "sweep:\n"
        "  gate: runtime.config_id\n"
        "  axes:\n"
        "    data: [alpha, beta]\n"
    )

    spec = ComposeSpec(packaged=None, local="configs")
    hashes = HashRegistry(
        [FieldHash("config_hash", include=["experiment", "epochs", "lr", "data"])],
        root_type=FileGroupRoot,
    )
    composed = compose_file(study, overrides=["lr=0.5"], compose_spec=spec, cwd=tmp_path)

    # plan_sweep forwards file_path cleanly for group shadow validation
    plan = plan_sweep(
        SweepBlock(gate="runtime.config_id", axes={"data": ["alpha", "beta"]}),
        composed=composed,
        root_type=FileGroupRoot,
        compose_spec=spec,
        file_path=study,
        overrides=["lr=0.5"],
        cwd=tmp_path,
    )
    assert len(plan) == 2

    prep = prepare_sweep(
        composed,
        sweep_dir=tmp_path / "sweeps" / "from_file",
        root_type=FileGroupRoot,
        command=TRAIN,
        hashes=hashes,
        compose_spec=spec,
        file_path=study,
        overrides=["lr=0.5"],
        context=CONTEXT,
        cwd=tmp_path,
    )
    assert len(prep.children) == 2
    seen_names: set[str] = set()
    for child in prep.children:
        resolved_text = (child.run_dir / "config" / "resolved.yaml").read_text()
        assert "name: study-a" in resolved_text
        assert "lr: 0.5" in resolved_text
        seen_names.add("alpha" if "name: alpha" in resolved_text else "beta")
    assert seen_names == {"alpha", "beta"}


# --- enable switch -----------------------------------------------------------


def test_an_absent_switch_means_enabled_in_both_checks():
    raw = {"sweep": {"axes": {"epochs": [1, 2]}}}
    assert sweep_is_active(raw)
    assert SweepBlock.model_validate(raw["sweep"]).is_active()


def test_a_disabled_block_is_inactive_in_both_checks_and_keeps_its_axes():
    raw = {"sweep": {"enabled": False, "axes": {"epochs": [1, 2]}}}
    assert not sweep_is_active(raw)
    block = SweepBlock.model_validate(raw["sweep"])
    assert not block.is_active() and block.declares_axes()
    refuse_active_sweep_block(raw, invocation="train")  # does not refuse


def test_preparing_a_disabled_block_is_refused(tmp_path):
    composed = swept(tmp_path, {"epochs": [10, 20]}, enabled=False)
    with pytest.raises(RefusalError, match="no active"):
        prepare(composed, tmp_path)


def test_a_disabled_sweep_runs_once_from_base_values_with_one_warning(tmp_path):
    from honbu.flow import initialize_run, resolve
    import yaml

    composed = swept(tmp_path, {"lr": [0.3, 0.4]}, enabled=False)
    composed["sweep"]["covariant_axes"] = {
        "sched": [{"epochs": 5, "experiment": {"name": "a"}}, {"epochs": 6, "experiment": {"name": "b"}}]
    }
    composed["outputs"] = {"dir_template": "single/{runtime.config_id}"}
    res = resolve(composed, root_type=Root, command=TRAIN, hashes=HASHES, context=CONTEXT, cwd=tmp_path)
    sweep_warnings = [w for w in res.warnings if w.startswith("sweep is disabled")]
    assert sweep_warnings == [
        "sweep is disabled; running base values: lr=0.1, epochs=10, experiment.name=reef"
    ]
    run = initialize_run(res, composed=composed, hashes=HASHES, argv_text="train")
    resolved = yaml.safe_load((run.run_dir / "config" / "resolved.yaml").read_text())
    stored = yaml.safe_load((run.run_dir / "config" / "composed.yaml").read_text())
    assert not resolved["sweep"]["axes"] and not resolved["sweep"]["covariant_axes"]
    assert resolved["sweep"]["enabled"] is True  # the default block, as in a child
    assert stored["sweep"]["enabled"] is False and stored["sweep"]["axes"] == {"lr": [0.3, 0.4]}


def test_re_enabling_by_override_restores_the_authored_axes(tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "config.yaml").write_text(
        "experiment:\n  name: reef\nepochs: 10\nlr: 0.1\n"
        f"output_root: {tmp_path / 'runs'}\n"
        "sweep:\n  enabled: false\n  gate: runtime.config_id\n  axes:\n    lr: [0.1, 0.2]\n"
    )
    spec = ComposeSpec(packaged=None, local="configs")
    off = compose_config(spec, cwd=tmp_path)
    on = compose_config(spec, overrides=["sweep.enabled=true"], cwd=tmp_path)
    assert not sweep_is_active(off)
    assert sweep_is_active(on)
    assert SweepBlock.model_validate(on["sweep"]).axes == {"lr": [0.1, 0.2]}


# --- preview -----------------------------------------------------------------


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def preview(composed, tmp_path, **kwargs):
    from honbu.sweeps import preview_sweep

    kwargs.setdefault("sweep_dir", tmp_path / "sweeps" / "one")
    kwargs.setdefault("root_type", Root)
    kwargs.setdefault("hashes", HASHES)
    return preview_sweep(
        composed,
        command=TRAIN,
        context=CONTEXT,
        cwd=tmp_path,
        argv_text="sweep prepare",
        **kwargs,
    )


def test_preview_writes_nothing(tmp_path):
    before = _tree(tmp_path)
    result = preview(swept(tmp_path, {"epochs": [10, 20], "lr": [0.1, 0.2]}), tmp_path)
    assert len(result) == 4 and {c.disposition for c in result.children} == {"new"}
    assert _tree(tmp_path) == before
    assert not (tmp_path / "sweeps").exists() and not (tmp_path / "runs").exists()


def test_preview_refuses_exactly_as_preparation_does(tmp_path):
    composed = swept(tmp_path, {"epochs": [10, 20]})
    blind = HashRegistry([FieldHash(name="config_hash", include=["experiment"])])
    messages = []
    with pytest.raises(RefusalError) as caught:
        preview(composed, tmp_path, hashes=blind)
    messages.append(str(caught.value))
    with pytest.raises(RefusalError) as caught:
        prepare_sweep(
            composed, root_type=Root, command=TRAIN, hashes=blind, context=CONTEXT,
            cwd=tmp_path, sweep_dir=tmp_path / "sweeps" / "one",
        )
    messages.append(str(caught.value))
    assert messages[0] == messages[1]
    assert "does not distinguish" in messages[0] or "varies by" in messages[0]


def test_preview_of_a_partly_run_sweep_reports_each_disposition(tmp_path):
    from tests.test_sweep_progress import finish

    first = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    for child in first.children:
        finish(child.run_dir)
    grown = preview(swept(tmp_path, {"epochs": [10, 20, 30, 40]}), tmp_path)
    assert [c.disposition for c in grown.children] == ["existing"] * 3 + ["new"]
    assert {c.state for c in grown.of("existing")} == {"completed"}

    shrunk = preview(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    retired = shrunk.of("retired")
    assert len(retired) == 1 and retired[0].values == {"epochs": 30}
    assert retired[0].state == "completed"


def test_preview_reports_validator_skips_with_their_reason(tmp_path):
    from pydantic import model_validator

    class Picky(Root):
        @model_validator(mode="after")
        def _no_big_lr_long(self):
            if self.lr > 0.15 and self.epochs > 15:
                raise ValueError("lr too high for long runs")
            return self

    composed = swept(tmp_path, {"epochs": [10, 20], "lr": [0.1, 0.2]})
    result = preview(composed, tmp_path, root_type=Picky)
    skipped = result.of("skipped")
    assert len(skipped) == 1 and "lr too high" in skipped[0].reason
    assert skipped[0].run_dir is None


def test_preparation_creates_exactly_what_preview_reported_new(tmp_path):
    from tests.test_sweep_progress import finish

    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    finish(first.children[0].run_dir)
    composed = swept(tmp_path, {"epochs": [10, 20, 30, 40]})
    seen = preview(composed, tmp_path)
    done = prepare(composed, tmp_path)
    assert {c.run_dir for c in seen.of("new")} == {c.run_dir for c in done.created}
    assert {c.run_dir for c in seen.of("existing")} == {
        c.run_dir for c in done.children if not c.created
    }


def test_render_sweep_plan_heads_with_counts_and_lists_each_child(tmp_path):
    from honbu.sweeps import render_sweep_plan

    prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    text = render_sweep_plan(preview(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path))
    lines = text.splitlines()
    assert lines[1] == "3 children: 1 new, 2 existing"
    assert "epochs" in lines[2] and "runtime.config_id" in lines[2]
    assert lines[3].startswith("0") and "existing (initialized)" in lines[3]
    assert lines[5].startswith("2") and lines[5].endswith("new")


# --- commands.txt, sweep hash provenance, detection --------------------------


def test_commands_list_one_resume_per_child(tmp_path):
    result = prepare(
        swept(tmp_path, {"epochs": [10, 20], "lr": [0.1, 0.2]}),
        tmp_path,
        argv_prefix=["dojo", "train"],
    )
    lines = (result.sweep_dir / "commands.txt").read_text().splitlines()
    assert lines == [
        f"dojo train --resolved {child.run_dir} --resume" for child in result.children
    ]


def test_commands_quote_paths_with_spaces(tmp_path):
    import shlex

    spaced = tmp_path / "with space"
    spaced.mkdir()
    composed = swept(spaced, {"epochs": [10, 20]})
    result = prepare(composed, spaced, argv_prefix=["dojo", "train"])
    for line, child in zip(
        (result.sweep_dir / "commands.txt").read_text().splitlines(), result.children
    ):
        assert shlex.split(line) == ["dojo", "train", "--resolved", str(child.run_dir), "--resume"]
        assert "'" in line


def test_commands_omit_completed_children_and_are_rewritten(tmp_path):
    from tests.test_sweep_progress import finish

    composed = swept(tmp_path, {"epochs": [10, 20, 30]})
    first = prepare(composed, tmp_path, argv_prefix=["x"])
    finish(first.children[0].run_dir)
    finish(first.children[1].run_dir)
    again = prepare(composed, tmp_path, argv_prefix=["x"])
    lines = (again.sweep_dir / "commands.txt").read_text().splitlines()
    assert lines == [f"x --resolved {first.children[2].run_dir} --resume"]


def test_no_prefix_writes_no_commands(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert not (result.sweep_dir / "commands.txt").exists()


def test_children_carry_the_sweep_hash(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    for child in result.children:
        record = json.loads((child.run_dir / CONFIG_DIRNAME / CHILD_COORDINATE_NAME).read_text())
        assert record["sweep_hash"] == result.sweep_hash
        assert record["sweep_id"] == result.sweep_id
        member = [e for e in Manifest.load(child.run_dir).data["timeline"] if e.get("event") == "sweep:member"]
        assert member and member[0]["sweep_hash"] == result.sweep_hash


def test_is_sweep_dir_tells_a_sweep_from_a_run(tmp_path):
    from honbu.sweeps import is_sweep_dir

    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert is_sweep_dir(result.sweep_dir)
    assert not is_sweep_dir(result.children[0].run_dir)
    assert not is_sweep_dir(tmp_path / "nowhere")


def test_the_index_records_the_validated_execution_policy(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    assert read_sweep_index(result.sweep_dir)["execution"] == {"on_error": "stop"}


# --- declared group override keys --------------------------------------------


class Backbone(StrictModel):
    name: str
    width: int = 1


class ImageInput(StrictModel):
    backbone: Backbone


class ModelBlock(StrictModel):
    image_input: ImageInput


class WithBackbone(Root):
    model: ModelBlock


BACKBONE_HASHES = HashRegistry(
    [FieldHash(name="config_hash", include=["experiment", "epochs", "model"])]
)


def _backbone_configs(tmp_path, *, base_extra: str = "") -> ComposeSpec:
    configs = tmp_path / "configs"
    (configs / "backbone" / "timm").mkdir(parents=True)
    (configs / "backbone" / "torchvision").mkdir(parents=True)
    (configs / "config.yaml").write_text(
        "defaults:\n  - backbone: timm/convnext_tiny\n  - _self_\n"
        "experiment:\n  name: reef\nepochs: 10\n"
        f"output_root: {tmp_path / 'runs'}\n"
        "outputs:\n  dir_template: '{runtime.sweep_id}/{runtime.config_id}'\n"
        "sweep:\n  gate: runtime.config_id\n"
        + base_extra
    )
    header = "# @package model.image_input.backbone\n"
    (configs / "backbone" / "timm" / "convnext_tiny.yaml").write_text(header + "name: convnext_tiny\n")
    (configs / "backbone" / "torchvision" / "efficientnet_b0.yaml").write_text(
        header + "name: efficientnet_b0\nwidth: 2\n"
    )
    return ComposeSpec(
        packaged=None,
        local="configs",
        group_paths={"model.image_input.backbone": "backbone"},
    )


AXIS = "sweep.axes.model.image_input.backbone=[timm/convnext_tiny,torchvision/efficientnet_b0]"


def _prepare_backbones(tmp_path, spec, overrides, *, fn=prepare_sweep):
    composed = compose_config(spec, overrides=overrides, cwd=tmp_path)
    return fn(
        composed,
        root_type=WithBackbone,
        command=TRAIN,
        hashes=BACKBONE_HASHES,
        context=CONTEXT,
        cwd=tmp_path,
        sweep_dir=tmp_path / "sweeps" / "bb",
        compose_spec=spec,
        overrides=overrides,
    )


def test_a_declared_group_path_composes_children_with_its_override_key(tmp_path):
    import yaml

    spec = _backbone_configs(tmp_path)
    result = _prepare_backbones(tmp_path, spec, [AXIS])
    names = {}
    for child in result.children:
        resolved = yaml.safe_load((child.run_dir / CONFIG_DIRNAME / "resolved.yaml").read_text())
        names[child.coordinate.values["model.image_input.backbone"]] = resolved["model"][
            "image_input"
        ]["backbone"]["name"]
    assert names == {
        "timm/convnext_tiny": "convnext_tiny",
        "torchvision/efficientnet_b0": "efficientnet_b0",
    }


def test_a_declared_group_shadowed_by_the_base_is_refused(tmp_path):
    spec = _backbone_configs(
        tmp_path, base_extra="model:\n  image_input:\n    backbone:\n      width: 7\n"
    )
    with pytest.raises(RefusalError, match="supplies 'model.image_input.backbone' directly"):
        _prepare_backbones(tmp_path, spec, [AXIS])


@pytest.mark.parametrize("contest", ["backbone=timm/convnext_tiny", "~backbone"])
def test_a_group_key_override_contests_a_declared_axis(tmp_path, contest):
    spec = _backbone_configs(tmp_path)
    composed = compose_config(spec, overrides=[AXIS], cwd=tmp_path)
    with pytest.raises(RefusalError, match="'model.image_input.backbone'") as caught:
        prepare_sweep(
            composed,
            root_type=WithBackbone,
            command=TRAIN,
            hashes=BACKBONE_HASHES,
            context=CONTEXT,
            cwd=tmp_path,
            sweep_dir=tmp_path / "sweeps" / "bb",
            compose_spec=spec,
            overrides=[AXIS, contest],
        )
    assert "sweep.axes.model.image_input.backbone=[...]" in str(caught.value)


def test_an_unknown_option_of_a_declared_group_is_refused_at_preview(tmp_path):
    from honbu.sweeps import preview_sweep

    spec = _backbone_configs(tmp_path)
    overrides = ["sweep.axes.model.image_input.backbone=[timm/convnext_tiny,timm/nope]"]
    before = _tree(tmp_path)
    with pytest.raises(RefusalError, match="option 'timm/nope'") as caught:
        _prepare_backbones(tmp_path, spec, overrides, fn=preview_sweep)
    assert "'model.image_input.backbone'" in str(caught.value)
    assert _tree(tmp_path) == before


def test_a_nested_sweep_output_block_is_not_anchored_to_the_cwd(tmp_path):
    """A SweepOutputBlock under ``sweep.outputs`` is an output block too: an
    ordinary run must leave its leaves relative, not absolutize them as inputs."""
    from honbu import DIRECTIVE, OutputLeaf
    from honbu.flow import resolve
    from honbu.sweeps import SweepOutputBlock

    class Report(SweepOutputBlock):
        dir_template: str | None = "sweeps/{sweep.name}"
        metrics: OutputLeaf = Field(default_factory=lambda: OutputLeaf(dir=Path("metrics")))

    class NamedSweep(SweepBlock):
        name: str | None = None
        outputs: Report = Field(default_factory=Report)

    class WithReport(Root):
        sweep: Annotated[NamedSweep, DIRECTIVE] = Field(default_factory=NamedSweep)

    composed = base(tmp_path)
    composed["outputs"] = {"dir_template": "single/{runtime.config_id}"}
    res = resolve(composed, root_type=WithReport, command=TRAIN, hashes=HASHES, context=CONTEXT, cwd=tmp_path)
    assert res.config.sweep.outputs.metrics.dir == Path("metrics")
    assert res.portable.sweep.outputs.metrics.dir == Path("metrics")


def test_a_parent_record_reaches_every_new_child_manifest(tmp_path):
    parent = {
        "run_dir": str(tmp_path / "parent"),
        "config_hash": "sha256:abc",
        "artifact_key": "best_checkpoint",
        "artifact": "checkpoints/best.ckpt",
    }
    result = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path, parent=parent)
    for child in result.children:
        recorded = Manifest.load(child.run_dir).data["parent"]
        assert recorded is not None and recorded["run_dir"] == parent["run_dir"]
        assert recorded["artifact"] == parent["artifact"]


# --- child identity ----------------------------------------------------------


def test_children_of_one_preparation_have_distinct_run_ids(tmp_path):
    result = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    run_ids = [Manifest.load(c.run_dir).data["identities"].get("run_id") for c in result.children]
    assert all(run_ids) and len(set(run_ids)) == 3
    assert [c.identities.get("run_id") for c in result.children] == run_ids


def test_re_preparing_records_an_existing_childs_own_identity(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    recorded = {c.gate_value: Manifest.load(c.run_dir).data["identities"] for c in first.children}
    again = prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    index = {e["gate"]: e["identities"] for e in read_sweep_index(again.sweep_dir)["children"]}
    for gate, identities in recorded.items():
        assert index[gate] == identities
    assert len({ids.get("run_id") for ids in index.values()}) == 3


def test_a_directory_that_is_not_this_sweeps_child_is_not_adopted(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    foreign = first.children[0].run_dir
    (foreign / CONFIG_DIRNAME / CHILD_COORDINATE_NAME).unlink()  # now a plain run
    before = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    with pytest.raises(RefusalError, match="not a sweep child"):
        prepare(swept(tmp_path, {"epochs": [10, 20, 30]}), tmp_path)
    assert sorted(p for p in tmp_path.rglob("*") if p.is_file()) == before


def test_another_sweeps_child_is_not_adopted(tmp_path):
    first = prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
    record = first.children[0].run_dir / CONFIG_DIRNAME / CHILD_COORDINATE_NAME
    data = json.loads(record.read_text())
    data["sweep_id"] = "someone-else"
    record.write_text(json.dumps(data))
    with pytest.raises(RefusalError, match="a child of sweep 'someone-else'"):
        prepare(swept(tmp_path, {"epochs": [10, 20]}), tmp_path)
