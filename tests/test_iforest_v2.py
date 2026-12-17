"""Pruebas de ``ieo.monitoring.iforest_v2`` sobre datos de juguete (especificacion: docs/IF.md §9)."""

from __future__ import annotations

import zlib
from datetime import datetime

import numpy as np
import polars as pl
import pytest

from ieo.monitoring.iforest_v2 import (
    FEATURES_4D,
    FEATURES_6D,
    MAD_FLOOR_T,
    MAD_SCALE,
    MAX_STATION_PRESSURE_DBAR,
    PERCENTILES,
    attach_climatology,
    build_climatology,
    clean_profiles,
    residual_features,
    run_variant,
    split_campaigns,
    vertical_features,
    worst_casts,
)


def _cast(
    cast_id: str,
    ts: datetime,
    levels: list[float],
    *,
    t0: float = 15.0,
    s0: float = 35.5,
    qf: int = 1,
    campaign: str | None = None,
) -> pl.DataFrame:
    p = np.asarray(levels, dtype=float)
    rng = np.random.default_rng(zlib.crc32(cast_id.encode()))
    return pl.DataFrame(
        {
            "cast_id": [cast_id] * len(p),
            "campaign_id": [campaign or cast_id] * len(p),
            "station": [2] * len(p),
            "timestamp": [ts] * len(p),
            "pressure": p,
            "temperature": t0 - 0.02 * p + rng.normal(0, 0.01, len(p)),
            "salinity": s0 + 0.001 * p + rng.normal(0, 0.002, len(p)),
            "qf_contract": [qf] * len(p),
        }
    ).with_columns(
        pl.col("timestamp").dt.month().cast(pl.Int32).alias("month"),
        ((pl.col("timestamp").dt.month() - 1) // 3 + 1).cast(pl.Int32).alias("quarter"),
        pl.col("station").cast(pl.Int32),
    )


def _toy(n_campaigns: int = 12, levels: int = 30) -> pl.DataFrame:
    frames = []
    for i in range(n_campaigns):
        ts = datetime(2005 + i // 4, 1 + (i % 4) * 3, 10)
        frames.append(_cast(f"c{i:02d}", ts, [2.0 * (k + 1) for k in range(levels)]))
    return split_campaigns(pl.concat(frames))


def test_no_data_leakage() -> None:
    df = _toy()
    clim = build_climatology(df.filter(pl.col("split") == "train"))
    base = run_variant(df, clim, FEATURES_4D, "4d")

    test_cast = df.filter(pl.col("split") == "test")["cast_id"][0]
    hit = (pl.col("cast_id") == test_cast) & (pl.col("pressure") == 20.0)
    df2 = df.with_columns(pl.when(hit).then(pl.col("temperature") + 50.0).otherwise(pl.col("temperature")).alias("temperature"))
    clim2 = build_climatology(df2.filter(pl.col("split") == "train"))
    alt = run_variant(df2, clim2, FEATURES_4D, "4d")

    for a, b in ((clim.level1, clim2.level1), (clim.level2, clim2.level2), (clim.level3, clim2.level3)):
        keys = [c for c in a.columns if c not in ("n", "med_t", "mad_t", "med_s", "mad_s")]
        assert a.sort(keys).equals(b.sort(keys))
    tr_a = base.table.filter(pl.col("split") == "train").sort("cast_id", "pressure")["score_samples"].to_numpy()
    tr_b = alt.table.filter(pl.col("split") == "train").sort("cast_id", "pressure")["score_samples"].to_numpy()
    np.testing.assert_array_equal(tr_a, tr_b)
    # y el valor alterado si cambia en test
    te_a = base.table.filter(hit)["score_samples"].to_numpy()
    te_b = alt.table.filter(hit)["score_samples"].to_numpy()
    assert te_b < te_a


def test_climatology_fallback() -> None:
    base = datetime(2006, 1, 10)

    def rows(month: int, pressure: float, n: int) -> pl.DataFrame:
        ts = datetime(2006, month, 10)
        return pl.DataFrame(
            {
                "station": [2] * n,
                "timestamp": [ts] * n,
                "pressure": [pressure] * n,
                "temperature": [15.0 + 0.01 * k for k in range(n)],
                "salinity": [35.5 + 0.001 * k for k in range(n)],
            }
        ).with_columns(
            pl.col("station").cast(pl.Int32),
            pl.lit(month).cast(pl.Int32).alias("month"),
            pl.lit((month - 1) // 3 + 1).cast(pl.Int32).alias("quarter"),
        )

    assert base.month == 1
    train = pl.concat([rows(1, 2.0, 20), rows(3, 12.0, 10), rows(7, 52.0, 4)])
    clim = build_climatology(train)
    probe = pl.concat([rows(1, 2.0, 1), rows(3, 12.0, 1), rows(7, 52.0, 1)])
    out = attach_climatology(probe, clim).sort("pressure")
    assert out["clim_level"].to_list() == [1, 2, 3]
    assert out["clim_n"].to_list() == [20, 10, 4]


def test_vertical_edges_no_nans() -> None:
    df = _toy(3, 20)
    ff = vertical_features(df)
    first_last = ff.group_by("cast_id").agg(
        pl.all().sort_by("pressure").first().name.suffix("_f"),
        pl.all().sort_by("pressure").last().name.suffix("_l"),
    )
    for c in ("g_t_f", "g_t_l", "spike_t_f", "spike_t_l", "g_s_f", "g_s_l", "spike_s_f", "spike_s_l"):
        v = first_last[c].to_numpy()
        assert np.isfinite(v).all(), c
    assert (first_last["spike_t_f"] == 0.0).all()
    assert (first_last["spike_t_l"] == 0.0).all()
    # primer nivel: diferencia hacia delante real, no cero
    one = ff.filter(pl.col("cast_id") == "c00").sort("pressure")
    expect = (one["temperature"][1] - one["temperature"][0]) / 2.0
    assert one["g_t"][0] == pytest.approx(expect)


def test_gaps_use_real_pressure_distance_and_never_zero() -> None:
    p = [2.0, 4.0, 8.0, 16.0, 24.0]  # huecos de 4 y de 8 dbar
    t = [10.0, 11.0, 13.0, 20.0, 28.0]
    df = _cast("g", datetime(2010, 5, 5), p)
    df = df.with_columns(pl.Series("temperature", t), pl.Series("salinity", [35.0] * 5))
    ff = vertical_features(df).sort("pressure")
    g = ff["g_t"].to_list()
    sp = ff["spike_t"].to_list()
    assert g[0] == pytest.approx(0.5)  # hacia delante (dp=2)
    assert g[1] == pytest.approx(0.5)  # hacia atras (dp=2)
    assert g[2] == pytest.approx(0.5)  # hacia atras con dp=4: dentro de la ventana
    assert g[3] is None  # hacia atras dp=8 y hacia delante dp=8: aislado, no se inventa 0
    assert g[4] is None  # ultimo nivel con vecino a 8 dbar
    # pico con vecinos a distancias distintas (2 y 4 dbar): interpolacion ponderada
    interp = 10.0 + (13.0 - 10.0) * (2.0 / 6.0)
    assert sp[1] == pytest.approx(abs(11.0 - interp) - abs(13.0 - 10.0) / 2.0)
    assert sp[0] == 0.0
    assert sp[4] == 0.0
    assert sp[3] is None  # interior con vecino a > 4 dbar
    assert sp[2] is None  # vecino siguiente a 8 dbar


def test_offset_and_ranking_invariance() -> None:
    df = _toy()
    clim = build_climatology(df.filter(pl.col("split") == "train"))
    var = run_variant(df, clim, FEATURES_4D, "4d")
    assert var.model.offset_ == -0.5
    tab = var.table
    train_scores = tab.filter(pl.col("split") == "train")["score_samples"].to_numpy()
    cast_min = tab.filter(pl.col("split") == "test").group_by("cast_id").agg(pl.col("score_samples").min().alias("m"))
    orders = []
    for q in PERCENTILES:
        thr = float(np.percentile(train_scores, q))
        orders.append(cast_min.with_columns((pl.col("m") - thr).alias("d")).sort("d", "cast_id")["cast_id"].to_list())
    assert all(o == orders[0] for o in orders)
    assert orders[0] == worst_casts(tab, n=100)["cast_id"].to_list()


def test_flag_9_with_finite_values_is_kept_and_nonfinite_is_dropped() -> None:
    df = _cast("a", datetime(2010, 1, 1), [2.0, 4.0, 6.0, 8.0, 10.0, 12.0])
    df = df.with_columns(
        pl.Series("qf_contract", [1, 9, 4, 1, 1, 1], dtype=pl.Int8),
    )
    df = df.with_columns(
        pl.Series("salinity", [35.0, 35.0, 35.0, float("nan"), 35.0, 35.0]),
        pl.Series("temperature", [10.0, 10.1, 10.2, 10.3, None, 10.5], dtype=pl.Float64),
    )
    out, rep = clean_profiles(df)
    assert out["pressure"].to_list() == [2.0, 4.0, 12.0]
    assert out.filter(pl.col("qf_contract") == 9).height == 1  # heredado 9 con T y S finitas: se conserva
    assert rep["filas_finitas_con_qf9_conservadas"] == 1
    steps = {s["regla"]: s["filas_descartadas"] for s in rep["pasos"]}
    assert steps["presion_T_o_S_no_finita (NaN, Inf o null)"] == 2  # un NaN y un null
    assert steps["qf_contract_igual_4"] == 1


def test_station_depth_limit_and_manual_exclusion() -> None:
    a = _cast("ok", datetime(2009, 8, 7), [2.0, 150.0, MAX_STATION_PRESSURE_DBAR, 1386.0])
    b = _cast("rcan201206stC2cast001", datetime(2012, 6, 14), [2.0, 4.0, 6.0])
    out, rep = clean_profiles(pl.concat([a, b]))
    assert out["cast_id"].unique().to_list() == ["ok"]
    assert out["pressure"].max() == MAX_STATION_PRESSURE_DBAR
    steps = {s["regla"]: s["filas_descartadas"] for s in rep["pasos"]}
    assert steps["lance_excluido_manual"] == 3
    assert steps["presion_mayor_160_dbar"] == 1  # la fila de 1386 dbar


def test_split_is_chronological_by_whole_campaigns() -> None:
    df = _toy(10, 5)
    train = df.filter(pl.col("split") == "train")
    test = df.filter(pl.col("split") == "test")
    assert train["campaign_id"].n_unique() == 8
    assert test["campaign_id"].n_unique() == 2
    assert train["timestamp"].max() <= test["timestamp"].min()
    assert not set(train["campaign_id"]) & set(test["campaign_id"])


def test_mad_floor_prevents_blowup() -> None:
    n = 20
    train = pl.DataFrame(
        {
            "station": [2] * n,
            "month": [1] * n,
            "quarter": [1] * n,
            "pressure": [2.0] * n,
            "temperature": [15.0] * n,
            "salinity": [35.5] * n,
        }
    ).with_columns(pl.col("station").cast(pl.Int32), pl.col("month").cast(pl.Int32), pl.col("quarter").cast(pl.Int32))
    clim = build_climatology(train)
    probe = train.head(1).with_columns(pl.lit(15.01).alias("temperature"))
    r = residual_features(attach_climatology(probe, clim))
    expected = 0.01 / (MAD_SCALE * MAD_FLOOR_T + 1e-6)
    assert r["t_res"][0] == pytest.approx(expected)
    assert np.isfinite(r["t_res"][0])


def test_variants_4d_and_6d_have_expected_columns() -> None:
    df = _toy()
    clim = build_climatology(df.filter(pl.col("split") == "train"))
    for feats in (FEATURES_4D, FEATURES_6D):
        var = run_variant(df, clim, feats, "x")
        assert set(feats) <= set(var.table.columns)
        assert {"score_samples", "decision_function", "is_anomaly", "split"} <= set(var.table.columns)
        assert set(var.table["is_anomaly"].unique().to_list()) <= {-1, 1}
        np.testing.assert_allclose(var.table["decision_function"].to_numpy(), var.table["score_samples"].to_numpy() + 0.5)
    assert len(FEATURES_4D) == 4
    assert len(FEATURES_6D) == 6


def test_sensitivity_uses_single_decision_scale() -> None:
    from ieo.monitoring.iforest_v2 import sensitivity

    df = _toy()
    clim = build_climatology(df.filter(pl.col("split") == "train"))
    var = run_variant(df, clim, FEATURES_4D, "4d")
    sens = sensitivity(var.table)
    for row in sens["cortes"]:
        assert row["umbral_score_samples"] == pytest.approx(row["umbral_decision_function"] - 0.5)
    teorico = next(r for r in sens["cortes"] if r["corte"] == "teorico_Liu")
    assert teorico["umbral_decision_function"] == 0.0
    assert teorico["umbral_score_samples"] == -0.5
    p1 = next(r for r in sens["cortes"] if r["corte"] == "percentil_1_train")
    assert p1["umbral_decision_function"] < 0.0


def test_run_without_station_data_raises_dedicated_error(tmp_path) -> None:
    from ieo.monitoring.iforest_v2 import NoStationDataError, run_pipeline

    with pytest.raises(NoStationDataError):
        run_pipeline(tmp_path)
