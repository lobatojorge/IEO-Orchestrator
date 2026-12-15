"""
Tests del Contrato de Datos (`radial_contract.py`) — Especificación `CONTRATO.md`.

Cubre:
1. `test_non_destructive_and_qartod_aggregation`
2. `test_pressure_monotonicity_and_missing`
3. `test_gross_range_and_coastal_plume`
4. `test_flatline_run_lengths`
5. `test_density_inversion_surface_vs_deep` (+ fallo explícito sin `gsw`)
6. `test_spike_thresholds_and_edges` (+ ausencia de antiguo test 8–24 °C)
7. `test_level2_decoupled_no_leakage` (`temporal_audit.json`, Theil-Sen, trienios, saltos `<= 90d`)
8. Regla `S = NaN`, ingesta no destructiva (`pressure_dbar`, `lat_deg`, `lon_deg`, `psi` convertido),
   exclusión de `Flag 4` en `build_climatology`, enmascaramiento de vecinos en `anomaly.py` y carga
   del contrato desde `run/app.py`.
"""

from __future__ import annotations

import builtins
import importlib.util
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import gsw
import numpy as np
import pandas as pd
import polars as pl
import pytest

from ieo.io_handlers.cnv_reader import CnvReader
from ieo.monitoring.anomaly import (
    IsolationForestConfig,
    _build_layer2_features,
    detect_anomalies_isolation_forest,
    fit_isolation_forest_bundle,
)
from ieo.pipelines.canonical_schema import PSI_TO_DBAR, CTDCanonicalSchema, normalize_ctd_columns
from ieo.pipelines.climatology import build_climatology
from ieo.pipelines.qc_features import FEATURE_COLUMNS
from ieo.validators.radial_contract import (
    DEFAULT_THRESHOLDS,
    QARTOD_FAIL,
    QARTOD_MISSING,
    QARTOD_NOT_EVALUATED,
    QARTOD_PASS,
    QARTOD_SUSPECT,
    QF_COLUMNS,
    QF_CONTRACT_COL,
    Violation,
    ViolationSeverity,
    aggregate_qf_contract,
    apply_radial_contract_polars,
    eval_qf_density,
    eval_qf_flatline,
    eval_qf_gross_range,
    eval_qf_pressure,
    eval_qf_spike,
    evaluate_temporal_audit,
    filter_sampling_dates_pandas,
    validate_canonical_ctd_polars,
    validate_monthly_radial_series,
    validate_profile_dataframe,
    validate_sampling_dates_pandas,
)


def _toy_cast_polars(n: int = 20, *, cast: str = "c01", dt: datetime | None = None) -> pl.DataFrame:
    p = np.arange(1.0, float(n) + 1.0, 1.0)
    # Perfil estable: T decrece suavemente, S crece suavemente.
    t = 18.0 - 0.15 * p + 0.001 * np.sin(p)
    s = 35.4 + 0.005 * p + 0.0005 * np.cos(p)
    lat = np.full(n, 43.67)
    lon = np.full(n, -5.58)
    z = -gsw.z_from_p(p, lat)
    when = dt or datetime(2021, 6, 15, 10, 0, 0)
    return pl.DataFrame(
        {
            "row_id": list(range(n)),
            "run_id": ["run_test"] * n,
            "source_file": [f"{cast}.cnv"] * n,
            "fecha": [when] * n,
            "estacion": ["1"] * n,
            "estacion_canonica": [1] * n,
            "radial_id": ["gijon"] * n,
            "cast": [cast] * n,
            "lat_deg": lat.tolist(),
            "lon_deg": lon.tolist(),
            "profundidad_m": z.tolist(),
            "pressure_dbar": p.tolist(),
            "temperatura_c": t.tolist(),
            "salinidad_psu": s.tolist(),
        }
    )


