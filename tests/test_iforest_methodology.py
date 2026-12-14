"""Metodologia IF: particion cronologica, climatologia sin leakage, bundle historico y top-k."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from ieo.monitoring.anomaly import (
    IsolationForestConfig,
    TrainedIsolationForestBundle,
    detect_anomalies_isolation_forest,
    fit_isolation_forest_bundle,
)
from ieo.monitoring.hitl import extract_top_n_candidates
from ieo.pipelines.climatology import (
    SCOPE_ORDER,
    SCOPE_RADIAL_BIN_MONTH,
    SCOPE_STATION_BIN,
    SCOPE_STATION_BIN_MONTH,
    SCOPE_STATION_BIN_QUARTER,
    ClimatologyLookup,
    build_climatology,
    depth_bin,
)
from ieo.pipelines.qc_features import FEATURE_COLUMNS, build_feature_matrix
from ieo.pipelines.split import split_canonical_paths_chronological

N_LEVELS = 40
N_CAMPAIGNS = 10  # 2020-01 .. 2020-10 -> 8 de train y 2 de test
CASTS_PER_CAMPAIGN = 2
CONFIG = IsolationForestConfig(n_estimators=40, random_state=42)


def _write_cast(
    path: Path, *, month: int, seed: int, t_shift: float = 0.0, s_shift: float = 0.0
) -> Path:
    rng = np.random.default_rng(seed)
    z = np.arange(1.0, N_LEVELS + 1.0)
    pl.DataFrame(
        {
            "row_id": list(range(N_LEVELS)),
            "run_id": ["t"] * N_LEVELS,
            "source_file": [path.name] * N_LEVELS,
            "fecha": [datetime(2020, month, 15)] * N_LEVELS,
            "estacion": ["2"] * N_LEVELS,
            "radial_id": ["gijon"] * N_LEVELS,
            "cast": [path.stem] * N_LEVELS,
            "profundidad_m": z,
            "temperatura_c": 18.0 - 0.1 * z + rng.normal(0.0, 0.03, N_LEVELS) + t_shift,
            "salinidad_psu": 35.5 + 0.004 * z + rng.normal(0.0, 0.01, N_LEVELS) + s_shift,
        }
    ).write_parquet(path)
    return path


def _write_dataset(root: Path, *, perturb_test: bool = False) -> list[Path]:
    """10 campanas x 2 lances. Con ``perturb_test`` las 2 ultimas campanas se desfiguran."""
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for m in range(1, N_CAMPAIGNS + 1):
        for k in range(CASTS_PER_CAMPAIGN):
            drastic = perturb_test and m > 8
            paths.append(
                _write_cast(
                    root / f"c{m:02d}_{k}.ctd_canonical.parquet",
                    month=m,
                    seed=100 * m + k,
                    t_shift=9.0 if drastic else 0.0,
                    s_shift=-2.5 if drastic else 0.0,
                )
            )
    return paths


def _score(path: Path, lookup: ClimatologyLookup, bundle: TrainedIsolationForestBundle | None,
           threshold: float | None = None) -> np.ndarray:
    outs = detect_anomalies_isolation_forest(
        df=pl.read_parquet(path),
        row_id_col="row_id",
        config=CONFIG,
        run_id="t",
        source_file=path.name,
        n_jobs=1,
        climatology=lookup,
        threshold=threshold,
        model_bundle=bundle,
    )
    return outs.audit_log["anomaly_score"].to_numpy().astype(float)


def _train_world(root: Path, *, perturb_test: bool):
    paths = _write_dataset(root, perturb_test=perturb_test)
    train, test, meta = split_canonical_paths_chronological(paths)
    table = build_climatology(train)
    lookup = ClimatologyLookup.from_frame(table)
    bundle = fit_isolation_forest_bundle(train, lookup, CONFIG, n_jobs=1)
    return paths, train, test, meta, table, lookup, bundle


# --------------------------------------------------------------------------- split


def test_split_is_chronological_and_never_splits_a_campaign(tmp_path: Path) -> None:
    paths = _write_dataset(tmp_path)
    train, test, meta = split_canonical_paths_chronological(list(reversed(paths)))
    assert meta["train_campaigns"] == [f"2020-{m:02d}" for m in range(1, 9)]
    assert meta["test_campaigns"] == ["2020-09", "2020-10"]
    assert len(train) == 16 and len(test) == 4
    assert {p.name[:3] for p in train}.isdisjoint({p.name[:3] for p in test})


def test_single_campaign_goes_entirely_to_train_with_warning(tmp_path: Path) -> None:
    paths = [_write_cast(tmp_path / f"a{i}.parquet", month=3, seed=i) for i in range(3)]
    train, test, meta = split_canonical_paths_chronological(paths)
    assert len(train) == 3 and test == []
    assert any("Una sola campana" in w for w in meta["warnings"])


# --------------------------------------------------------------------------- 1. leakage


def test_no_data_leakage(tmp_path: Path) -> None:
    """Desfigurar el 20 % reciente no cambia ni un bit de la climatologia ni de los scores de train."""
    *_a, train_a, test_a, _m, table_a, lookup_a, bundle_a = _train_world(tmp_path / "a", perturb_test=False)
    paths_b, train_b, test_b, _m, table_b, lookup_b, bundle_b = _train_world(
        tmp_path / "b", perturb_test=True
    )
    assert [p.name for p in train_a] == [p.name for p in train_b]
    assert [p.name for p in test_a] == [p.name for p in test_b]

    assert table_a.equals(table_b), "la climatologia no debe depender de los lances de test"
    for pa, pb in zip(train_a, train_b, strict=True):
        sa = _score(pa, lookup_a, bundle_a)
        sb = _score(pb, lookup_b, bundle_b)
        assert sa.tobytes() == sb.tobytes(), f"score de train alterado en {pa.name}"

    # Control negativo: el test SI cambia, y una climatologia con todos los lances tambien.
    assert _score(test_a[0], lookup_a, bundle_a).tobytes() != _score(test_b[0], lookup_b, bundle_b).tobytes()
    assert not build_climatology([*train_a, *test_a]).equals(build_climatology(paths_b))


# --------------------------------------------------------------------------- 2. climatologia


def _cell(scope: str, key: str, median: float, n: int) -> dict:
    return {"scope": scope, "key": key, "variable": "temperatura_c", "median": median,
            "spread": 0.5, "n": n}


def _lookup(rows: list[dict]) -> ClimatologyLookup:
    schema = {"scope": pl.Utf8, "key": pl.Utf8, "variable": pl.Utf8, "median": pl.Float64,
              "spread": pl.Float64, "n": pl.Int64}
    return ClimatologyLookup.from_frame(pl.DataFrame(rows, schema=schema))


def _resolve_scope(lookup: ClimatologyLookup, dbin: np.ndarray, month: int) -> tuple[str, float]:
    med, _spread, scopes = lookup.resolve(
        variable="temperatura_c",
        estacion=np.array(["2"], dtype=object),
        radial_id=np.array(["gijon"], dtype=object),
        dbin=dbin,
        month=np.array([month]),
        fallback_values=np.array([99.0]),
    )
    return scopes[0], float(med[0])


def test_climatology_quarterly_fallback() -> None:
    assert SCOPE_ORDER == (
        SCOPE_STATION_BIN_MONTH,
        SCOPE_STATION_BIN_QUARTER,
        SCOPE_RADIAL_BIN_MONTH,
        SCOPE_STATION_BIN,
    )
    b = int(depth_bin(np.array([7.0]))[0])
    month_poor = _cell(SCOPE_STATION_BIN_MONTH, f"2|{b}|6", 14.0, 9)  # n < 10
    quarter = _cell(SCOPE_STATION_BIN_QUARTER, f"2|{b}|2", 13.0, 30)  # junio -> trimestre 2
    radial = _cell(SCOPE_RADIAL_BIN_MONTH, f"gijon|{b}|6", 12.0, 50)
    annual = _cell(SCOPE_STATION_BIN, f"2|{b}", 11.0, 90)
    dbin = np.array([b])

    # Mes pobre -> trimestre, antes que el ano completo o la radial.
    assert _resolve_scope(_lookup([month_poor, quarter, radial, annual]), dbin, 6) == (
        SCOPE_STATION_BIN_QUARTER, 13.0)
    # Sin trimestre util -> radial-mes; solo despues, el ano de la estacion.
    assert _resolve_scope(_lookup([month_poor, radial, annual]), dbin, 6) == (SCOPE_RADIAL_BIN_MONTH, 12.0)
    assert _resolve_scope(_lookup([month_poor, annual]), dbin, 6) == (SCOPE_STATION_BIN, 11.0)
    # Los cuatro niveles fallan -> respaldo del propio perfil.
    assert _resolve_scope(_lookup([month_poor]), dbin, 6)[0] == "profile"


def test_build_climatology_writes_quarter_cells(tmp_path: Path) -> None:
    paths = _write_dataset(tmp_path)[:4]  # enero y febrero: trimestre 1
    table = build_climatology(paths)
    quarter = table.filter(pl.col("scope") == SCOPE_STATION_BIN_QUARTER)
    assert not quarter.is_empty()
    assert quarter["key"].str.split("|").list.last().unique().to_list() == ["1"]


# --------------------------------------------------------------------------- 3. features


def test_signed_residuals_and_qartod_spike() -> None:
    z = np.arange(0.0, 30.0)
    clim = 20.0 - 0.1 * z
    temp = clim.copy()
    temp[10] += 1.0  # anomalia calida
    temp[20] -= 1.0  # anomalia fria
    spread = np.full_like(z, 0.2)
    col = {c: i for i, c in enumerate(FEATURE_COLUMNS)}
    x = build_feature_matrix(
        depth=z, temp=temp, sal=np.full_like(z, np.nan),
        temp_clim_median=clim, temp_clim_spread=spread,
    ).x
    assert x[10, col["feat_t_res"]] > 0.0
    assert x[20, col["feat_t_res"]] < 0.0

    # Rampa lineal perfecta: spike QARTOD <= 0 en todo el perfil, bordes incluidos.
    ramp = build_feature_matrix(depth=z, temp=20.0 - 0.1 * z, sal=35.0 + 0.004 * z).x
    assert np.isfinite(ramp).all()
    assert (ramp[:, col["feat_spike_t"]] <= 0.0).all()
    assert (ramp[:, col["feat_spike_s"]] <= 0.0).all()
    assert np.isfinite(ramp[[0, -1]]).all()
    # Un pico de un solo nivel si da positivo.
    assert x[10, col["feat_spike_t"]] > 0.0


# --------------------------------------------------------------------------- 4. bundle


def test_bundle_offset_and_ranking_invariance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sklearn.ensemble import IsolationForest

    _paths, _train, test, _m, _table, lookup, bundle = _train_world(tmp_path, perturb_test=True)
    assert bundle.models, "el bundle debe tener al menos un modelo"
    for key, stratum in bundle.models.items():
        assert stratum.model.offset_ == -0.5, key
        cuts = stratum.cuts_score_samples
        assert cuts["p0.5"] <= cuts["p1.0"] <= cuts["p1.5"] <= cuts["p5.0"]
        assert cuts["theoretical"] == -0.5
    assert any(k.endswith("|merged") for k in bundle.models)

    # Roundtrip joblib y puntuacion sin reentrenar: fit() prohibido.
    loaded = TrainedIsolationForestBundle.load(bundle.save(tmp_path / "bundle.joblib"))

    def _no_fit(*_a, **_k):
        raise AssertionError("el bundle no debe volver a llamar a .fit()")

    monkeypatch.setattr(IsolationForest, "fit", _no_fit)
    base = _score(test[0], lookup, loaded)
    assert np.isfinite(base).any()
    assert base.tobytes() == _score(test[0], lookup, bundle).tobytes()

    # El umbral solo decide el flag: el orden de anomaly_score no cambia.
    order = np.argsort(base, kind="stable")
    for threshold in (None, 0.0, 0.05, 0.3):
        scores = _score(test[0], lookup, loaded, threshold=threshold)
        assert scores.tobytes() == base.tobytes()
        assert np.array_equal(np.argsort(scores, kind="stable"), order)


# --------------------------------------------------------------------------- 5. top-k


def test_top_k_distinct_casts() -> None:
    broken = [("averiado.parquet", 0.90 + i * 0.001) for i in range(30)]
    others = [(f"lance_{i}.parquet", 0.50 - 0.05 * i) for i in range(6)]
    rows = broken + others
    df = pl.DataFrame(
        {
            "source_file": [r[0] for r in rows],
            "row_id": list(range(len(rows))),
            "anomaly_score": [r[1] for r in rows],
            "qc_flag": [1] * len(rows),
        }
    )
    # Por defecto extract_top_n_candidates deduplica por lance cuando existe columna de lance.
    top = extract_top_n_candidates(df, top_n=5)
    files = top["source_file"].to_list()
    assert files.count("averiado.parquet") == 1
    assert len(set(files)) == 5 == top.height
    assert files[0] == "averiado.parquet"
    assert top["anomaly_score"].to_list() == sorted(top["anomaly_score"].to_list(), reverse=True)
    # Con distinct_casts=False se puede recuperar el ranking bruto por fila.
    raw = extract_top_n_candidates(df, top_n=5, distinct_casts=False)
    assert raw["source_file"].to_list().count("averiado.parquet") == 5


def test_eval_iforest_generates_all_artifacts_without_leakage(tmp_path: Path) -> None:
    import json

    from ieo.cli import _write_split_manifest
    from ieo.monitoring.eval_iforest import CATEGORY_COLUMN
    from ieo.monitoring.eval_iforest import main as eval_main
    from ieo.pipelines.climatology import write_climatology

    proj = tmp_path / "proj"
    run_dir = proj / "outputs" / "runs" / "run_eval"
    (run_dir / "data").mkdir(parents=True)
    _paths, train, test, meta, table, _lookup, bundle = _train_world(
        run_dir / "data", perturb_test=False
    )
    clim_p = write_climatology(table, proj / "data" / "climatology" / "ctd_clim.parquet")
    bundle_p = bundle.save(proj / "data" / "climatology" / "iforest_bundle.joblib")
    _write_split_manifest(
        run_dir,
        train_paths=train,
        test_paths=test,
        meta=meta,
        clim_path=clim_p,
        bundle_path=bundle_p,
    )

    rc = eval_main(["--project-root", str(proj), "--run-dir", str(run_dir), "--max-casts", "4"])
    assert rc == 0

    eval_dir = run_dir / "evaluation"
    sens = pl.read_csv(eval_dir / "sensitivity_thresholds.csv")
    assert sens["corte"].to_list() == ["theoretical", "p0.5", "p1.0", "p1.5", "p5.0"]
    assert all(sens["top15_ranking_identical"].to_list())

    bench = pl.read_csv(eval_dir / "synthetic_benchmark.csv")
    assert set(bench["config"].to_list()) == {"physical_gates", "isolation_forest", "hybrid"}
    for col in ("pr_auc", "precision", "recall", "f1"):
        assert col in bench.columns
    summary = json.loads((eval_dir / "synthetic_summary.json").read_text(encoding="utf-8"))
    assert set(summary["overall"]) == {"physical_gates", "isolation_forest", "hybrid"}

    top15 = pl.read_csv(eval_dir / "audit_top15_casts.csv")
    assert CATEGORY_COLUMN in top15.columns
    assert top15.height == len(test)
    assert len(set(top15["lance"].to_list())) == top15.height

    ctrl = pl.read_csv(eval_dir / "audit_control_25_clean_casts.csv")
    assert CATEGORY_COLUMN in ctrl.columns
