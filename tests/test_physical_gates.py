"""Capa 1 — puertas físicas deterministas (IF_new_methodology, Módulo 1)."""

from __future__ import annotations

import numpy as np
import pytest

from ieo.validation.physical_gates import (
    check_density_inversion,
    check_gross_range,
    check_missing,
    check_stuck_values,
    check_vertical_jump,
    reference_coords_for_radial,
    run_physical_gates,
)
from ieo.validation.radial_contract import RadialContractThresholds

TH = RadialContractThresholds()


def _clean_profile(n: int = 60) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Perfil con termoclina real: fuerte pero monótona, no debe disparar nada."""
    rng = np.random.default_rng(7)
    z = np.arange(0.0, float(n), 1.0)
    t = np.where(z < 10, 18.0, np.where(z < 20, 18.0 - 1.2 * (z - 10), 6.0))
    t = t + rng.normal(0.0, 0.01, z.size)
    s = 35.5 + 0.004 * z + rng.normal(0.0, 0.005, z.size)
    return z, t, s


def test_new_gross_range_bounds_match_methodology() -> None:
    assert TH.temp_abs_min == pytest.approx(-2.5)
    assert TH.temp_abs_max == pytest.approx(40.0)
    assert TH.sal_abs_min == pytest.approx(2.0)
    assert TH.sal_abs_max == pytest.approx(42.0)


def test_gross_range_flags_only_impossible_values() -> None:
    temp = np.array([-3.0, -2.0, 15.0, 39.9, 41.0])
    sal = np.array([35.0, 35.0, 35.0, 35.0, 35.0])
    bad = check_gross_range(temp, sal, thresholds=TH)
    assert bad.tolist() == [True, False, False, False, True]


def test_gross_range_flags_fresh_and_hypersaline() -> None:
    temp = np.full(3, 15.0)
    sal = np.array([1.0, 35.0, 43.0])
    assert check_gross_range(temp, sal, thresholds=TH).tolist() == [True, False, True]


def test_gross_range_ignores_nulls() -> None:
    temp = np.array([np.nan, 15.0])
    sal = np.array([35.0, np.nan])
    assert not check_gross_range(temp, sal, thresholds=TH).any()


def test_stuck_sensor_detected_over_sustained_run() -> None:
    z, t, s = _clean_profile()
    t[25:31] = t[25]  # seis niveles congelados mientras la sonda sigue bajando
    stuck = check_stuck_values(z, t, s, thresholds=TH)
    assert stuck[25:31].all()
    assert int(stuck.sum()) == 6


def test_single_repeated_value_is_not_stuck() -> None:
    """Un valor repetido una vez es resolución del sensor, no avería."""
    z, t, s = _clean_profile()
    t[30] = t[29]
    assert not check_stuck_values(z, t, s, thresholds=TH).any()


def test_clean_profile_passes_every_gate() -> None:
    z, t, s = _clean_profile()
    res = run_physical_gates(depth=z, temp=t, sal=s, radial_id="gijon")
    assert not res.failed.any()
    assert res.metrics["n_fail_gross_range"] == 0
    assert res.metrics["n_fail_stuck"] == 0
    assert res.metrics["n_fail_density_inversion"] == 0


def test_density_inversion_detected() -> None:
    """Agua progresivamente más dulce (y ligera) debajo: hidrostáticamente imposible."""
    pytest.importorskip("gsw")
    z, t, s = _clean_profile()
    s[50:55] = [35.7, 34.0, 33.0, 32.0, 31.0]
    fail, evaluated = check_density_inversion(
        z, t, s, lat=43.67, lon=-5.58, thresholds=TH
    )
    assert fail[51:55].all()
    assert evaluated[1:].all()


def test_density_inversion_not_evaluated_without_salinity() -> None:
    pytest.importorskip("gsw")
    z, t, _ = _clean_profile()
    sal = np.full_like(z, np.nan)
    fail, evaluated = check_density_inversion(z, t, sal, lat=43.5, lon=-6.0, thresholds=TH)
    assert not fail.any()
    assert not evaluated.any()


def test_reference_coords_fall_back_to_basin_default() -> None:
    assert reference_coords_for_radial("gijon") == (43.67, -5.58)
    assert reference_coords_for_radial("desconocido") == (43.50, -6.00)
    assert reference_coords_for_radial(None) == (43.50, -6.00)


def test_reasons_accumulate_per_row() -> None:
    z, t, s = _clean_profile()
    t[5] = 95.0
    t[25:31] = t[25]
    res = run_physical_gates(depth=z, temp=t, sal=s, radial_id="gijon")
    assert "gross_range" in res.reasons[5]
    assert res.reasons[27] == "stuck_sensor"
    assert res.reasons[40] == ""


def _two_level_sigma_step(*, deep: bool, dsigma: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Dos niveles contiguos con un escalón de densidad conocido, en superficie o en profundidad.

    Se fabrica el escalón moviendo la salinidad: a T y p fijas, sigma0 es monótona en S, así que
    se busca el incremento de S que produce el delta sigma0 pedido.
    """
    gsw = pytest.importorskip("gsw")
    base_depth = 300.0 if deep else 10.0
    z = np.array([base_depth, base_depth + 5.0])
    t = np.array([12.0, 12.0])
    lat, lon = 43.67, -5.58

    p = gsw.p_from_z(-z, lat)
    s0 = 35.5

    def sigma(sp: float, idx: int) -> float:
        sa = gsw.SA_from_SP(sp, p[idx], lon, lat)
        ct = gsw.CT_from_t(sa, t[idx], p[idx])
        return float(gsw.sigma0(sa, ct))

    target = sigma(s0, 0) + dsigma
    lo, hi = 30.0, 40.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if sigma(mid, 1) < target:
            lo = mid
        else:
            hi = mid
    return z, t, np.array([s0, 0.5 * (lo + hi)])