def _salinity_for_delta_sigma0(
    *, p0: float, p1: float, t0: float, t1: float, s0: float, dsigma: float, lat: float = 43.67, lon: float = -5.58
) -> float:
    """Resuelve S1 tal que sigma0(S1, t1, p1) - sigma0(s0, t0, p0) == dsigma."""
    sa0 = gsw.SA_from_SP(s0, p0, lon, lat)
    ct0 = gsw.CT_from_t(sa0, t0, p0)
    target = float(gsw.sigma0(sa0, ct0)) + dsigma
    lo, hi = 25.5, 41.5
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        sa1 = gsw.SA_from_SP(mid, p1, lon, lat)
        ct1 = gsw.CT_from_t(sa1, t1, p1)
        if float(gsw.sigma0(sa1, ct1)) < target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


# ---------------------------------------------------------------------------
# 1–7: Verificaciones obligatorias de CONTRATO.md §6
# ---------------------------------------------------------------------------


def test_non_destructive_and_qartod_aggregation() -> None:
    df = _toy_cast_polars(12)
    # Inyectar un NaN y un valor fuera de rango para comprobar preservación exacta bit a bit.
    t_vals = df["temperatura_c"].to_list()
    t_vals[3] = float("nan")
    t_vals[7] = 38.0
    df = df.with_columns(pl.Series("temperatura_c", t_vals, dtype=pl.Float64))

    enriched, _res = apply_radial_contract_polars(df)
    assert enriched.height == df.height
    for col in ("pressure_dbar", "profundidad_m", "temperatura_c", "salinidad_psu"):
        a = df[col].to_numpy()
        b = enriched[col].to_numpy()
        assert np.array_equal(a, b, equal_nan=True), f"Modificación prohibida en {col}"

    for qcol in QF_COLUMNS:
        assert qcol in enriched.columns
        assert enriched.schema[qcol] == pl.Int8

    # Jerarquía exacta: 9 > 4 > 3 > 1 ignorando 2; todo 2 -> 2.
    qf_p = np.array([1, 1, 1, 9, 2], dtype=np.int8)
    qf_r = np.array([1, 3, 4, 4, 2], dtype=np.int8)
    qf_f = np.array([1, 1, 3, 1, 2], dtype=np.int8)
    qf_d = np.array([2, 2, 2, 2, 2], dtype=np.int8)
    qf_s = np.array([2, 2, 1, 1, 2], dtype=np.int8)
    agg = aggregate_qf_contract(qf_p, qf_r, qf_f, qf_d, qf_s)
    assert agg.dtype == np.int8
    assert agg.tolist() == [QARTOD_PASS, QARTOD_SUSPECT, QARTOD_FAIL, QARTOD_MISSING, QARTOD_NOT_EVALUATED]


def test_pressure_monotonicity_and_missing() -> None:
    # Incluye p < 0, NaN, presión duplicada (Δp == 0), retroceso pequeño (-0.5) y grande (-15.0: antes partido por DEPTH_RESET_DROP_M=1.5).
    p = np.array([-1.0, 2.0, np.nan, 5.0, 5.0, 4.5, 20.0, 5.0, 25.0], dtype=float)
    qf = eval_qf_pressure(p)
    assert qf.tolist() == [
        QARTOD_FAIL,     # -1.0 < 0
        QARTOD_PASS,     # 2.0 > -1.0 y >= 0
        QARTOD_MISSING,  # NaN
        QARTOD_PASS,     # 5.0 > 2.0
        QARTOD_FAIL,     # 5.0 == 5.0 (duplicada)
        QARTOD_FAIL,     # 4.5 < 5.0 (retroceso leve)
        QARTOD_PASS,     # 20.0 > 4.5
        QARTOD_FAIL,     # 5.0 < 20.0 (retroceso fuerte: NO se parte silenciosamente)
        QARTOD_PASS,     # 25.0 > 5.0
    ]


