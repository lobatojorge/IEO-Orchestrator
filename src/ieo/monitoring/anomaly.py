"""
Capa 3 - Isolation Forest sobre espacio de residuos (IF_new_methodology, Modulo 3).

Que cambio respecto a la version anterior
-----------------------------------------
Antes el IF recibia **todas** las columnas numericas del Parquet canonico: temperatura y
salinidad crudas, profundidad y cualquier extra del CTD. Con eso la estructura dominante del
perfil es la termoclina, que es fisica real, y el modelo acababa senalando los niveles mas
informativos del perfil.

Ahora el IF recibe exactamente seis columnas construidas en la Capa 2
(`ieo.pipelines.qc_features`), todas ellas desviaciones respecto a lo esperado:

    X_i = [ T_res, S_res, |dT/dz|, |dS/dz|, spike_T, spike_S ]

Otros tres cambios
------------------
- ``contamination="auto"``: ya no se impone que un 5 % de cada estrato sea malo.
- ``S(x) = -decision_function(X)``: mas grande significa mas anomalo, como en la metodologia.
- Los estratos con menos filas que ``min_rows_per_stratum`` se marcan como **no evaluados**
  (Flag 0), no como limpios.

Entrenamiento historico (sin leakage)
-------------------------------------
``fit_isolation_forest_bundle`` entrena **una sola vez**, sobre los lances de train, un modelo
por estrato ``radial|banda`` (mas ``radial|merged`` de respaldo). ``detect_anomalies_isolation_forest``
con ``model_bundle`` solo hace inferencia: imputa con las medianas de train y puntua con
``-decision_function``, sin llamar a ``.fit()``. Sin bundle conserva el entrenamiento por lance
(respaldo para tests aislados).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import polars as pl

from ieo.monitoring.qc_flags import (
    FLAG_BAD,
    FLAG_MISSING,
    FLAG_NOT_EVALUATED,
    assign_qc_flags,
)
from ieo.pipelines.climatology import ClimatologyLookup, depth_bin
from ieo.pipelines.qc_features import FEATURE_COLUMNS, build_feature_matrix
from ieo.validators.physical_gates import PhysicalGateResult, run_physical_gates
from ieo.validators.radial_contract import (
    QF_CONTRACT_COL,
    QF_DENSITY_COL,
    QF_FLATLINE_COL,
    QF_GROSS_RANGE_COL,
    QF_PRESSURE_COL,
    QF_SPIKE_COL,
)

CONTAMINATION_AUTO: str = "auto"

REASON_INSUFFICIENT_FEATURES = "insufficient_features"


@dataclass(frozen=True, slots=True)
class IsolationForestConfig:
    """
    Configuracion del detector de anomalias.

    - ``contamination``: "auto" por defecto (metodologia). La frontera real la pone el umbral
      calibrado de la Capa 4; dejar aqui un porcentaje fijo obligaria a condenar siempre esa
      fraccion de cada estrato.
    - ``n_estimators``: 150 arboles (metodologia).
    - ``random_state``: hace el resultado repetible.
    - ``stratify_by_radial``: entrena un modelo por radial.
    - ``depth_bands_m``: dentro de cada radial, un modelo por banda de profundidad.
    - ``min_rows_per_stratum``: por debajo de esto el estrato no se evalua (Flag 0).
    """

    contamination: float | str = CONTAMINATION_AUTO
    random_state: int = 42
    n_estimators: int = 150
    max_features: float | int = 1.0
    stratify_by_radial: bool = True
    depth_bands_m: tuple[tuple[float, float], ...] = (
        (0.0, 20.0),
        (20.0, 100.0),
        (100.0, float("inf")),
    )
    min_rows_per_stratum: int = 10


@dataclass(frozen=True, slots=True)
class AnomalyOutputs:
    clean: pl.DataFrame
    anomalies: pl.DataFrame
    audit_log: pl.DataFrame
    metrics: dict[str, Any]
    scored: pl.DataFrame | None = None


def _robust_feature_explanation(
    *,
    x: np.ndarray,
    feature_names: list[str],
    top_k: int = 5,
) -> list[list[str]]:
    """
    Explicacion por fila: que features se salen mas, por z-score robusto (mediana y MAD).

    Con la matriz canonica esto se lee directamente: si la feature dominante es ``feat_spike_t``
    el problema es un pico de un nivel; si es ``feat_t_res``, el perfil entero esta desplazado
    respecto a la climatologia, que apunta mas a calibracion que a ruido.
    """
    if x.size == 0 or not feature_names:
        return [[] for _ in range(x.shape[0])]

    med = np.nanmedian(x, axis=0)
    mad = np.nanmedian(np.abs(x - med), axis=0)
    mad = np.where(mad < 1e-12, 1.0, mad)
    zabs = np.abs((x - med) / mad)
    idx = np.argsort(-zabs, axis=1)[:, : max(1, int(top_k))]
    return [[feature_names[int(j)] for j in idx[i]] for i in range(x.shape[0])]


def _impute_nan_with_median(x: np.ndarray) -> np.ndarray:
    """Imputa NaN con la mediana de la columna; si toda la columna es NaN -> 0."""
    col_median = np.nanmedian(x, axis=0)
    col_median = np.where(np.isfinite(col_median), col_median, 0.0)
    inds = np.where(~np.isfinite(x))
    x[inds] = np.take(col_median, inds[1])
    return x


def _resolve_strata(df: pl.DataFrame, *, config: IsolationForestConfig) -> list[str]:
    """
    Etiqueta de estrato por fila: ``radial|banda_de_profundidad``.

    Se entrena un modelo por estrato porque lo que es raro a 5 m no es lo que es raro a 500 m,
    y lo raro en Vigo no es lo raro en Santander.
    """
    n = df.height
    has_radial = "radial_id" in df.columns and config.stratify_by_radial
    depth_col = next((c for c in ("profundidad_m", "pressure", "depth") if c in df.columns), None)
    if not has_radial and depth_col is None:
        return ["_all"] * n

    radials = df["radial_id"].to_list() if has_radial else ["_"] * n
    depths = df[depth_col].to_list() if depth_col else [0.0] * n

    def _band(d: float | None) -> str:
        if d is None or not np.isfinite(d):
            return "unk"
        for lo, hi in config.depth_bands_m:
            if lo <= d < hi:
                return f"{lo:.0f}-{hi:.0f}"
        return "deep"

    return [f"{r}|{_band(d)}" for r, d in zip(radials, depths, strict=True)]


MERGED_STRATUM_SUFFIX = "|merged"
STRATUM_NONE = "_not_evaluated"


def _column_or_nan(df: pl.DataFrame, name: str) -> np.ndarray:
    """Columna como float64 con NaN donde falte (o si la columna no existe)."""
    if name not in df.columns:
        return np.full(df.height, np.nan, dtype=float)
    return df[name].cast(pl.Float64, strict=False).to_numpy().astype(float)


def _string_column(df: pl.DataFrame, name: str, default: str = "?") -> np.ndarray:
    if name not in df.columns:
        return np.full(df.height, default, dtype=object)
    vals = df[name].cast(pl.Utf8, strict=False).fill_null(default).to_list()
    return np.asarray(vals, dtype=object)


def _month_column(df: pl.DataFrame) -> np.ndarray:
    if "fecha" not in df.columns:
        return np.zeros(df.height, dtype=int)
    try:
        return df["fecha"].dt.month().fill_null(0).to_numpy().astype(int)
    except Exception:
        return np.zeros(df.height, dtype=int)


def _vertical_coord_or_nan(df: pl.DataFrame) -> np.ndarray:
    """Coordenada vertical (``profundidad_m`` o ``pressure_dbar``) para bins y derivadas."""
    if "profundidad_m" in df.columns:
        return _column_or_nan(df, "profundidad_m")
    if "pressure_dbar" in df.columns:
        return _column_or_nan(df, "pressure_dbar")
    return np.full(df.height, np.nan, dtype=float)


def _resolve_gates_for_df(df: pl.DataFrame) -> PhysicalGateResult:
    """Evalúa Nivel 1 usando `pressure_dbar` y `lat_deg`/`lon_deg` si existen en `df`."""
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
        radial_id=_first_radial(df),
    )


def _attach_qf_columns(df: pl.DataFrame, gates: PhysicalGateResult) -> pl.DataFrame:
    """Añade/actualiza las 6 columnas `Int8` del Contrato de Nivel 1 si están disponibles."""
    n = df.height
    if gates.qf_contract.size != n:
        return df
    return df.with_columns(
        pl.Series(QF_PRESSURE_COL, gates.qf_pressure.tolist(), dtype=pl.Int8),
        pl.Series(QF_GROSS_RANGE_COL, gates.qf_gross_range.tolist(), dtype=pl.Int8),
        pl.Series(QF_FLATLINE_COL, gates.qf_flatline.tolist(), dtype=pl.Int8),
        pl.Series(QF_DENSITY_COL, gates.qf_density.tolist(), dtype=pl.Int8),
        pl.Series(QF_SPIKE_COL, gates.qf_spike.tolist(), dtype=pl.Int8),
        pl.Series(QF_CONTRACT_COL, gates.qf_contract.tolist(), dtype=pl.Int8),
    )


def _build_layer2_features(
    df: pl.DataFrame,
    *,
    climatology: ClimatologyLookup | None,
    exclude_mask: np.ndarray | None = None,
) -> tuple[np.ndarray, list[str], dict[str, Any], list[str]]:
    """
    Construye la matriz X (N x 6) de la Capa 2 a partir del canonico.

    Las filas excluidas por Nivel 1 (`qf_contract ∈ {4, 9}`, pasadas en ``exclude_mask``)
    se enmascaran como ``NaN`` **antes** de calcular gradientes y spikes para no contaminar
    las features de sus niveles vecinos válidos.
    """
    depth = _vertical_coord_or_nan(df)
    temp = _column_or_nan(df, "temperatura_c").copy()
    sal = _column_or_nan(df, "salinidad_psu").copy()

    if exclude_mask is not None:
        mask = np.asarray(exclude_mask, dtype=bool)
        if mask.shape == temp.shape and bool(mask.any()):
            temp[mask] = np.nan
            sal[mask] = np.nan

    t_med = t_spr = s_med = s_spr = None
    clim_scopes = ["none"] * df.height
    if climatology is not None and not climatology.is_empty():
        dbin = depth_bin(depth)
        month = _month_column(df)
        est = _string_column(df, "estacion")
        rad = _string_column(df, "radial_id")
        t_med, t_spr, clim_scopes = climatology.resolve(
            variable="temperatura_c",
            estacion=est,
            radial_id=rad,
            dbin=dbin,
            month=month,
            fallback_values=temp,
        )
        s_med, s_spr, _ = climatology.resolve(
            variable="salinidad_psu",
            estacion=est,
            radial_id=rad,
            dbin=dbin,
            month=month,
            fallback_values=sal,
        )

    fm = build_feature_matrix(
        depth=depth,
        temp=temp,
        sal=sal,
        temp_clim_median=t_med,
        temp_clim_spread=t_spr,
        sal_clim_median=s_med,
        sal_clim_spread=s_spr,
    )
    return fm.x, list(fm.columns), fm.metrics, clim_scopes


def _first_radial(df: pl.DataFrame) -> str | None:
    """Primer ``radial_id`` no vacio del perfil (para las coordenadas de referencia)."""
    if "radial_id" not in df.columns:
        return None
    vals = [v for v in df["radial_id"].to_list() if v]
    return str(vals[0]) if vals else None


# ---------------------------------------------------------------------------------------
# Entrenamiento historico: un modelo por estrato, ajustado una vez sobre los lances de train
# ---------------------------------------------------------------------------------------

#: Percentiles de ``score_samples`` de train usados como cortes de sensibilidad (en %).
SENSITIVITY_PERCENTILES: tuple[float, ...] = (0.5, 1.0, 1.5, 5.0)
CUT_THEORETICAL = "theoretical"
#: ``offset_`` de sklearn con ``contamination="auto"``: ``score_samples < -0.5`` es anomalo.
THEORETICAL_OFFSET = -0.5


BUNDLE_FILENAME = "iforest_bundle.joblib"


def iforest_bundle_path(project_root: Path) -> Path:
    """Ruta persistente del bundle entrenado (junto a la climatologia de train)."""
    return project_root / "data" / "climatology" / BUNDLE_FILENAME


def cut_name(percentile: float) -> str:
    """Nombre estable del corte empirico, p. ej. ``p0.5``."""
    return f"p{percentile:.1f}"


def sensitivity_cut_names() -> tuple[str, ...]:
    """Cortes disponibles, del teorico a los percentiles de train."""
    return (CUT_THEORETICAL, *(cut_name(q) for q in SENSITIVITY_PERCENTILES))


@dataclass
class StratumModel:
    """Modelo ajustado de un estrato, sus medianas de imputacion y sus cortes de train."""

    model: Any
    impute_medians: np.ndarray
    cuts_score_samples: dict[str, float]
    n_train: int

    def anomaly_score_cut(self, name: str) -> float:
        """Corte en la escala de ``anomaly_score`` (= -decision_function = -(ss + 0.5))."""
        return -(float(self.cuts_score_samples[name]) - THEORETICAL_OFFSET)


@dataclass
class TrainedIsolationForestBundle:
    """Modelos IF entrenados sobre train, serializable con ``joblib``."""

    models: dict[str, StratumModel]
    feature_columns: tuple[str, ...]
    config: IsolationForestConfig
    train_paths: tuple[str, ...]

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self, path)
        return path

    @staticmethod
    def load(path: Path) -> TrainedIsolationForestBundle:
        bundle = joblib.load(path)
        if not isinstance(bundle, TrainedIsolationForestBundle):
            raise TypeError(f"{path} no contiene un TrainedIsolationForestBundle")
        return bundle


def _column_medians(x: np.ndarray) -> np.ndarray:
    """Mediana por columna ignorando no finitos (0.0 si la columna no tiene ningun valor)."""
    out = np.zeros(x.shape[1], dtype=float)
    for j in range(x.shape[1]):
        col = x[:, j]
        col = col[np.isfinite(col)]
        if col.size:
            out[j] = float(np.median(col))
    return out


def _apply_imputation(x: np.ndarray, medians: np.ndarray) -> np.ndarray:
    """Sustituye los no finitos de ``x`` (en el sitio) por las medianas dadas."""
    bad = ~np.isfinite(x)
    x[bad] = np.broadcast_to(medians, x.shape)[bad]
    return x


def _fit_stratum_model(x: np.ndarray, *, config: IsolationForestConfig, n_jobs: int) -> StratumModel:
    """Un IsolationForest con ``contamination="auto"`` y los cortes de sensibilidad de train."""
    from sklearn.ensemble import IsolationForest  # type: ignore[import-untyped]

    medians = _column_medians(x)
    x_fit = _apply_imputation(x.astype(float).copy(), medians)
    model = IsolationForest(
        n_estimators=int(config.n_estimators),
        max_samples="auto",
        contamination="auto",
        max_features=config.max_features,
        random_state=int(config.random_state),
        n_jobs=int(n_jobs),
    ).fit(x_fit)
    if model.offset_ != THEORETICAL_OFFSET:
        raise ValueError(
            f"offset_={model.offset_} con contamination='auto': se esperaba {THEORETICAL_OFFSET}"
        )
    ss = model.score_samples(x_fit)
    cuts = {cut_name(q): float(np.percentile(ss, q)) for q in SENSITIVITY_PERCENTILES}
    cuts[CUT_THEORETICAL] = THEORETICAL_OFFSET
    return StratumModel(
        model=model, impute_medians=medians, cuts_score_samples=cuts, n_train=int(x.shape[0])
    )


def _training_matrix(
    canonical_paths: list[Path],
    *,
    climatology: ClimatologyLookup | None,
    config: IsolationForestConfig,
) -> tuple[np.ndarray, list[str]]:
    """Features de la Capa 2 y estrato de las filas de train que superan las puertas fisicas."""
    blocks: list[np.ndarray] = []
    strata: list[str] = []
    for path in canonical_paths:
        try:
            df = pl.read_parquet(path)
        except Exception:
            continue
        if df.is_empty():
            continue
        depth = _vertical_coord_or_nan(df)
        temp = _column_or_nan(df, "temperatura_c")
        if not (np.isfinite(depth).any() and np.isfinite(temp).any()):
            continue
        gates = _resolve_gates_for_df(df)
        exclude = gates.excluded_from_training
        keep = ~exclude
        if not bool(keep.any()):
            continue
        x, _cols, _metrics, _scopes = _build_layer2_features(
            df, climatology=climatology, exclude_mask=exclude
        )
        blocks.append(x[keep])
        strata.extend(s for s, k in zip(_resolve_strata(df, config=config), keep, strict=True) if k)
    x_all = np.vstack(blocks) if blocks else np.empty((0, len(FEATURE_COLUMNS)))
    return x_all, strata


def fit_isolation_forest_bundle(
    canonical_paths: list[Path],
    climatology: ClimatologyLookup | None,
    config: IsolationForestConfig,
    n_jobs: int = -1,
) -> TrainedIsolationForestBundle:
    """
    Entrena un IF por estrato ``radial|banda`` con **todos** los lances de ``canonical_paths``.

    ``canonical_paths`` debe ser solo el bloque de train. Las filas que fallan las puertas
    fisicas no entran. Los estratos con menos de ``min_rows_per_stratum`` filas no tienen
    modelo propio y se puntuan con ``radial|merged``, un modelo de todo el radial.
    """
    x, strata = _training_matrix(canonical_paths, climatology=climatology, config=config)
    by_stratum: dict[str, list[int]] = defaultdict(list)
    by_radial: dict[str, list[int]] = defaultdict(list)
    for i, label in enumerate(strata):
        by_stratum[label].append(i)
        by_radial[label.split("|", 1)[0]].append(i)

    min_rows = int(config.min_rows_per_stratum)
    models: dict[str, StratumModel] = {}
    for label, idx in by_stratum.items():
        if len(idx) >= min_rows:
            models[label] = _fit_stratum_model(x[idx], config=config, n_jobs=n_jobs)
    for radial, idx in by_radial.items():
        if len(idx) >= min_rows:
            models[f"{radial}{MERGED_STRATUM_SUFFIX}"] = _fit_stratum_model(
                x[idx], config=config, n_jobs=n_jobs
            )
    return TrainedIsolationForestBundle(
        models=models,
        feature_columns=tuple(FEATURE_COLUMNS),
        config=config,
        train_paths=tuple(p.name for p in canonical_paths),
    )


def score_with_bundle(
    x: np.ndarray,
    *,
    strata: list[str],
    eligible: np.ndarray,
    bundle: TrainedIsolationForestBundle,
    n_jobs: int = 1,
) -> tuple[np.ndarray, np.ndarray, list[str], list[str]]:
    """
    Puntua con modelos ya ajustados (sin ``.fit()``): S(x) = -decision_function(x).

    Cada fila usa el modelo de su estrato o, si train no tuvo ese estrato, el ``radial|merged``.
    Sin ninguno de los dos queda sin evaluar. Mismo retorno que ``compute_anomaly_scores``.
    """
    n = len(strata)
    scores = np.full(n, np.nan, dtype=float)
    evaluated = np.zeros(n, dtype=bool)
    stratum_used: list[str] = [STRATUM_NONE] * n

    rows_by_model: dict[str, list[int]] = defaultdict(list)
    for i, label in enumerate(strata):
        if not bool(eligible[i]):
            continue
        key = label if label in bundle.models else f"{label.split('|', 1)[0]}{MERGED_STRATUM_SUFFIX}"
        if key in bundle.models:
            rows_by_model[key].append(i)

    for key, idx in rows_by_model.items():
        stratum = bundle.models[key]
        stratum.model.n_jobs = int(n_jobs)
        x_idx = _apply_imputation(x[idx].astype(float).copy(), stratum.impute_medians)
        scores[idx] = -np.asarray(stratum.model.decision_function(x_idx), dtype=float)
        evaluated[idx] = True
        for i in idx:
            stratum_used[i] = key
    return scores, evaluated, stratum_used, sorted(rows_by_model)


def _empty_outputs() -> AnomalyOutputs:
    empty = pl.DataFrame()
    return AnomalyOutputs(
        clean=empty,
        anomalies=empty,
        audit_log=empty,
        metrics={"n_rows": 0, "n_features": 0, "n_anomalies": 0},
        scored=empty,
    )


def _build_audit(
    *,
    df: pl.DataFrame,
    row_id_col: str,
    run_id: str,
    source_file: str,
    flags: np.ndarray,
    reasons: list[str],
    scores: np.ndarray,
    threshold: float | None,
    top_features: list[list[str]],
    clim_scopes: list[str],
    feature_mode: str,
    strata: list[str] | None = None,
) -> pl.DataFrame:
    n = df.height
    return pl.DataFrame(
        {
            "run_id": [run_id] * n,
            "source_file": [source_file] * n,
            "row_id": df[row_id_col].to_list(),
            "qc_flag": flags.astype(int).tolist(),
            "qc_reason": reasons,
            "is_anomaly": (flags == FLAG_BAD).tolist(),
            "anomaly_score": scores.astype(float).tolist(),
            "threshold": [threshold] * n,
            "reason": [feature_mode] * n,
            "climatology_scope": clim_scopes,
            "stratum": strata if strata is not None else [STRATUM_NONE] * n,
            "top_features": top_features,
        }
    )


def _insufficient_features_outputs(
    *,
    df: pl.DataFrame,
    row_id_col: str,
    run_id: str,
    source_file: str,
    gates: PhysicalGateResult,
) -> AnomalyOutputs:
    """
    Sin features suficientes no hay ML, pero las puertas fisicas siguen valiendo.

    Antes este caso devolvia el perfil entero como limpio. Ahora las filas que incumplen la
    fisica reciben Flag 4 igualmente, y el resto queda como Flag 0: no evaluado.
    """
    n = df.height
    flag_result = assign_qc_flags(
        physical_fail=gates.failed,
        physical_reasons=gates.reasons,
        scores=np.full(n, np.nan, dtype=float),
        threshold=None,
        evaluated=np.zeros(n, dtype=bool),
        missing=gates.missing,
        suspect=gates.suspect,
        suspect_reasons=gates.suspect_reasons,
    )
    audit = _build_audit(
        df=df,
        row_id_col=row_id_col,
        run_id=run_id,
        source_file=source_file,
        flags=flag_result.flags,
        reasons=flag_result.reasons,
        scores=np.full(n, np.nan, dtype=float),
        threshold=None,
        top_features=[[] for _ in range(n)],
        clim_scopes=["none"] * n,
        feature_mode=REASON_INSUFFICIENT_FEATURES,
    )
    scored = _attach_qf_columns(df, gates).with_columns(
        pl.lit(None, dtype=pl.Float64).alias("anomaly_score"),
        pl.Series("qc_flag", flag_result.flags.astype(int).tolist(), dtype=pl.Int8),
        pl.Series("qc_reason", flag_result.reasons, dtype=pl.Utf8),
    )
    return AnomalyOutputs(
        clean=scored.filter(~pl.col("qc_flag").is_in([FLAG_BAD, FLAG_MISSING])),
        anomalies=scored.filter(pl.col("qc_flag") == FLAG_BAD),
        audit_log=audit,
        metrics={
            "n_rows": int(n),
            "n_features": 0,
            "n_anomalies": int(flag_result.metrics["n_flag_4"]),
            "feature_mode": REASON_INSUFFICIENT_FEATURES,
            "reason": REASON_INSUFFICIENT_FEATURES,
            "n_not_evaluated": int(flag_result.metrics["n_flag_2"]),
        },
        scored=scored,
    )


def detect_anomalies_isolation_forest(
    *,
    df: pl.DataFrame,
    row_id_col: str,
    config: IsolationForestConfig,
    run_id: str,
    source_file: str,
    model_bundle: TrainedIsolationForestBundle,
    n_jobs: int = -1,
    climatology: ClimatologyLookup | None = None,
    threshold: float | None = None,
    physical_gates: PhysicalGateResult | None = None,
) -> AnomalyOutputs:
    """
    Cadena completa: puertas fisicas -> features -> Isolation Forest (inferencia) -> flags QC.

    Usa ``model_bundle`` (entrenado en train, ver ``fit_isolation_forest_bundle``): imputa con
    las medianas de train y puntua con ``-decision_function``, sin ``.fit()``. Si el perfil no
    tiene profundidad y temperatura utilizables, se aplican igualmente las puertas fisicas y el
    resto queda como Flag 2 (no evaluado).

    Devuelve:
    - ``clean``: filas con Flag 1, 2 o 3 (no condenadas), con ``qc_flag`` incorporado.
    - ``anomalies``: filas con Flag 4.
    - ``audit_log``: una fila por nivel, con flag, motivo, puntuacion, umbral y features.
    - ``scored``: el canonico completo con puntuacion y flag, sin partir.

    Las tres capas estan **encadenadas**, no en paralelo: un fallo fisico produce Flag 4 por si
    solo, sin depender de lo que opine el modelo.
    """
    if df.is_empty():
        return _empty_outputs()

    if model_bundle is None:
        raise ValueError("Se requiere `model_bundle` (TrainedIsolationForestBundle) para puntuar.")

    n = df.height
    depth = _vertical_coord_or_nan(df)
    temp = _column_or_nan(df, "temperatura_c")

    # --- Capa 1: puertas fisicas -----------------------------------------
    gates = physical_gates
    if gates is None:
        gates = _resolve_gates_for_df(df)

    # --- Capa 2: features -------------------------------------------------
    usable_profile = bool(np.isfinite(depth).any()) and bool(np.isfinite(temp).any())
    if not usable_profile:
        return _insufficient_features_outputs(
            df=df,
            row_id_col=row_id_col,
            run_id=run_id,
            source_file=source_file,
            gates=gates,
        )

    exclude = gates.excluded_from_training
    x, feature_cols, feat_metrics, clim_scopes = _build_layer2_features(
        df, climatology=climatology, exclude_mask=exclude
    )
    feature_mode = "residual_features"

    # --- Capa 3: Isolation Forest por estrato (solo inferencia) -----------
    # Las filas que ya fallaron la Capa 1 quedan sin puntuar: ya tienen Flag 4 por fisica.
    strata = _resolve_strata(df, config=config)
    eligible = ~gates.excluded_from_training
    if tuple(feature_cols) != tuple(model_bundle.feature_columns):
        raise ValueError(
            f"Features {tuple(feature_cols)} distintas de las del bundle "
            f"{tuple(model_bundle.feature_columns)}"
        )
    scores, evaluated, stratum_used, unique_strata = score_with_bundle(
        x, strata=strata, eligible=eligible, bundle=model_bundle, n_jobs=n_jobs
    )

    # --- Capa 5: flags ----------------------------------------------------
    flag_result = assign_qc_flags(
        physical_fail=gates.failed,
        physical_reasons=gates.reasons,
        scores=scores,
        threshold=threshold,
        evaluated=evaluated,
        missing=gates.missing,
        suspect=gates.suspect,
        suspect_reasons=gates.suspect_reasons,
    )
    flags = flag_result.flags

    # top_features solo para las filas condenadas (mantiene ligero el audit)
    bad_idx = [i for i, f in enumerate(flags.tolist()) if f == FLAG_BAD]
    top_feats_all: list[list[str]] = [[] for _ in range(n)]
    if bad_idx and feature_cols:
        x_imputed = _impute_nan_with_median(x.astype(float).copy())
        tops = _robust_feature_explanation(
            x=x_imputed[bad_idx], feature_names=feature_cols, top_k=5
        )
        for pos, row in enumerate(bad_idx):
            top_feats_all[row] = tops[pos]

    audit = _build_audit(
        df=df,
        row_id_col=row_id_col,
        run_id=run_id,
        source_file=source_file,
        flags=flags,
        reasons=flag_result.reasons,
        scores=scores,
        threshold=threshold,
        top_features=top_feats_all,
        clim_scopes=clim_scopes,
        feature_mode=feature_mode,
        strata=stratum_used,
    )

    scored = _attach_qf_columns(df, gates).with_columns(
        pl.Series("anomaly_score", scores.astype(float).tolist()),
        pl.Series("qc_flag", flags.astype(int).tolist(), dtype=pl.Int8),
        pl.Series("qc_reason", flag_result.reasons, dtype=pl.Utf8),
    )
    # ``clean`` conserva las filas Flag 2 y Flag 3: no estan condenadas, pero viajan con su flag
    # para que nadie las confunda con datos verificados. Las Flag 9 (sin dato) y Flag 4 (malas)
    # quedan fuera.
    clean = scored.filter(~pl.col("qc_flag").is_in([FLAG_BAD, FLAG_MISSING]))
    anomalies = scored.filter(pl.col("qc_flag") == FLAG_BAD)

    metrics: dict[str, Any] = {
        "n_rows": int(n),
        "n_features": len(feature_cols),
        "n_anomalies": int(flag_result.metrics["n_flag_4"]),
        "contamination": config.contamination,
        "scoring_mode": "bundle",
        "n_estimators": int(config.n_estimators),
        "random_state": int(config.random_state),
        "feature_mode": feature_mode,
        "feature_columns": feature_cols,
        "strata": unique_strata,
        "n_excluded_from_training": int(gates.excluded_from_training.sum()),
        "n_not_evaluated": int((flags == FLAG_NOT_EVALUATED).sum()),
        "n_suspect": int(flag_result.metrics["n_flag_3"]),
        "n_missing": int(flag_result.metrics["n_flag_9"]),
        "threshold": threshold,
        "score_max": float(np.nanmax(scores)) if bool(np.isfinite(scores).any()) else None,
    }
    metrics.update({f"features_{k}": v for k, v in feat_metrics.items()})
    metrics.update({f"physical_{k}": v for k, v in gates.metrics.items()})
    metrics.update({f"flags_{k}": v for k, v in flag_result.metrics.items()})

    return AnomalyOutputs(
        clean=clean, anomalies=anomalies, audit_log=audit, metrics=metrics, scored=scored
    )
