"""Capa 1 — envoltorio de puertas físicas (`physical_gates.py`) alineado con `CONTRATO.md`."""

from __future__ import annotations

import gsw
import numpy as np
import pytest

from ieo.validators.physical_gates import (
    check_density_inversion,
    check_gross_range,
    check_missing,
    check_pressure,
    check_qartod_spike,
    check_stuck_values,
    reference_coords_for_radial,
    run_physical_gates,
)
from ieo.validators.radial_contract import (
    QARTOD_FAIL,
    QARTOD_MISSING,
    QARTOD_NOT_EVALUATED,
    QARTOD_PASS,
    QARTOD_SUSPECT,
    RadialContractThresholds,
)

TH = RadialContractThresholds()


def _clean_profile(n: int = 60) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Perfil en presión (dbar) con termoclina real fuerte pero monótona: supera todas las puertas."""
    rng = np.random.default_rng(7)
    p = np.arange(1.0, float(n) + 1.0, 1.0)
    t = np.where(p < 10, 18.0, np.where(p < 20, 18.0 - 1.2 * (p - 10), 6.0))
    t = t + rng.normal(0.0, 0.005, p.size)
    s = 35.5 + 0.004 * p + rng.normal(0.0, 0.002, p.size)
    return p, t, s


def _two_level_sigma_step(*, p_base: float, dsigma: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Dos niveles de presión con un escalón de densidad potencial conocido `dsigma`."""
    p = np.array([p_base, p_base + 2.0])
    t = np.array([14.0, 14.0])
    lat, lon = 43.67, -5.58
    s0 = 35.5

    def sigma(sp: float, idx: int) -> float:
        sa = gsw.SA_from_SP(sp, p[idx], lon, lat)
        ct = gsw.CT_from_t(sa, t[idx], p[idx])
        return float(gsw.sigma0(sa, ct))

    target = sigma(s0, 0) + dsigma
    lo, hi = 26.0, 41.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if sigma(mid, 1) < target:
            lo = mid
        else:
            hi = mid
    return p, t, np.array([s0, 0.5 * (lo + hi)])


def test_thresholds_match_contrato_md() -> None:
    assert TH.temp_abs_min == pytest.approx(-2.0)
    assert TH.temp_abs_max == pytest.approx(32.0)
    assert TH.sal_abs_min == pytest.approx(0.0)
    assert TH.sal_abs_max == pytest.approx(42.0)
    assert TH.sal_coastal_suspect_min == pytest.approx(25.0)
    assert TH.density_inversion_threshold_kg_m3 == pytest.approx(0.03)
    assert TH.density_surface_boundary_dbar == pytest.approx(10.0)
    assert TH.spike_temp_fail_c == pytest.approx(6.0)
    assert TH.spike_sal_fail_psu == pytest.approx(0.9)


def test_pressure_gate_flags_negative_duplicate_and_reversal() -> None:
    p = np.array([-0.5, 2.0, 2.0, 1.8, 5.0, np.nan])
    qf = check_pressure(p)
    assert qf.tolist() == [QARTOD_FAIL, QARTOD_PASS, QARTOD_FAIL, QARTOD_FAIL, QARTOD_PASS, QARTOD_MISSING]


def test_gross_range_bounds_and_coastal_salinity() -> None:
    temp = np.array([-2.5, -2.0, 15.0, 32.0, 32.5, 15.0])
    sal = np.array([35.0, 35.0, 35.0, 35.0, 35.0, 18.0])
    bad = check_gross_range(temp, sal, thresholds=TH)
    assert bad.tolist() == [True, False, False, False, True, False]

    res = run_physical_gates(pressure=np.arange(1.0, 7.0), temp=temp, sal=sal, radial_id="gijon")
    assert res.qf_gross_range[5] == QARTOD_SUSPECT
    assert res.suspect[5]
    assert "coastal_salinity" in res.suspect_reasons[5]


def test_stuck_sensor_fail_and_suspect_runs() -> None:
    p, t, s = _clean_profile()
    t[10:13] = t[10]  # 3 niveles -> SUSPECT (Flag 3)
    t[25:30] = t[25]  # 5 niveles -> FAIL (Flag 4)
    stuck_fail = check_stuck_values(p, t, s, thresholds=TH)
    assert not stuck_fail[10:13].any()
    assert stuck_fail[25:30].all()

    res = run_physical_gates(pressure=p, temp=t, sal=s, radial_id="gijon")
    assert (res.qf_flatline[10:13] == QARTOD_SUSPECT).all()
    assert (res.qf_flatline[25:30] == QARTOD_FAIL).all()