def test_small_inversion_is_tolerated_in_the_mixed_layer() -> None:
    """
    G2-2: en la capa de mezcla (p ≤ 100 dbar) el viento genera inversiones pequeñas reales.

    Un escalón de −0.05 kg/m³ está entre las dos tolerancias: por debajo de 0.08 (superficie,
    se tolera) y por encima de 0.03 (profundidad, se marca).
    """
    z, t, s = _two_level_sigma_step(deep=False, dsigma=-0.05)
    fail, evaluated = check_density_inversion(z, t, s, lat=43.67, lon=-5.58, thresholds=TH)
    assert evaluated[1]
    assert not fail[1], "0.05 < 0.08: tolerable en superficie"


def test_same_small_inversion_is_flagged_in_deep_water() -> None:
    z, t, s = _two_level_sigma_step(deep=True, dsigma=-0.05)
    fail, evaluated = check_density_inversion(z, t, s, lat=43.67, lon=-5.58, thresholds=TH)
    assert evaluated[1]
    assert fail[1], "0.05 > 0.03: sospechoso en agua estratificada"


def test_large_inversion_is_flagged_anywhere() -> None:
    for deep in (False, True):
        z, t, s = _two_level_sigma_step(deep=deep, dsigma=-0.5)
        fail, _ = check_density_inversion(z, t, s, lat=43.67, lon=-5.58, thresholds=TH)
        assert fail[1], f"una inversión grande se marca también en deep={deep}"


def test_layered_tolerances_match_the_methodology() -> None:
    assert TH.density_dt_upper_kg_m3 == pytest.approx(0.08)
    assert TH.density_dt_deep_kg_m3 == pytest.approx(0.03)
    assert TH.density_layer_boundary_dbar == pytest.approx(100.0)


def test_moderate_vertical_jump_is_suspect_not_bad() -> None:
    """
    Banda B (Δz 2,5–5 m): aviso a partir de 8 °C, error a partir de 23 °C.

    Un salto de 10 °C en 4 m es raro pero no imposible: Flag 3, no Flag 4.
    """
    z = np.array([10.0, 14.0])
    t = np.array([18.0, 8.0])
    error, warn = check_vertical_jump(z, t, kind="temperature", thresholds=TH)
    assert not error[1]
    assert warn[1]


def test_extreme_vertical_jump_is_an_error() -> None:
    z = np.array([10.0, 14.0])
    t = np.array([40.0, 10.0])  # 30 °C en 4 m
    error, warn = check_vertical_jump(z, t, kind="temperature", thresholds=TH)
    assert error[1]
    assert not warn[1], "un error no se degrada a aviso"


def test_jump_outside_the_depth_bands_is_ignored() -> None:
    """Δz < 2,5 m es ruido del sensor; Δz > 15 m ya no es un gradiente local."""
    for dz in (1.0, 30.0):
        z = np.array([10.0, 10.0 + dz])
        t = np.array([18.0, 4.0])
        error, warn = check_vertical_jump(z, t, kind="temperature", thresholds=TH)
        assert not error.any() and not warn.any(), f"Δz={dz} no debe evaluarse"


def test_salinity_jump_uses_psu_thresholds() -> None:
    z = np.array([10.0, 14.0])
    s = np.array([35.5, 31.0])  # 4,5 PSU en 4 m: aviso (3) pero no error (8)
    error, warn = check_vertical_jump(z, s, kind="salinity", thresholds=TH)
    assert warn[1] and not error[1]


def test_real_thermocline_is_not_suspect() -> None:
    z, t, s = _clean_profile()
    res = run_physical_gates(depth=z, temp=t, sal=s, radial_id="gijon")
    assert not res.suspect.any(), "una termoclina de 1,2 °C/m no debe ser dudosa"
    assert not res.fail_jump.any()


def test_rows_without_any_measurement_are_missing() -> None:
    z = np.array([5.0, 10.0, 15.0, np.nan])
    t = np.array([15.0, np.nan, np.nan, 12.0])
    s = np.array([35.0, 35.1, np.nan, 35.2])
    miss = check_missing(z, t, s)
    assert miss.tolist() == [False, False, True, True]


def test_missing_salinity_alone_does_not_void_the_row() -> None:
    """Si falta S pero hay T, la fila sigue siendo calificable."""
    z = np.array([5.0, 10.0])
    t = np.array([15.0, 14.5])
    s = np.array([np.nan, np.nan])
    assert not check_missing(z, t, s).any()


def test_gates_report_the_new_counters() -> None:
    z, t, s = _clean_profile()
    t[30] = 95.0
    res = run_physical_gates(depth=z, temp=t, sal=s, radial_id="gijon")
    for key in (
        "n_missing",
        "n_fail_vertical_jump",
        "n_suspect_vertical_jump",
        "n_fail_gross_range",
    ):
        assert key in res.metrics
    assert res.metrics["n_fail_gross_range"] == 1
    assert res.excluded_from_training.sum() >= 1
