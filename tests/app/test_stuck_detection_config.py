from __future__ import annotations

import pytest

from sciencehands.app.base_runner import stuck_detection_enabled


def test_missing_key_enables_stuck_detection() -> None:
    """Default-on: an unbounded agent monologue must be caught unless opted out."""
    assert stuck_detection_enabled({"role": "coadvisor"}) is True


def test_explicit_false_disables_stuck_detection() -> None:
    assert stuck_detection_enabled({"stuck_detection": False}) is False


def test_explicit_true_enables_stuck_detection() -> None:
    assert stuck_detection_enabled({"stuck_detection": True}) is True


@pytest.mark.parametrize("bad_value", ["false", "true", "", 0, 1, None, [], {}])
def test_non_bool_values_are_rejected(bad_value: object) -> None:
    """`stuck_detection: "false"` must not silently read as enabled."""
    with pytest.raises(RuntimeError, match="stuck_detection"):
        stuck_detection_enabled({"stuck_detection": bad_value})


def test_error_names_the_role_for_diagnosis() -> None:
    with pytest.raises(RuntimeError, match="coadvisor"):
        stuck_detection_enabled({"role": "coadvisor", "stuck_detection": "no"})
