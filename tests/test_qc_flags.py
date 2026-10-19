"""Capa 5 — escala IODE de nivel primario (IOC Manuals and Guides 54, Vol. 3)."""

from __future__ import annotations

import numpy as np

from ieo.observability.qc_flags import (
    FLAG_BAD,
    FLAG_GOOD,
    FLAG_MISSING,
    FLAG_NOT_EVALUATED,
    FLAG_PRECEDENCE,
    FLAG_SUSPECT,
    REASON_IF,
    REASON_MISSING,
    REASON_NOT_EVALUATED,
    assign_qc_flags,
)


def _args(n: int) -> dict:
    return {
        "physical_fail": np.zeros(n, dtype=bool),
        "physical_reasons": [""] * n,
        "scores": np.zeros(n, dtype=float),
        "threshold": 1.0,
        "evaluated": np.ones(n, dtype=bool),
    }


def test_codes_match_the_iode_primary_scale() -> None:
    """IODE define 1/2/3/4/9 y **no** define el 0 (ese es de SeaDataNet L20)."""
    assert (FLAG_GOOD, FLAG_NOT_EVALUATED, FLAG_SUSPECT, FLAG_BAD, FLAG_MISSING) == (1, 2, 3, 4, 9)
    assert 0 not in FLAG_PRECEDENCE
    assert FLAG_PRECEDENCE == (9, 4, 3, 2, 1)


def test_clean_rows_are_flag_1() -> None:
    assert assign_qc_flags(**_args(3)).flags.tolist() == [FLAG_GOOD] * 3


def test_physical_failure_is_flag_4_with_its_reason() -> None:
    a = _args(3)
    a["physical_fail"] = np.array([False, True, False])
    a["physical_reasons"] = ["", "density_inversion", ""]
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_GOOD, FLAG_BAD, FLAG_GOOD]
    assert res.reasons[1] == "density_inversion"


def test_score_at_or_above_threshold_is_flag_4() -> None:
    a = _args(3)
    a["scores"] = np.array([0.5, 1.0, 1.5])
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_GOOD, FLAG_BAD, FLAG_BAD]
    assert res.reasons[1] == REASON_IF


def test_non_critical_test_is_flag_3() -> None:
    a = _args(3)
    a["suspect"] = np.array([False, True, False])
    a["suspect_reasons"] = ["", "vertical_jump_moderate", ""]
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_GOOD, FLAG_SUSPECT, FLAG_GOOD]
    assert res.reasons[1] == "vertical_jump_moderate"


def test_rows_without_data_are_flag_9() -> None:
    a = _args(2)
    a["missing"] = np.array([True, False])
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_MISSING, FLAG_GOOD]
    assert res.reasons[0] == REASON_MISSING


def test_unevaluated_rows_are_flag_2() -> None:
    a = _args(3)
    a["evaluated"] = np.array([True, False, False])
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_GOOD, FLAG_NOT_EVALUATED, FLAG_NOT_EVALUATED]
    assert res.reasons[1] == REASON_NOT_EVALUATED


def test_precedence_missing_beats_everything() -> None:
    """Sin dato no hay nada que calificar, ni siquiera para condenarlo."""
    a = _args(1)
    a["missing"] = np.array([True])
    a["physical_fail"] = np.array([True])
    a["physical_reasons"] = ["gross_range"]
    a["suspect"] = np.array([True])
    a["evaluated"] = np.array([False])
    assert assign_qc_flags(**a).flags.tolist() == [FLAG_MISSING]


def test_precedence_bad_beats_suspect() -> None:
    """Un fallo crítico manda sobre un aviso."""
    a = _args(1)
    a["physical_fail"] = np.array([True])
    a["physical_reasons"] = ["stuck_sensor"]
    a["suspect"] = np.array([True])
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_BAD]
    assert res.reasons[0] == "stuck_sensor"


def test_precedence_suspect_beats_not_evaluated() -> None:
    """Una fila que falló un test no crítico sí fue evaluada: informa más que "no la miré"."""
    a = _args(1)
    a["suspect"] = np.array([True])
    a["suspect_reasons"] = ["vertical_jump_moderate"]
    a["evaluated"] = np.array([False])
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_SUSPECT]
    assert res.reasons[0] == "vertical_jump_moderate"


def test_physics_beats_not_evaluated() -> None:
    a = _args(2)
    a["physical_fail"] = np.array([True, False])
    a["physical_reasons"] = ["gross_range", ""]
    a["evaluated"] = np.zeros(2, dtype=bool)
    assert assign_qc_flags(**a).flags.tolist() == [FLAG_BAD, FLAG_NOT_EVALUATED]


def test_without_a_calibrated_threshold_only_physics_condemns() -> None:
    a = _args(3)
    a["threshold"] = None
    a["scores"] = np.array([10.0, 20.0, 30.0])
    a["physical_fail"] = np.array([True, False, False])
    a["physical_reasons"] = ["stuck_sensor", "", ""]
    res = assign_qc_flags(**a)
    assert res.flags.tolist() == [FLAG_BAD, FLAG_GOOD, FLAG_GOOD]
    assert res.metrics["n_bad_isolation_forest"] == 0


def test_metrics_count_every_flag() -> None:
    a = _args(5)
    a["missing"] = np.array([True, False, False, False, False])
    a["physical_fail"] = np.array([False, True, False, False, False])
    a["physical_reasons"] = ["", "gross_range", "", "", ""]
    a["suspect"] = np.array([False, False, True, False, False])
    a["evaluated"] = np.array([True, True, True, False, True])
    m = assign_qc_flags(**a).metrics
    assert (m["n_flag_9"], m["n_flag_4"], m["n_flag_3"], m["n_flag_2"], m["n_flag_1"]) == (1, 1, 1, 1, 1)


def test_usable_rows_exclude_bad_and_missing() -> None:
    a = _args(4)
    a["missing"] = np.array([True, False, False, False])
    a["physical_fail"] = np.array([False, True, False, False])
    a["physical_reasons"] = ["", "gross_range", "", ""]
    a["suspect"] = np.array([False, False, True, False])
    res = assign_qc_flags(**a)
    assert res.is_usable.tolist() == [False, False, True, True]
