"""
Evaluacion cientifica del Isolation Forest sobre el bloque de test (sin reentrenar).

Uso::

    python -m ieo.monitoring.eval_iforest --project-root . --run-dir outputs/runs/<run_id>

Lee ``<run_dir>/split.json`` (lo escribe el pipeline) y opera **solo** sobre ``test_paths``,
con la climatologia y el ``TrainedIsolationForestBundle`` entrenados en ``train_paths``.
Escribe en ``<run_dir>/evaluation/``:

- ``sensitivity_thresholds.csv``: filas marcadas en test con el corte teorico (``score_samples <
  -0.5``, es decir ``anomaly_score > 0``) frente a los percentiles de train.
- ``synthetic_benchmark.csv`` y ``synthetic_summary.json``: fallos inyectados (seed 42) sobre
  lances limpios de test; compara puertas fisicas, IF e hibrido.
- ``audit_top15_casts.csv``: la fila mas anomala de los 15 lances mas anomalos.
- ``audit_control_25_clean_casts.csv``: 25 lances sin marcas, para auditar falsos negativos.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
from sklearn.metrics import average_precision_score, precision_recall_fscore_support

from ieo.monitoring.anomaly import (
    CUT_THEORETICAL,
    IsolationForestConfig,
    TrainedIsolationForestBundle,
    _column_or_nan,
    _month_column,
    _string_column,
    detect_anomalies_isolation_forest,
    fit_isolation_forest_bundle,
    iforest_bundle_path,
    sensitivity_cut_names,
)
from ieo.monitoring.hitl import LABEL_COLUMN, extract_top_n_candidates
from ieo.monitoring.qc_flags import FLAG_BAD
from ieo.pipelines.climatology import (
    ClimatologyLookup,
    build_climatology,
    climatology_path,
    depth_bin,
)
from ieo.pipelines.qc_features import SIGMA_FLOOR
from ieo.pipelines.split import split_canonical_paths_chronological
from ieo.validators.physical_gates import PhysicalGateResult, run_physical_gates
from ieo.validators.radial_contract import default_thresholds_from_env

SEED = 42
TOP_K = 15
N_CONTROL = 25
MIN_LEVELS_FOR_INJECTION = 10
#: Severidad -> multiplo de la dispersion climatologica local (1.4826 * MAD).
SEVERITIES: dict[str, float] = {"leve": 2.0, "moderado": 4.0, "severo": 7.0}
FAULTS: tuple[str, ...] = ("spikes", "drift", "decoupled_ts")
CONFIGS: tuple[str, ...] = ("physical_gates", "isolation_forest", "hybrid")
CATEGORY_COLUMN = "categoria_experto"  # error_instrumental | fenomeno_real | dudoso
_VARIABLES = ("temperatura_c", "salinidad_psu")


# --------------------------------------------------------------------------- puntuacion


def _null_gates(n: int) -> PhysicalGateResult:
    """Puertas que no condenan nada: el IF puntua todas las filas (evalua el IF a solas)."""
    zeros = np.zeros(n, dtype=bool)
    return PhysicalGateResult(
        fail_range=zeros.copy(),
        fail_stuck=zeros.copy(),
        fail_density=zeros.copy(),
        fail_pressure=zeros.copy(),
        fail_spike=zeros.copy(),
        density_evaluated=zeros.copy(),
        missing=zeros.copy(),
        suspect=zeros.copy(),
        suspect_reasons=[""] * n,
        reasons=[""] * n,
        metrics={},
    )


def _physical_gates(df: pl.DataFrame) -> PhysicalGateResult:
    radials = df["radial_id"].to_list() if "radial_id" in df.columns else []
    radial = next((str(v) for v in radials if v), None)
    p_arr = _column_or_nan(df, "pressure_dbar") if "pressure_dbar" in df.columns else None
    z_arr = _column_or_nan(df, "profundidad_m") if "profundidad_m" in df.columns else None
    lat_arr = _column_or_nan(df, "lat_deg") if "lat_deg" in df.columns else None
    lon_arr = _column_or_nan(df, "lon_deg") if "lon_deg" in df.columns else None
    if lat_arr is not None and not bool(np.isfinite(lat_arr).all()):
        lat_arr = None
    if lon_arr is not None and not bool(np.isfinite(lon_arr).all()):
        lon_arr = None
    return run_physical_gates(
        pressure=p_arr,
        depth=z_arr,
        temp=_column_or_nan(df, "temperatura_c"),
        sal=_column_or_nan(df, "salinidad_psu"),
        lat=lat_arr,
        lon=lon_arr,
        radial_id=radial,
    )


def score_frame(
    df: pl.DataFrame,
    *,
    lance: str,
    bundle: TrainedIsolationForestBundle,
    climatology: ClimatologyLookup,
    gates: PhysicalGateResult | None = None,
) -> pl.DataFrame:
    """Canonico + ``anomaly_score``, ``qc_flag``, ``qc_reason``, ``stratum`` y ``lance``."""
    outs = detect_anomalies_isolation_forest(
        df=df,
        row_id_col="row_id",
        config=bundle.config,
        run_id="eval",
        source_file=lance,
        n_jobs=1,
        climatology=climatology,
        threshold=None,
        physical_gates=gates,
        model_bundle=bundle,
    )
    assert outs.scored is not None
    return outs.scored.with_columns(
        pl.Series("stratum", outs.audit_log["stratum"].to_list(), dtype=pl.Utf8),
        pl.lit(lance).alias("lance"),
    )


def row_cut_values(strata: list[str], bundle: TrainedIsolationForestBundle, cut: str) -> np.ndarray:
    """Corte en escala ``anomaly_score`` de cada fila segun el modelo de su estrato (NaN si no hay)."""
    lookup = {key: m.anomaly_score_cut(cut) for key, m in bundle.models.items()}
    return np.array([lookup.get(s, np.nan) for s in strata], dtype=float)


def flagged_by_cut(scored: pl.DataFrame, bundle: TrainedIsolationForestBundle, cut: str) -> np.ndarray:
    """Filas con ``anomaly_score`` por encima del corte de su estrato."""
    score = scored["anomaly_score"].to_numpy().astype(float)
    cuts = row_cut_values(scored["stratum"].to_list(), bundle, cut)
    with np.errstate(invalid="ignore"):
        return np.isfinite(score) & (score > cuts)


def _score_test_casts(
    test_paths: list[Path], bundle: TrainedIsolationForestBundle, climatology: ClimatologyLookup
) -> tuple[pl.DataFrame, dict[str, pl.DataFrame]]:
    """Puntua cada lance de test (puertas reales). Devuelve el conjunto y los canonicos."""
    frames: list[pl.DataFrame] = []
    canon: dict[str, pl.DataFrame] = {}
    for path in test_paths:
        df = pl.read_parquet(path)
        if df.is_empty():
            continue
        canon[path.name] = df
        frames.append(score_frame(df, lance=path.name, bundle=bundle, climatology=climatology))
    if not frames:
        return pl.DataFrame(), canon
    return pl.concat(frames, how="diagonal_relaxed"), canon


# --------------------------------------------------------------------------- (a) sensibilidad


def rank_casts(scored: pl.DataFrame, top_k: int = TOP_K) -> list[str]:
    """Lances ordenados por su fila mas anomala. Solo depende de ``anomaly_score``."""
    ranked = (
        scored.filter(pl.col("anomaly_score").is_not_null() & pl.col("anomaly_score").is_not_nan())
        .group_by("lance")
        .agg(pl.col("anomaly_score").max().alias("max_score"))
        .sort(["max_score", "lance"], descending=[True, False])
    )
    return ranked["lance"].head(top_k).to_list()


def sensitivity_table(scored: pl.DataFrame, bundle: TrainedIsolationForestBundle) -> pl.DataFrame:
    """
    Cuantas filas de test marca cada corte, sin reentrenar.

    El ranking de lances depende solo de ``anomaly_score`` y el corte solo decide la bandera
    binaria; se verifica en cada corte que el top-15 de lances permanece identico.
    """
    finite = np.isfinite(scored["anomaly_score"].to_numpy().astype(float))
    n_eval = int(finite.sum())
    reference = rank_casts(scored)
    lances = np.asarray(scored["lance"].to_list())
    rows: list[dict[str, Any]] = []
    for cut in sensitivity_cut_names():
        flagged = flagged_by_cut(scored, bundle, cut)
        scored_cut = scored.with_columns(pl.Series("cut_flagged", flagged))
        ranking_cut = rank_casts(scored_cut)
        flagged_casts = set(lances[flagged].tolist())
        rows.append(
            {
                "corte": cut,
                "n_filas_evaluadas": n_eval,
                "n_filas_marcadas": int(flagged.sum()),
                "pct_filas_marcadas": 100.0 * float(flagged.sum()) / n_eval if n_eval else 0.0,
                "n_lances_marcados": len(flagged_casts),
                "top15_lances_marcados": sum(c in flagged_casts for c in reference),
                "top15_ranking_identical": ranking_cut == reference,
            }
        )
    return pl.DataFrame(rows)


# --------------------------------------------------------------------------- (b) sinteticos


@dataclass(frozen=True)
class Injection:
    df: pl.DataFrame
    labels: np.ndarray  # True en las filas realmente perturbadas


def _local_spread(
    df: pl.DataFrame, variable: str, climatology: ClimatologyLookup
) -> np.ndarray:
    """Dispersion climatologica local (e, m, p) de cada nivel, con suelo ``SIGMA_FLOOR``."""
    depth = _column_or_nan(df, "profundidad_m")
    _med, spread, _scopes = climatology.resolve(
        variable=variable,
        estacion=_string_column(df, "estacion"),
        radial_id=_string_column(df, "radial_id"),
        dbin=depth_bin(depth),
        month=_month_column(df),
        fallback_values=_column_or_nan(df, variable),
    )
    return np.maximum(np.where(np.isfinite(spread), spread, SIGMA_FLOOR), SIGMA_FLOOR)


def _fault_delta(
    fault: str, n: int, spread: np.ndarray, multiplier: float, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray]:
    """Perturbacion por nivel y su etiqueta. Magnitud siempre ``multiplier * spread`` local."""
    sign = float(rng.choice([-1.0, 1.0]))
    delta = np.zeros(n, dtype=float)
    if fault == "spikes":  # un unico nivel interior
        delta[int(rng.integers(1, n - 1))] = 1.0
    elif fault == "drift":  # rampa acumulada desde un nivel de inicio hasta el fondo del lance
        onset = int(rng.integers(0, max(1, n // 2)))
        delta[onset:] = np.linspace(0.0, 1.0, n - onset)
    elif fault == "decoupled_ts":  # bloque contiguo en una sola variable, sin rampa
        length = max(3, n // 10)
        start = int(rng.integers(1, max(2, n - length)))
        delta[start : start + length] = 1.0
    else:
        raise ValueError(f"Fallo desconocido: {fault}")
    delta = sign * multiplier * spread * delta
    # Deriva: solo se etiqueta lo que ya se separa >= 1 dispersion local de lo medido.
    labels = np.abs(delta) >= spread if fault == "drift" else delta != 0.0
    return delta, labels


def inject_fault(
    df: pl.DataFrame,
    fault: str,
    multiplier: float,
    *,
    climatology: ClimatologyLookup,
    rng: np.random.Generator,
) -> Injection:
    """Inyecta un fallo en T o S, recortado a los rangos globales validos del contrato."""
    th = default_thresholds_from_env()
    bounds = {
        "temperatura_c": (th.temp_abs_min, th.temp_abs_max),
        "salinidad_psu": (th.sal_abs_min, th.sal_abs_max),
    }
    usable = [v for v in _VARIABLES if np.isfinite(_column_or_nan(df, v)).any()]
    variable = str(rng.choice(usable))
    values = _column_or_nan(df, variable)
    delta, labels = _fault_delta(
        fault, df.height, _local_spread(df, variable, climatology), multiplier, rng
    )
    lo, hi = bounds[variable]
    new_values = np.clip(values + delta, lo, hi)
    labels = labels & np.isfinite(values)
    return Injection(df=df.with_columns(pl.Series(variable, new_values)), labels=labels)


def _clean_casts(canon: dict[str, pl.DataFrame], max_casts: int) -> list[tuple[str, pl.DataFrame]]:
    """Lances de test sin fallos fisicos ni filas vacias, muestreados con la semilla."""
    clean: list[tuple[str, pl.DataFrame]] = []
    for name in sorted(canon):
        df = canon[name]
        if df.height < MIN_LEVELS_FOR_INJECTION:
            continue
        gates = _physical_gates(df)
        if not bool((gates.failed | gates.missing).any()):
            clean.append((name, df))
    if len(clean) > max_casts:
        keep = sorted(np.random.default_rng(SEED).choice(len(clean), size=max_casts, replace=False))
        clean = [clean[i] for i in keep]
    return clean


def _metrics(y_true: np.ndarray, y_pred: np.ndarray, y_score: np.ndarray) -> dict[str, float | int]:
    n_pos = int(y_true.sum())
    precision, recall, f1, _ = precision_recall_fscore_support(
        y_true, y_pred, average="binary", zero_division=0
    )
    pr_auc = float(average_precision_score(y_true, y_score)) if n_pos else float("nan")
    return {
        "n_rows": int(y_true.size),
        "n_positive": n_pos,
        "pr_auc": pr_auc,
        "precision": float(precision),
        "recall": float(recall),
        "f1": float(f1),
    }


def _config_outputs(
    scored: pl.DataFrame, gates: PhysicalGateResult, bundle: TrainedIsolationForestBundle, cut: str
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """(prediccion, score continuo) de las 3 configuraciones sobre un lance."""
    phys = gates.failed
    if_pred = flagged_by_cut(scored, bundle, cut)
    raw = scored["anomaly_score"].to_numpy().astype(float)
    if_score = np.nan_to_num(raw, nan=-1e6)
    return {
        "physical_gates": (phys, phys.astype(float)),
        "isolation_forest": (if_pred, if_score),
        "hybrid": (phys | if_pred, np.where(phys, 1e6, if_score)),
    }


def _run_scenario(
    casts: list[tuple[str, pl.DataFrame]],
    fault: str,
    multiplier: float,
    *,
    bundle: TrainedIsolationForestBundle,
    climatology: ClimatologyLookup,
    cut: str,
    rng: np.random.Generator,
) -> dict[str, dict[str, list[np.ndarray]]]:
    acc: dict[str, dict[str, list[np.ndarray]]] = {
        c: {"true": [], "pred": [], "score": []} for c in CONFIGS
    }
    for name, df in casts:
        inj = inject_fault(df, fault, multiplier, climatology=climatology, rng=rng)
        gates = _physical_gates(inj.df)
        scored = score_frame(
            inj.df, lance=name, bundle=bundle, climatology=climatology, gates=_null_gates(df.height)
        )
        for config, (pred, score) in _config_outputs(scored, gates, bundle, cut).items():
            acc[config]["true"].append(inj.labels)
            acc[config]["pred"].append(pred)
            acc[config]["score"].append(score)
    return acc


def synthetic_benchmark(
    canon: dict[str, pl.DataFrame],
    *,
    bundle: TrainedIsolationForestBundle,
    climatology: ClimatologyLookup,
    cut: str = CUT_THEORETICAL,
    max_casts: int = 40,
) -> tuple[pl.DataFrame, dict[str, Any]]:
    """Tabla larga (config x fallo x severidad) y resumen JSON del benchmark sintetico."""
    casts = _clean_casts(canon, max_casts)
    if not casts:
        return pl.DataFrame(), {
            "seed": SEED,
            "cut": cut,
            "n_clean_casts_used": 0,
            "warning": "Sin lances limpios en test: benchmark no ejecutado.",
        }
    rows: list[dict[str, Any]] = []
    pooled = {c: {"true": [], "pred": [], "score": []} for c in CONFIGS}
    for i_fault, fault in enumerate(FAULTS):
        for i_sev, (severity, multiplier) in enumerate(SEVERITIES.items()):
            rng = np.random.default_rng([SEED, i_fault, i_sev])
            acc = _run_scenario(
                casts, fault, multiplier, bundle=bundle, climatology=climatology, cut=cut, rng=rng
            )
            for config in CONFIGS:
                arrays = {k: np.concatenate(v) for k, v in acc[config].items() if v}
                if not arrays:
                    continue
                rows.append(
                    {"config": config, "fallo": fault, "severidad": severity}
                    | _metrics(arrays["true"], arrays["pred"], arrays["score"])
                )
                for key, val in arrays.items():
                    pooled[config][key].append(val)
    for config in CONFIGS:
        if pooled[config]["true"]:
            arrays = {k: np.concatenate(v) for k, v in pooled[config].items()}
            rows.append(
                {"config": config, "fallo": "all", "severidad": "all"}
                | _metrics(arrays["true"], arrays["pred"], arrays["score"])
            )
    table = pl.DataFrame(rows)
    return table, _summary(table, n_casts=len(casts), cut=cut)


def _summary(table: pl.DataFrame, *, n_casts: int, cut: str) -> dict[str, Any]:
    overall = table.filter((pl.col("fallo") == "all") & (pl.col("severidad") == "all"))
    scenarios = table.filter(pl.col("fallo") != "all")
    overall_rows = overall.iter_rows(named=True)
    return {
        "seed": SEED,
        "cut": cut,
        "n_clean_casts_used": n_casts,
        "severity_multipliers_x_local_sigma": SEVERITIES,
        "overall": {
            r["config"]: {k: r[k] for k in ("pr_auc", "precision", "recall", "f1")}
            for r in overall_rows
        },
        "recall_by_fault_severity": {
            cfg: {
                f"{r['fallo']}/{r['severidad']}": r["recall"]
                for r in scenarios.filter(pl.col("config") == cfg).iter_rows(named=True)
            }
            for cfg in CONFIGS
        },
    }


# --------------------------------------------------------------------------- (c) y (d) auditoria


def top_casts_audit(scored: pl.DataFrame, top_k: int = TOP_K) -> pl.DataFrame:
    """La fila mas anomala de cada uno de los ``top_k`` lances distintos mas anomalos."""
    cands = extract_top_n_candidates(scored, top_n=top_k, distinct_by="lance")
    if cands.is_empty():
        return pl.DataFrame(schema={"lance": pl.Utf8, "anomaly_score": pl.Float64, CATEGORY_COLUMN: pl.Utf8})
    if LABEL_COLUMN in cands.columns:
        cands = cands.drop(LABEL_COLUMN)
    return cands.with_columns(pl.lit(None, dtype=pl.Utf8).alias(CATEGORY_COLUMN))


def control_clean_casts(
    scored: pl.DataFrame, bundle: TrainedIsolationForestBundle, cut: str, n: int = N_CONTROL
) -> pl.DataFrame:
    """``n`` lances sin ninguna fila marcada (fisica o IF), muestreados con la semilla."""
    flagged = flagged_by_cut(scored, bundle, cut) | (scored["qc_flag"].to_numpy() == FLAG_BAD)
    marked = set(np.asarray(scored["lance"].to_list())[flagged].tolist())
    cols = [c for c in ("source_file", "cast", "fecha", "estacion", "radial_id") if c in scored.columns]
    per_cast = (
        scored.group_by("lance")
        .agg(
            pl.len().alias("n_filas"),
            pl.col("anomaly_score").drop_nans().max().alias("max_anomaly_score"),
            *[pl.col(c).first() for c in cols],
        )
        .filter(~pl.col("lance").is_in(sorted(marked)))
        .sort("lance")
    )
    if per_cast.height > n:
        idx = sorted(np.random.default_rng(SEED).choice(per_cast.height, size=n, replace=False))
        per_cast = per_cast[idx]
    return per_cast.with_columns(pl.lit(None, dtype=pl.Utf8).alias(CATEGORY_COLUMN))


# --------------------------------------------------------------------------- CLI


def _resolve_eval_inputs(
    project_root: Path, run_dir: Path
) -> tuple[list[Path], ClimatologyLookup, TrainedIsolationForestBundle]:
    """Resuelve ``test_paths``, climatologia y bundle entrenados exclusivamente en ``train_paths``."""
    split_file = run_dir / "split.json"
    if split_file.is_file():
        split = json.loads(split_file.read_text(encoding="utf-8"))
        train_paths = [Path(p) for p in split.get("train_paths", [])]
        test_paths = [Path(p) for p in split["test_paths"]]
        clim_file = Path(split.get("climatology_path") or climatology_path(project_root))
        bundle_file = Path(split.get("bundle_path") or iforest_bundle_path(project_root))
    else:
        canonical = sorted((run_dir / "data").glob("*.ctd_canonical.parquet"))
        train_paths, test_paths, _meta = split_canonical_paths_chronological(canonical)
        clim_file = climatology_path(project_root)
        bundle_file = iforest_bundle_path(project_root)

    if not test_paths:
        raise SystemExit("El run no tiene lances de test (una sola campana): nada que evaluar.")

    if clim_file.is_file():
        climatology = ClimatologyLookup.load(clim_file)
    else:
        climatology = ClimatologyLookup.from_frame(build_climatology(train_paths))

    if bundle_file.is_file():
        bundle = TrainedIsolationForestBundle.load(bundle_file)
    elif train_paths:
        bundle = fit_isolation_forest_bundle(
            train_paths, climatology, IsolationForestConfig(), n_jobs=-1
        )
    else:
        raise SystemExit(f"No existe el bundle entrenado: {bundle_file}")
    return test_paths, climatology, bundle


def run_evaluation(
    *, project_root: Path, run_dir: Path, cut: str = CUT_THEORETICAL, max_casts: int = 40
) -> Path:
    """Genera los artefactos de ``<run_dir>/evaluation/`` y devuelve esa carpeta."""
    test_paths, climatology, bundle = _resolve_eval_inputs(project_root, run_dir)
    scored, canon = _score_test_casts(test_paths, bundle, climatology)
    if scored.is_empty():
        raise SystemExit("Los lances de test estan vacios: nada que evaluar.")
    out = run_dir / "evaluation"
    out.mkdir(parents=True, exist_ok=True)

    sens = sensitivity_table(scored, bundle)
    if not all(sens["top15_ranking_identical"].to_list()):
        raise RuntimeError("Invarianza de ranking violada entre cortes de sensibilidad.")
    sens.write_csv(out / "sensitivity_thresholds.csv")
    table, summary = synthetic_benchmark(
        canon, bundle=bundle, climatology=climatology, cut=cut, max_casts=max_casts
    )
    table.write_csv(out / "synthetic_benchmark.csv")
    (out / "synthetic_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    top_casts_audit(scored).write_csv(out / "audit_top15_casts.csv")
    control_clean_casts(scored, bundle, cut).write_csv(out / "audit_control_25_clean_casts.csv")
    return out


def main(argv: list[str] | None = None) -> int:
    default_root = str(Path(__file__).resolve().parents[3])
    p = argparse.ArgumentParser(prog="python -m ieo.monitoring.eval_iforest", description=__doc__)
    p.add_argument("--project-root", type=str, default=default_root)
    p.add_argument("--run-dir", type=str, required=True)
    p.add_argument("--cut", choices=sensitivity_cut_names(), default=CUT_THEORETICAL)
    p.add_argument("--max-casts", type=int, default=40, help="Lances limpios para el benchmark")
    args = p.parse_args(argv)
    out = run_evaluation(
        project_root=Path(args.project_root).resolve(),
        run_dir=Path(args.run_dir).resolve(),
        cut=args.cut,
        max_casts=int(args.max_casts),
    )
    print(f"Evaluacion escrita en {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