def test_gross_range_and_coastal_plume() -> None:
    temp = np.array([15.0, 35.0, -2.5, 15.0, 15.0, 15.0, np.nan])
    sal = np.array([35.0, 35.0, 35.0, 45.0, 20.0, 0.0, 35.0])
    qf = eval_qf_gross_range(temp, sal)
    assert qf.tolist() == [
        QARTOD_PASS,     # T=15, S=35
        QARTOD_FAIL,     # T=35 > 32
        QARTOD_FAIL,     # T=-2.5 < -2.0
        QARTOD_FAIL,     # S=45 > 42
        QARTOD_SUSPECT,  # S=20 ∈ [0, 25) -> pluma costera
        QARTOD_SUSPECT,  # S=0.0 ∈ [0, 25) -> pluma costera
        QARTOD_MISSING,  # T=NaN
    ]


def test_flatline_run_lengths() -> None:
    p = np.arange(1.0, 21.0, 1.0)
    t = 18.0 - 0.1 * p
    s = 35.0 + 0.01 * p

    # Racha de 2 iguales (índices 1..2) -> 1 (PASS)
    t[1:3] = 17.5
    # Racha de 3 iguales (índices 5..7) -> 3 (SUSPECT)
    t[5:8] = 17.0
    # Racha de 4 iguales en S (índices 9..12) -> 3 (SUSPECT)
    s[9:13] = 35.2
    # Racha de 5 iguales (índices 14..18; distinto de t[19]==16.0) -> 4 (FAIL)
    t[14:19] = 16.35

    qf = eval_qf_flatline(p, t, s)
    assert (qf[1:3] == QARTOD_PASS).all()
    assert (qf[5:8] == QARTOD_SUSPECT).all()
    assert (qf[9:13] == QARTOD_SUSPECT).all()
    assert (qf[14:19] == QARTOD_FAIL).all()
    assert qf[0] == QARTOD_PASS and qf[19] == QARTOD_PASS


def test_density_inversion_surface_vs_deep(monkeypatch: pytest.MonkeyPatch) -> None:
    # Perfil con puntos en p = 4, 5 dbar (superficie <= 10 dbar) y p = 45, 50 dbar (profundo > 10 dbar).
    p = np.array([4.0, 5.0, 20.0, 45.0, 50.0, 60.0])
    t = np.array([16.0, 16.0, 14.0, 12.0, 12.0, 11.5])
    s = np.array([35.5, 35.5, 35.6, 35.7, 35.7, 35.75])

    # Inyectar Δσ0 = -0.06 kg/m³ (< -0.03) en p=5 dbar (índice 1 -> Flag 3) y p=50 dbar (índice 4 -> Flag 4).
    s[1] = _salinity_for_delta_sigma0(p0=p[0], p1=p[1], t0=t[0], t1=t[1], s0=s[0], dsigma=-0.06)
    s[4] = _salinity_for_delta_sigma0(p0=p[3], p1=p[4], t0=t[3], t1=t[4], s0=s[3], dsigma=-0.06)

    qf = eval_qf_density(p, t, s, lat=43.67, lon=-5.58)
    assert qf[0] == QARTOD_NOT_EVALUATED, "primera fila del lance debe dar 2"
    assert qf[1] == QARTOD_SUSPECT, "inversión a p=5 dbar <= 10 dbar debe dar 3"
    assert qf[4] == QARTOD_FAIL, "inversión a p=50 dbar > 10 dbar debe dar 4"
    assert qf[5] == QARTOD_PASS

    # Verificar que si falta `gsw` se lanza ImportError explícito (nunca se silencia).
    real_import = builtins.__import__

    def _no_gsw(name: str, *args: object, **kwargs: object):
        if name == "gsw":
            raise ImportError("gsw ausente simulado")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", _no_gsw)
    with pytest.raises(ImportError, match="gsw"):
        eval_qf_density(p, t, s, lat=43.67, lon=-5.58)


