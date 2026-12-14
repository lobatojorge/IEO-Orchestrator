"""Capa 3 — Isolation Forest sobre la matriz de residuos (IF_new_methodology, Módulo 3)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from ieo.monitoring.anomaly import (
    CONTAMINATION_AUTO,
    MERGED_STRATUM_SUFFIX,
    STRATUM_NONE,
    IsolationForestConfig,
    detect_anomalies_isolation_forest,
    fit_isolation_forest_bundle,
)
from ieo.monitoring.qc_flags import FLAG_BAD, FLAG_GOOD, FLAG_NOT_EVALUATED
from ieo.pipelines.qc_features import FEATURE_COLUMNS


def _profile_df(n: int = 40, *, spike_at: int | None = None, delta: float = 6.0) -> pl.DataFrame:
    rng = np.random.default_rng(11)
    z = np.arange(0.0, float(n), 1.0)
    t = np.where(z < 10, 18.0, np.where(z < 20, 18.0 - 1.2 * (z - 10), 6.0))
    t = t + rng.normal(0.0, 0.01, z.size)
    s = 35.5 + 0.004 * z + rng.normal(0.0, 0.005, z.size)
    if spike_at is not None:
        t[spike_at] += delta
    return pl.DataFrame(
        {
            "row_id": list(range(n)),
            "profundidad_m": z,
            "temperatura_c": t,
            "salinidad_psu": s,
            "radial_id": ["gijon"] * n,
            "estacion": ["2"] * n,
        }
    )


def _run(df: pl.DataFrame, *, train_df: pl.DataFrame | None = None, **kwargs):
    cfg = IsolationForestConfig(n_estimators=48)
    with tempfile.TemporaryDirectory() as tmp:
        train_path = Path(tmp) / "train.ctd_canonical.parquet"
        src = df if train_df is None else train_df
        src.write_parquet(train_path)
        bundle = fit_isolation_forest_bundle(
            [train_path] if not src.is_empty() else [],
            climatology=None,
            config=cfg,
            n_jobs=1,
        )
    return detect_anomalies_isolation_forest(
        df=df,
        row_id_col="row_id",
        config=cfg,
        run_id="test",
        source_file="test.parquet",
        model_bundle=bundle,
        n_jobs=1,
        **kwargs,
    )


def test_contamination_defaults_to_auto() -> None:
    """Ya no se impone que un 5 % de cada estrato sea malo."""
    assert IsolationForestConfig().contamination == CONTAMINATION_AUTO
    assert IsolationForestConfig().n_estimators == 150


def test_detect_anomalies_on_readonly_numpy_view() -> None:
    """Regresión sabr417: matrices de solo lectura devueltas por polars."""
    df = _profile_df()
    arr = df.select(["profundidad_m", "temperatura_c", "salinidad_psu"]).to_numpy()
    arr.setflags(write=False)
    assert not arr.flags.writeable

    outs = _run(df)
    assert outs.clean.height >= 1
    assert "anomaly_score" in outs.clean.columns
    assert "qc_flag" in outs.clean.columns


def test_isolation_forest_uses_the_six_residual_features() -> None:
    outs = _run(_profile_df())
    assert outs.metrics["feature_mode"] == "residual_features"
    assert tuple(outs.metrics["feature_columns"]) == FEATURE_COLUMNS
    assert outs.metrics["n_features"] == 6


def test_score_is_higher_for_more_anomalous_rows() -> None:
    """
    S(x) = -decision_function: más grande = más aislado.

    Se usa un pico **frío**: enfría el nivel 30, que se vuelve más denso y por tanto sigue
    siendo estable respecto al de arriba. La inversión aparece en el nivel 31, que es el que
    sale del entrenamiento. El 30 sigue puntuándose y debe ser el más extremo.
    """
    outs = _run(_profile_df(spike_at=30, delta=-6.0))
    scores = outs.audit_log["anomaly_score"].to_numpy()
    finite = np.isfinite(scores)
    assert finite[30]
    best = int(np.nanargmax(np.where(finite, scores, -np.inf)))
    assert best == 30


def test_rows_failing_physics_are_excluded_from_training() -> None:
    """
    G2-1: un valor imposible no debe participar en la construcción de los árboles.

    Un pico cálido de +6 °C genera inversión de densidad en su propio nivel, así que ese nivel
    queda fuera del entrenamiento y sin puntuación: ya tiene Flag 4 por física y no necesita
    al modelo.
    """
    pytest.importorskip("gsw")
    outs = _run(_profile_df(spike_at=30, delta=6.0), threshold=None)
    audit = outs.audit_log
    scores = audit["anomaly_score"].to_numpy()
    flags = audit["qc_flag"].to_list()
    assert not np.isfinite(scores[30]), "la fila condenada no debe tener puntuación"
    assert flags[30] == FLAG_BAD
    assert outs.metrics["n_excluded_from_training"] >= 1
    assert audit["stratum"].to_list()[30] == STRATUM_NONE
    # El resto del perfil sí se evalúa.
    assert np.isfinite(scores[:30]).all()


def test_gross_range_failure_is_excluded_from_training() -> None:
    """G2-1 sin depender de gsw: fuera de rango bruto tampoco entrena ni recibe puntuación."""
    outs = _run(_profile_df(spike_at=30, delta=80.0), threshold=None)
    audit = outs.audit_log
    scores = audit["anomaly_score"].to_numpy()
    flags = audit["qc_flag"].to_list()
    assert not np.isfinite(scores[30]), "la fila condenada no debe tener puntuación"
    assert flags[30] == FLAG_BAD
    assert outs.metrics["n_excluded_from_training"] >= 1
    assert audit["stratum"].to_list()[30] == STRATUM_NONE
    assert np.isfinite(scores[:30]).all()


def test_physical_failure_is_condemned_without_the_model() -> None:
    df = _profile_df()
    t = df["temperatura_c"].to_list()
    t[7] = 95.0  # imposible: fuera del rango bruto
    df = df.with_columns(pl.Series("temperatura_c", t))
    outs = _run(df, threshold=None)
    flags = outs.audit_log["qc_flag"].to_list()
    assert flags[7] == FLAG_BAD
    assert outs.metrics["flags_n_bad_isolation_forest"] == 0, "sin umbral el IF no condena solo"


def test_small_stratum_is_not_evaluated_instead_of_clean() -> None:
    df = _profile_df(n=6)
    outs = _run(df, threshold=0.0)
    flags = outs.audit_log["qc_flag"].to_list()
    assert set(flags) <= {FLAG_NOT_EVALUATED, FLAG_BAD}
    assert outs.metrics["n_not_evaluated"] >= 1
    assert "stratum_too_small_to_evaluate" in outs.audit_log["qc_reason"].to_list()


def test_real_thermocline_is_not_flagged() -> None:
    """El sesgo que elimina la metodología: la termoclina no es una avería."""
    outs = _run(_profile_df(), threshold=None)
    flags = np.asarray(outs.audit_log["qc_flag"].to_list())
    assert not (flags[10:21] == FLAG_BAD).any()


def test_audit_records_flag_reason_and_threshold() -> None:
    outs = _run(_profile_df(spike_at=30), threshold=0.2)
    for col in ("qc_flag", "qc_reason", "anomaly_score", "threshold", "climatology_scope"):
        assert col in outs.audit_log.columns
    assert outs.audit_log["threshold"].to_list()[0] == 0.2


def test_scored_frame_keeps_every_row() -> None:
    df = _profile_df()
    outs = _run(df, threshold=0.2)
    assert outs.scored is not None
    assert outs.scored.height == df.height
    assert outs.clean.height + outs.anomalies.height == df.height


def test_empty_frame_returns_empty_outputs() -> None:
    outs = _run(pl.DataFrame())
    assert outs.metrics["n_rows"] == 0
    assert outs.clean.is_empty()


def _coarse_profile_df(n: int = 40) -> pl.DataFrame:
    """
    Perfil con muestreo cada 5 m, como los CTD reales del repositorio.

    Con bandas (0-20], (20-100], (100-inf) la banda de superficie solo recoge 3 niveles
    (5, 10 y 15 m): por debajo del mínimo de 10 y, antes de G3-11, sin evaluar.
    """
    rng = np.random.default_rng(5)
    z = np.arange(1, n + 1, dtype=float) * 5.0
    t = np.where(z < 50, 18.0 - 0.06 * z, 15.0 - 0.02 * z) + rng.normal(0.0, 0.01, n)
    s = 35.4 + 0.002 * z + rng.normal(0.0, 0.005, n)
    return pl.DataFrame(
        {
            "row_id": list(range(n)),
            "profundidad_m": z,
            "temperatura_c": t,
            "salinidad_psu": s,
            "radial_id": ["gijon"] * n,
            "estacion": ["2"] * n,
        }
    )


def test_surface_band_is_evaluated_via_the_merged_stratum() -> None:
    """G3-11: la capa de mezcla ya no se queda sistemáticamente sin evaluar."""
    df = _coarse_profile_df()
    outs = _run(df, threshold=None)
    audit = outs.audit_log
    surface = audit.head(3)  # 5, 10 y 15 m

    assert surface["qc_flag"].to_list() == [FLAG_GOOD] * 3, "la superficie debe evaluarse"
    assert all(s.endswith(MERGED_STRATUM_SUFFIX) for s in surface["stratum"].to_list())
    assert np.isfinite(surface["anomaly_score"].to_numpy()).all()
    assert outs.metrics["n_not_evaluated"] == 0
    assert any(s.endswith(MERGED_STRATUM_SUFFIX) for s in outs.metrics["strata"])


def test_merged_stratum_only_absorbs_the_short_bands() -> None:
    """Las bandas con filas suficientes mantienen su propio modelo."""
    outs = _run(_coarse_profile_df(), threshold=None)
    strata = outs.audit_log["stratum"].to_list()
    assert any(s == "gijon|20-100" for s in strata), "la banda poblada conserva su estrato"
    assert any(s.endswith(MERGED_STRATUM_SUFFIX) for s in strata)


def test_stratum_still_too_small_after_merging_is_not_evaluated() -> None:
    """Si ni agrupando se llega al mínimo, se dice que no se ha evaluado."""
    outs = _run(_coarse_profile_df(n=4), threshold=None)
    audit = outs.audit_log
    assert audit["qc_flag"].to_list() == [FLAG_NOT_EVALUATED] * 4
    assert set(audit["stratum"].to_list()) == {STRATUM_NONE}
