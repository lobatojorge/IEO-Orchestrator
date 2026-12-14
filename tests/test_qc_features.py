"""Capa 2 — features en espacio de residuos (IF_new_methodology, Módulo 2)."""

from __future__ import annotations

import numpy as np

from ieo.pipelines.qc_features import (
    FEATURE_COLUMNS,
    build_feature_matrix,
    compute_climatological_residuals,
    compute_spike_scores,
    compute_vertical_gradients,
)


def _thermocline(n: int = 60) -> tuple[np.ndarray, np.ndarray]:
    """Termoclina real: caída de 12 °C en 10 m, pero perfectamente monótona."""
    z = np.arange(0.0, float(n), 1.0)
    t = np.where(z < 10, 18.0, np.where(z < 20, 18.0 - 1.2 * (z - 10), 6.0))
    return z, t


def test_gradient_is_absolute_change_per_metre() -> None:
    z = np.array([0.0, 1.0, 2.0, 3.0])
    v = np.array([10.0, 12.0, 8.0, 8.0])
    g = compute_vertical_gradients(z, v)
    assert g[1] == 2.0
    assert g[2] == 4.0  # magnitud, no signo
    assert g[3] == 0.0


def test_gradient_first_level_gets_segment_median_not_zero() -> None:
    """Un nivel sin derivada no es un nivel tranquilo."""
    z = np.array([0.0, 1.0, 2.0, 3.0])
    v = np.array([10.0, 12.0, 14.0, 16.0])
    g = compute_vertical_gradients(z, v)
    assert g[0] == 2.0


def test_monotonic_thermocline_has_near_zero_spike() -> None:
    """La distinción clave: una rampa fuerte pero suave no es un pico."""
    z, t = _thermocline()
    spike = compute_spike_scores(z, t)
    grad = compute_vertical_gradients(z, t)
    assert grad.max() >= 1.0, "la termoclina sí tiene gradiente fuerte"
    assert spike.max() <= 0.7, "pero no debe parecer un pico"


def test_single_level_excursion_scores_high_spike() -> None:
    z, t = _thermocline()
    t[40] += 6.0
    spike = compute_spike_scores(z, t)
    assert spike[40] >= 5.0
    assert spike[40] > 8.0 * max(float(np.median(spike)), 1e-6)


def test_nothing_is_computed_across_two_concatenated_casts() -> None:
    """Al reiniciar la profundidad empieza otro lance: no hay derivada entre ellos."""
    z = np.array([1.0, 2.0, 3.0, 1.0, 2.0, 3.0])
    v = np.array([10.0, 10.0, 10.0, 20.0, 20.0, 20.0])
    g = compute_vertical_gradients(z, v)
    assert g[3] == 0.0, "el primer nivel del segundo lance no deriva del fondo del primero"
    assert g.max() == 0.0


def test_residual_is_standardised_signed_distance_from_normal() -> None:
    values = np.array([10.0, 13.0, 4.0])
    median = np.array([10.0, 10.0, 10.0])
    spread = np.array([1.0, 1.0, 2.0])
    res = compute_climatological_residuals(values, median, spread)
    assert res.tolist() == [0.0, 3.0, -3.0], "el signo distingue calido de frio"


def test_residual_floors_the_spread_instead_of_dividing_by_zero() -> None:
    res = compute_climatological_residuals(
        np.array([10.5]), np.array([10.0]), np.array([0.0])
    )
    assert np.isfinite(res[0]) and res[0] > 0.0


def test_residual_removes_thermocline_bias() -> None:
    """
    Dos niveles igual de 'raros' respecto a su profundidad deben dar el mismo residuo,
    aunque sus temperaturas crudas difieran en 12 °C.
    """
    res = compute_climatological_residuals(
        np.array([18.5, 6.5]),      # superficie y fondo
        np.array([18.0, 6.0]),      # su normal respectiva
        np.array([0.5, 0.5]),
    )
    assert res[0] == res[1]


def test_feature_matrix_shape_and_finiteness() -> None:
    z, t = _thermocline()
    s = 35.5 + 0.004 * z
    fm = build_feature_matrix(depth=z, temp=t, sal=s)
    assert fm.x.shape == (z.size, 6)
    assert fm.columns == FEATURE_COLUMNS
    # Residuos con signo y spike QARTOD (<= 0 en tramos suaves): solo los gradientes son magnitudes.
    assert (fm.x[:, 2:4] >= 0.0).all()
    assert (fm.x[:, 4:6] <= 1e-9).all(), "una termoclina suave no tiene picos"
    assert np.isfinite(fm.x).all()


def test_feature_matrix_without_salinity_keeps_six_columns() -> None:
    z, t = _thermocline()
    fm = build_feature_matrix(depth=z, temp=t, sal=np.full_like(z, np.nan))
    assert fm.x.shape == (z.size, 6)
    assert fm.metrics["has_salinity"] is False
    assert np.allclose(fm.x[:, 1], 0.0)
    assert np.allclose(fm.x[:, 3], 0.0)
    assert np.allclose(fm.x[:, 5], 0.0)