def test_spike_thresholds_and_edges() -> None:
    # Termoclina intensa pero monótona (caída de 10 °C en 3 niveles = -5 °C/nivel: antes disparaba salto 8-24 °C).
    t = np.array([20.0, 15.0, 10.0, 10.0, 9.8, 9.6, 9.4, 9.2])
    s = np.array([35.5, 35.5, 35.5, 35.5, 35.5, 35.5, 35.5, 35.5])
    qf_clean = eval_qf_spike(t, s)
    assert qf_clean[0] == QARTOD_NOT_EVALUATED
    assert qf_clean[-1] == QARTOD_NOT_EVALUATED
    assert (qf_clean[1:-1] == QARTOD_PASS).all(), "rampa de termoclina no debe disparar falsa alarma"

    # Pico de +7 °C en nivel interior (> 6.0 °C) -> 4 (FAIL)
    t_spike = t.copy()
    t_spike[4] += 7.0
    qf_t = eval_qf_spike(t_spike, s)
    assert qf_t[4] == QARTOD_FAIL

    # Pico de +1.1 PSU en salinidad (> 0.9 PSU) -> 4 (FAIL)
    s_spike = s.copy()
    s_spike[5] += 1.1
    qf_s = eval_qf_spike(t, s_spike)
    assert qf_s[5] == QARTOD_FAIL


def test_level2_decoupled_no_leakage() -> None:
    # Construir 7 años (2018–2024, > 5 años) con estratos superficiales (p=10 dbar) y profundos (p=120 y p=250 dbar).
    rows: list[dict[str, object]] = []
    for yr_idx, year in enumerate(range(2018, 2025)):
        for month in (3, 5):  # Δt = 61 días <= 90 días dentro de cada año
            dt = datetime(year, month, 15)
            cid = f"c_{year}_{month:02d}"
            for r_i, p in enumerate((10.0, 120.0, 250.0)):
                # Superficie p=10 tiene salto enorme (+20 °C) y deriva fuerte (+1.5 °C/año) -> Nivel 2 debe IGNORARLA.
                if p < 100.0:
                    temp = 16.0 + (14.0 if month == 5 else 0.0) + 0.2 * yr_idx
                elif p < 200.0:
                    temp = 14.5
                else:
                    # Estrato p=250 dbar: deriva suave de +0.02 °C/año en serie base.
                    temp = 10.0 + 0.02 * yr_idx
                rows.append(
                    {
                        "cast": cid,
                        "fecha": dt,
                        "campaign_id": f"{year}-{month:02d}",
                        "estacion": "3",
                        "estacion_canonica": 3,
                        "radial_id": "gijon",
                        "lat_deg": 43.67,
                        "lon_deg": -5.58,
                        "pressure_dbar": p,
                        "profundidad_m": p,
                        "temperatura_c": temp,
                        "salinidad_psu": 35.6 + 0.001 * r_i,
                    }
                )

    df_base = pl.DataFrame(rows)
    enriched_base, _ = apply_radial_contract_polars(df_base)
    audit_base = evaluate_temporal_audit(enriched_base, run_id="r_base")
    assert audit_base["summary"]["n_alerts"] == 0, "los saltos/derivas en p=10 dbar deben ignorarse"

    # Perturbar SOLO campañas futuras (año >= 2021):
    # - en p=120 dbar (2024-05): salto +14 °C en 61 días -> ERROR
    # - en p=250 dbar (2021–2024): deriva profunda fuerte -> CRITICAL Theil-Sen + WARNING trienio
    df_pert = df_base.with_columns(
        pl.when((pl.col("campaign_id") == "2024-05") & (pl.col("pressure_dbar") == 120.0))
        .then(pl.col("temperatura_c") + 14.0)
        .when((pl.col("pressure_dbar") == 250.0) & (pl.col("fecha").dt.year() >= 2021))
        .then(10.0 + 0.95 * (pl.col("fecha").dt.year() - 2020))
        .otherwise(pl.col("temperatura_c"))
        .alias("temperatura_c")
    )
    enriched_pert, _ = apply_radial_contract_polars(df_pert)

    # Cero data leakage en Nivel 1: las campañas anteriores (<= 2020) conservan exactamente el mismo qf_contract.
    past_base = enriched_base.filter(pl.col("fecha").dt.year() <= 2020)[QF_CONTRACT_COL].to_list()
    past_pert = enriched_pert.filter(pl.col("fecha").dt.year() <= 2020)[QF_CONTRACT_COL].to_list()
    assert past_base == past_pert

    audit_pert = evaluate_temporal_audit(enriched_pert, run_id="r_pert")
    codes = {a["code"] for a in audit_pert["alerts"]}
    severities = {a["severity"] for a in audit_pert["alerts"]}
    assert "intercampaign_temp_jump_error" in codes
    assert "instrumental_drift_theil_sen_critical" in codes
    assert "instrumental_drift_triennium_shift" in codes
    assert "CRITICAL" in severities and "ERROR" in severities

    # Comprobar omisión automática si Δt > 90 días: dos campañas separadas 120 días con +15 °C en p=150 dbar.
    d0 = datetime(2023, 1, 10)
    d1 = d0 + timedelta(days=120)
    df_wide_gap = pl.DataFrame(
        {
            "cast": ["c1", "c2"],
            "fecha": [d0, d1],
            "campaign_id": ["2023-01", "2023-05"],
            "estacion": ["2", "2"],
            "radial_id": ["gijon", "gijon"],
            "pressure_dbar": [150.0, 150.0],
            "temperatura_c": [12.0, 27.0],
            "salinidad_psu": [35.6, 35.6],
        }
    )
    assert evaluate_temporal_audit(df_wide_gap)["summary"]["n_intercampaign_jumps"] == 0


