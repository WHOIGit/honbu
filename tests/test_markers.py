"""Dotted-path checks and axis kinds through toggle blocks and variant unions."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from honbu import DisabledToggle, StrictModel, Toggle, ToggleBlock
from honbu.core import check_field_path
from honbu.sweeps import axis_kind


class EarlyStop(ToggleBlock):
    enabled: bool = False
    patience: int = 10


class Cosine(ToggleBlock):
    type: Literal["cosine"] = "cosine"
    warmup: int = 0


class StepLR(ToggleBlock):
    type: Literal["step"] = "step"
    step_size: int = 10


class Root(StrictModel):
    early_stop: EarlyStop = Field(default_factory=EarlyStop)
    scheduler: Toggle[Cosine | StepLR] = Field(default_factory=DisabledToggle)
    epochs: int = 10


def test_a_single_shape_toggle_is_an_ordinary_submodel_path():
    assert check_field_path(Root, "early_stop.patience") is None
    assert check_field_path(Root, "early_stop.enabled") is None


def test_a_declaration_may_not_reach_inside_a_variant_union():
    problem = check_field_path(Root, "scheduler.warmup")
    assert problem is not None and problem.kind == "not_traversable"
    assert check_field_path(Root, "scheduler") is None


def test_an_axis_path_reaches_a_field_some_variant_declares():
    assert check_field_path(Root, "scheduler.warmup", traverse_containers=True) is None
    assert check_field_path(Root, "scheduler.step_size", traverse_containers=True) is None
    assert check_field_path(Root, "scheduler.enabled", traverse_containers=True) is None


def test_an_axis_path_no_variant_declares_is_refused_naming_the_variants():
    problem = check_field_path(Root, "scheduler.bogus", traverse_containers=True)
    assert problem is not None and problem.kind == "unknown_field"
    assert "Cosine" in problem.message and "StepLR" in problem.message


def test_the_composed_discriminator_narrows_which_variant_an_axis_may_address():
    data = {"scheduler": {"type": "step"}}
    assert check_field_path(Root, "scheduler.step_size", data=data, traverse_containers=True) is None
    problem = check_field_path(Root, "scheduler.warmup", data=data, traverse_containers=True)
    assert problem is not None and "warmup" in problem.message


def test_option_names_over_a_toggle_field_are_a_group_axis():
    assert axis_kind(Root, "scheduler", ["none", "cosine"]) == "group"
    assert axis_kind(Root, "early_stop", ["off", "on"]) == "group"
    assert axis_kind(Root, "scheduler.warmup", [0, 2]) == "path"
    assert axis_kind(Root, "epochs", [1, 2]) == "path"