def test_single_repeated_value_is_not_stuck() -> None:
    p, t, s = _clean_profile()
    t[30] = t[29]
    res = run_physical_gates(pressure=p, temp=t, sal=s, radial_id="gijon")
    assert (res.qf_flatline == QARTOD_PASS).all()


def test_clean_profile_passes_every_gate() -> None:
    p, t, s = _clean_profile()
    res = run_physical_gates(pressure=p, temp=t, sal=s, radial_id="gijon")
    assert not res.failed.any()
    assert not res.suspect.any()
    assert not res.missing.any()
    assert (res.qf_contract == QARTOD_PASS).all()


def test_density_inversion_surface_is_suspect_and_deep_is_fail() -> None:
    # Superficial (p = 6 dbar <= 10 dbar): Δσ0 = -0.05 < -0.03 -> Flag 3 (SUSPECT), no fail.
    p_surf, t_surf, s_surf = _two_level_sigma_step(p_base=4.0, dsigma=-0.05)
    fail_s, eval_s = check_density_inversion(p_surf, t_surf, s_surf, lat=43.67, lon=-5.58, thresholds=TH)
    assert eval_s[1] and not eval_s[0]
    assert not fail_s[1]
    res_s = run_physical_gates(pressure=p_surf, temp=t_surf, sal=s_surf, radial_id="gijon")
    assert res_s.qf_density.tolist() == [QARTOD_NOT_EVALUATED, QARTOD_SUSPECT]

    # Profundo (p = 52 dbar > 10 dbar): Δσ0 = -0.05 < -0.03 -> Flag 4 (FAIL).
    p_deep, t_deep, s_deep = _two_level_sigma_step(p_base=50.0, dsigma=-0.05)
    fail_d, eval_d = check_density_inversion(p_deep, t_deep, s_deep, lat=43.67, lon=-5.58, thresholds=TH)
    assert eval_d[1] and fail_d[1]
    res_d = run_physical_gates(pressure=p_deep, temp=t_deep, sal=s_deep, radial_id="gijon")
    assert res_d.qf_density.tolist() == [QARTOD_NOT_EVALUATED, QARTOD_FAIL]


def test_density_inversion_not_evaluated_without_salinity() -> None:
    p, t, _ = _clean_profile(10)
    sal = np.full_like(p, np.nan)
    fail, evaluated = check_density_inversion(p, t, sal, lat=43.5, lon=-6.0, thresholds=TH)
    assert not fail.any()
    assert not evaluated.any()


def test_qartod_spike_gate_replaces_old_vertical_jump() -> None:
    import ieo.validators.physical_gates as pg

    assert not hasattr(pg, "check_vertical_jump"), "check_vertical_jump (8-24 °C) debe estar eliminado"

    _p, t, s = _clean_profile(20)
    t[10] += 7.5
    qf = check_qartod_spike(t, s, thresholds=TH)
    assert qf[0] == QARTOD_NOT_EVALUATED
    assert qf[-1] == QARTOD_NOT_EVALUATED
    assert qf[10] == QARTOD_FAIL


def test_missing_salinity_alone_does_not_void_the_row() -> None:
    p = np.array([5.0, 10.0, 15.0, np.nan])
    t = np.array([15.0, 14.5, np.nan, 12.0])
    s = np.array([np.nan, np.nan, 35.1, 35.2])
    miss = check_missing(p, t, s)
    assert miss.tolist() == [False, False, True, True]


def test_reference_coords_fall_back_to_basin_default() -> None:
    assert reference_coords_for_radial("gijon") == (43.67, -5.58)
    assert reference_coords_for_radial("desconocido") == (43.50, -6.00)
    assert reference_coords_for_radial(None) == (43.50, -6.00)


def test_reasons_accumulate_per_row() -> None:
    p, t, s = _clean_profile(45)
    t[5] = 40.0       # gross_range (> 32) + qartod_spike + density_inversion
    t[25:31] = t[25]  # stuck_sensor (6 niveles)
    res = run_physical_gates(pressure=p, temp=t, sal=s, radial_id="gijon")
    assert "gross_range" in res.reasons[5]
    assert "qartod_spike" in res.reasons[5]
    assert res.reasons[27] == "stuck_sensor"
    assert res.reasons[40] == ""
    assert res.excluded_from_training.sum() >= 7