# ---------------------------------------------------------------------------
# Regla S = NaN, ingesta no destructiva y bugs aguas abajo
# ---------------------------------------------------------------------------


def test_missing_salinity_rule_evaluates_temperature_branch() -> None:
    df = _toy_cast_polars(10).with_columns(pl.lit(float("nan"), dtype=pl.Float64).alias("salinidad_psu"))
    enriched, _ = apply_radial_contract_polars(df)

    # Ninguna fila debe marcarse 9 (MISSING); qf_density debe ser 2 (NOT_EVALUATED) en todo el lance.
    assert (enriched["qf_density"].to_numpy() == QARTOD_NOT_EVALUATED).all()
    assert (enriched["qf_pressure"].to_numpy() == QARTOD_PASS).all()
    assert (enriched["qf_gross_range"].to_numpy() == QARTOD_PASS).all()
    assert (enriched["qf_flatline"].to_numpy() == QARTOD_PASS).all()
    assert enriched["qf_spike"].to_list()[0] == QARTOD_NOT_EVALUATED
    assert (enriched["qf_spike"].to_numpy()[1:-1] == QARTOD_PASS).all()
    assert (enriched[QF_CONTRACT_COL].to_numpy() == QARTOD_PASS).all()


def test_nondestructive_ingestion_pressure_conversion_and_psi(tmp_path: Path) -> None:
    # 1. Fichero .cnv solo con depSM (metros) y una fila con temperatura NaN -> gsw.p_from_z + fila NaN conservada -> Flag 9.
    cnv = tmp_path / "depth_only.cnv"
    cnv.write_text(
        "\n".join(
            [
                "* Sea-Bird",
                "** Cruise: Gijon",
                "** Station: 2",
                "* NMEA Latitude = 43 36.00 N",
                "* NMEA Longitude = 005 36.00 W",
                "# name 0 = depSM: Depth [salt water, m]",
                "# name 1 = t090C: Temperature [ITS-90, deg C]",
                "# name 2 = sal00: Salinity [PSU]",
                "# start_time = Jun 10 2021 09:00:00",
                "*END*",
                "5.0 16.0 35.5",
                "10.0 NaN 35.5",
                "15.0 15.0 35.6",
            ]
        ),
        encoding="latin-1",
    )
    lf = CnvReader().read(cnv, staging_dir=tmp_path / "st").lazyframe
    df_norm = normalize_ctd_columns(lf, schema=CTDCanonicalSchema()).collect()
    assert df_norm.height == 3, "la fila con T=NaN no debe eliminarse en canonical_schema"
    assert df_norm["lat_deg"].to_list()[0] == pytest.approx(43.60)
    assert df_norm["lon_deg"].to_list()[0] == pytest.approx(-5.60)
    expected_p0 = float(gsw.p_from_z(-5.0, 43.60))
    assert df_norm["pressure_dbar"].to_list()[0] == pytest.approx(expected_p0)

    enriched, _ = apply_radial_contract_polars(df_norm)
    assert enriched[QF_CONTRACT_COL].to_list() == [QARTOD_PASS, QARTOD_MISSING, QARTOD_PASS]

    # 2. Columna en psi (`prse`) -> debe convertirse a dbar, nunca copiarse cruda.
    lf_psi = pl.DataFrame(
        {
            "fecha": [datetime(2021, 6, 10)],
            "estacion": ["1"],
            "cast": ["psi_cast"],
            "radial_id": ["gijon"],
            "prse": [100.0],
            "t090c": [14.0],
            "sal00": [35.5],
        }
    ).lazy()
    df_psi = normalize_ctd_columns(lf_psi, schema=CTDCanonicalSchema()).collect()
    assert df_psi["pressure_dbar"].to_list()[0] == pytest.approx(100.0 * PSI_TO_DBAR)


def test_climatology_excludes_flag4_and_flag9_rows(tmp_path: Path) -> None:
    clean_paths: list[Path] = []
    dirty_paths: list[Path] = []
    for i in range(12):
        df_clean = _toy_cast_polars(15, cast=f"c_{i}")
        p_clean = tmp_path / "clean" / f"c_{i}.parquet"
        p_clean.parent.mkdir(parents=True, exist_ok=True)
        df_clean_enr, _ = apply_radial_contract_polars(df_clean)
        df_clean_enr.write_parquet(p_clean)
        clean_paths.append(p_clean)

        # Añadir una fila corrupta Flag 4 (T=80 °C) y una Flag 9 (T=NaN) en el bin superficial (p=2 dbar).
        bad_rows = df_clean.head(2).with_columns(
            pl.Series("pressure_dbar", [2.5, 3.5]),
            pl.Series("profundidad_m", [2.5, 3.5]),
            pl.Series("temperatura_c", [80.0, float("nan")]),
        )
        # Mantener presión creciente en el lance sucio salvo que evaluemos directamente con qf_contract=4/9:
        df_dirty_enr = pl.concat(
            [
                df_clean_enr,
                bad_rows.with_columns(
                    pl.Series("qf_pressure", [1, 1], dtype=pl.Int8),
                    pl.Series("qf_gross_range", [4, 9], dtype=pl.Int8),
                    pl.Series("qf_flatline", [1, 9], dtype=pl.Int8),
                    pl.Series("qf_density", [4, 9], dtype=pl.Int8),
                    pl.Series("qf_spike", [4, 9], dtype=pl.Int8),
                    pl.Series("qf_contract", [4, 9], dtype=pl.Int8),
                ),
            ],
            how="vertical_relaxed",
        )
        p_dirty = tmp_path / "dirty" / f"c_{i}.parquet"
        p_dirty.parent.mkdir(parents=True, exist_ok=True)
        df_dirty_enr.write_parquet(p_dirty)
        dirty_paths.append(p_dirty)

    clim_clean = build_climatology(clean_paths).sort(["scope", "key", "variable"])
    clim_dirty = build_climatology(dirty_paths).sort(["scope", "key", "variable"])
    assert clim_clean.equals(clim_dirty), "Flag 4 y Flag 9 no deben alterar medianas ni MAD de train"


def test_anomaly_masks_flag4_before_neighbor_gradients_and_spikes(tmp_path: Path) -> None:
    df_clean = _toy_cast_polars(30, cast="base")
    t_corrupt = df_clean["temperatura_c"].to_list()
    t_corrupt[15] = 95.0  # Flag 4 por rango bruto / spike / densidad
    df_corrupt = df_clean.with_columns(pl.Series("temperatura_c", t_corrupt))

    enr_corrupt, _ = apply_radial_contract_polars(df_corrupt)
    exclude = np.isin(enr_corrupt[QF_CONTRACT_COL].to_numpy(), (QARTOD_FAIL, QARTOD_MISSING))
    assert bool(exclude[15])

    x_unmasked, cols, _, _ = _build_layer2_features(enr_corrupt, climatology=None, exclude_mask=None)
    x_masked, _, _, _ = _build_layer2_features(enr_corrupt, climatology=None, exclude_mask=exclude)

    idx_grad_t = cols.index("feat_grad_t")
    idx_spike_t = cols.index("feat_spike_t")
    assert FEATURE_COLUMNS[idx_grad_t] == "feat_grad_t"

    # Sin máscara, el vecino inferior (16) tendría un gradiente artificial > 70 °C/m.
    assert x_unmasked[16, idx_grad_t] > 70.0
    # Con máscara, los vecinos 14 y 16 no quedan contaminados por los 95 °C del nivel 15.
    assert x_masked[16, idx_grad_t] < 1.0
    assert abs(x_masked[14, idx_spike_t]) < 0.5
    assert abs(x_masked[16, idx_spike_t]) < 0.5

    # Verificar además el flujo completo de detect_anomalies_isolation_forest y columnas qf_*.
    train_p = tmp_path / "train.ctd_canonical.parquet"
    df_clean.write_parquet(train_p)
    cfg = IsolationForestConfig(n_estimators=32)
    bundle = fit_isolation_forest_bundle([train_p], climatology=None, config=cfg, n_jobs=1)
    outs = detect_anomalies_isolation_forest(
        df=df_corrupt,
        row_id_col="row_id",
        config=cfg,
        run_id="r1",
        source_file="corrupt.parquet",
        model_bundle=bundle,
        n_jobs=1,
    )
    for qcol in QF_COLUMNS:
        assert qcol in outs.clean.columns
        assert qcol in outs.anomalies.columns
    assert set(outs.anomalies[QF_CONTRACT_COL].to_list()) == {QARTOD_FAIL}
    assert set(outs.clean[QF_CONTRACT_COL].to_list()) <= {QARTOD_PASS, QARTOD_NOT_EVALUATED, QARTOD_SUSPECT}


def test_app_radial_contract_path_and_temporal_audit_reader(tmp_path: Path) -> None:
    import sys

    import pipeline_runs as pr

    repo_root = Path(__file__).resolve().parents[1]
    rc_path = repo_root / "src" / "ieo" / "validators" / "radial_contract.py"
    assert rc_path.is_file()
    spec = importlib.util.spec_from_file_location("_test_rc_lazy", rc_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[str(spec.name)] = mod
    spec.loader.exec_module(mod)
    assert hasattr(mod, "apply_radial_contract_polars")

    app_text = (repo_root / "run" / "app.py").read_text(encoding="utf-8")
    assert '"validation"' not in app_text
    assert '"validators"' in app_text

    run_root = tmp_path / "run_1"
    run_root.mkdir()
    payload = {"run_id": "run_1", "summary": {"n_alerts": 1}, "alerts": [{"code": "x", "severity": "WARNING"}]}
    (run_root / "temporal_audit.json").write_text(json.dumps(payload), encoding="utf-8")
    assert pr.read_temporal_audit_dict(run_root) == payload


def test_pipeline_e2e_writes_temporal_audit_and_qf_columns(tmp_path: Path) -> None:
    import shutil

    import pipeline_runs as pr

    from ieo.cli import run_pipeline

    repo_root = Path(__file__).resolve().parents[1]
    demo_dir = repo_root / "data" / "demo_cnv"
    proj = tmp_path / "proj"
    cnv_dst = proj / "data" / "cnv"
    cnv_dst.mkdir(parents=True)
    for src in sorted(demo_dir.glob("*.cnv")):
        shutil.copy2(src, cnv_dst / src.name)

    rc = run_pipeline(project_root=proj)
    assert rc == 0

    runs = sorted((proj / "outputs" / "runs").glob("pipeline-*"))
    assert len(runs) == 1
    run_root = runs[0]

    # 1. Nivel 2: temporal_audit.json presente y registrado en run_summary.json + RESUMEN_ULTIMA.html
    ta_path = run_root / "temporal_audit.json"
    assert ta_path.is_file()
    ta = json.loads(ta_path.read_text(encoding="utf-8"))
    assert "summary" in ta and "alerts" in ta

    summary = json.loads((run_root / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["exit_code"] == 0
    assert "temporal_audit" in summary["artifacts"]
    assert (proj / "outputs" / "RESUMEN_ULTIMA.html").is_file()

    # 2. Canónico no destructivo con lat_deg, lon_deg, pressure_dbar y las 6 qf_* (Int8)
    stress_can = pl.read_parquet(run_root / "data" / "04_anomaly_stress_test.ctd_canonical.parquet")
    assert stress_can.height == 40
    for col in (
        "fecha",
        "estacion",
        "cast",
        "profundidad_m",
        "pressure_dbar",
        "temperatura_c",
        "salinidad_psu",
        "radial_id",
        "source_file",
        "row_id",
        "lat_deg",
        "lon_deg",
        *QF_COLUMNS,
    ):
        assert col in stress_can.columns
    for qcol in QF_COLUMNS:
        assert stress_can.schema[qcol] == pl.Int8

    # 3. Vistas derivadas clean / anomalies y carga desde pipeline_runs (compatibilidad Streamlit)
    clean_all = pl.read_parquet(run_root / "data" / "perfiles_all.ctd_clean.parquet")
    anom_all = pl.read_parquet(run_root / "data" / "perfiles_all.ctd_anomalies.parquet")
    assert "qc_flag" in clean_all.columns
    assert set(clean_all[QF_CONTRACT_COL].to_list()) <= {QARTOD_PASS, QARTOD_NOT_EVALUATED, QARTOD_SUSPECT}
    assert set(anom_all[QF_CONTRACT_COL].to_list()) == {QARTOD_FAIL}

    viewer_res = pr.load_pipeline_viewer_data(run_root)
    assert viewer_res is not None
    assert not viewer_res.df_clean.empty


# ---------------------------------------------------------------------------
# Compatibilidad wrappers existentes (fechas, Violation, validate_*)
# ---------------------------------------------------------------------------


def test_violation_and_sampling_dates_wrappers() -> None:
    v = Violation(ViolationSeverity.ERROR, "test_code", "mensaje")
    with pytest.raises((AttributeError, TypeError)):
        v.code = "otro"  # type: ignore[misc]

    df_dates = pd.DataFrame({"fecha": pd.to_datetime(["2020-01-01", "2080-06-01", "1995-03-01"])})
    filtered, n_drop = filter_sampling_dates_pandas(df_dates, col_fecha="fecha")
    assert n_drop == 1 and len(filtered) == 2

    viols = validate_sampling_dates_pandas(df_dates, col_fecha="fecha")
    assert any(v.code == "sampling_date_out_of_calendar_range" for v in viols)

    th_custom = replace(DEFAULT_THRESHOLDS, sampling_year_max=2100)
    assert validate_sampling_dates_pandas(df_dates, col_fecha="fecha", thresholds=th_custom) == []

    df_prof = pd.DataFrame(
        {
            "profundidad_m": [1.0, 5.0, 10.0],
            "temperatura_c": [15.0, 45.0, 15.0],
            "estacion": [1, 1, 1],
            "acronimo": ["c1", "c1", "c1"],
        }
    )
    p_viols = validate_profile_dataframe(
        df_prof, col_prof="profundidad_m", col_value="temperatura_c", col_estacion="estacion"
    )
    assert any(v.code == "temp_out_of_absolute_range" for v in p_viols)
    assert any(v.code == "qartod_spike_fail" for v in p_viols)

    dates_m = pd.date_range("2020-01-01", periods=12, freq="MS")
    temps_m = [14.0] * 12
    temps_m[5] = 29.0
    m_viols = validate_monthly_radial_series(
        pd.DataFrame({"fecha": dates_m, "valor_prof": temps_m, "estacion": [1] * 12})
    )
    assert any(v.code == "temp_month_to_month_spike" for v in m_viols)

    assert any(v.severity == ViolationSeverity.ERROR for v in validate_canonical_ctd_polars("invalido"))
