"""
Capa 3 - Isolation Forest sobre espacio de residuos (IF_new_methodology, Modulo 3).

Que cambio respecto a la version anterior
-----------------------------------------
Antes el IF recibia **todas** las columnas numericas del Parquet canonico: temperatura y
salinidad crudas, profundidad y cualquier extra del CTD. Con eso la estructura dominante del
perfil es la termoclina, que es fisica real, y el modelo acababa senalando los niveles mas
informativos del perfil.

Ahora el IF recibe exactamente seis columnas construidas en la Capa 2
(`ieo.transform.qc_features`), todas ellas desviaciones respecto a lo esperado:

    X_i = [ T_res, S_res, |dT/dz|, |dS/dz|, spike_T, spike_S ]

Otros tres cambios
------------------
- ``contamination="auto"``: ya no se impone que un 5 % de cada estrato sea malo.
- ``S(x) = -decision_function(X)``: mas grande significa mas anomalo, como en la metodologia.
- Los estratos con menos filas que ``min_rows_per_stratum`` se marcan como **no evaluados**
  (Flag 0), no como limpios.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import polars as pl

from ieo.observability.qc_flags import (
    FLAG_BAD,
    FLAG_MISSING,
    FLAG_NOT_EVALUATED,
    assign_qc_flags,
)
from ieo.transform.climatology import ClimatologyLookup, depth_bin
from ieo.transform.qc_features import build_feature_matrix
from ieo.validation.physical_gates import PhysicalGateResult, run_physical_gates

# Columnas categoricas/de identificador que NO deben usarse como features numericas.
# Solo relevante para el modo de respaldo; la matriz canonica ya es explicita.
_CATEGORICAL_ID_COLS: frozenset[str] = frozenset(
    {"estacion", "acronimo", "cast", "source_file", "radial_id", "run_id", "row_id"}
)

# Si una columna tiene mas de este porcentaje de NaN, se excluye (modo de respaldo).
_MAX_NAN_FRACTION_FOR_FEATURE: float = 0.40

# Tasa fija historica. Se conserva solo como respaldo documentado: la metodologia usa "auto".
IF_CONTAMINATION: float = 0.05

CONTAMINATION_AUTO: str = "auto"

REASON_FALLBACK_FEATURES = "fallback_raw_features"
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


def _select_numeric_feature_columns(
    df: pl.DataFrame,
    *,
    exclude: set[str],
    max_nan_fraction: float = _MAX_NAN_FRACTION_FOR_FEATURE,
) -> list[str]:
    """
    Selector automatico de columnas numericas. **Modo de respaldo unicamente.**

    Se usa cuando no hay profundidad/temperatura utilizables y por tanto no se pueden construir
    las features de la Capa 2. El audit lo deja registrado como ``fallback_raw_features``,
    porque en ese modo vuelve el sesgo de termoclina que la metodologia elimina.
    """
    numeric_dtypes = (
        pl.Int8, pl.Int16, pl.Int32, pl.Int64,
        pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64,
        pl.Float32, pl.Float64,
    )
    cols: list[str] = []
    n_rows = df.height
    for name, dtype in df.schema.items():
        if name in exclude or name.lower() in _CATEGORICAL_ID_COLS:
            continue
        if dtype not in numeric_dtypes:
            continue
        if n_rows > 0 and df[name].null_count() / n_rows > max_nan_fraction:
            continue
        cols.append(name)
    return cols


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


def _run_isolation_forest_on_matrix(
    x: np.ndarray,
    *,
    config: IsolationForestConfig,
    n_jobs: int,
) -> np.ndarray:
    """
    Entrena un IsolationForest y devuelve S(x) = -decision_function(x).

    El signo se invierte respecto a sklearn para que **mas grande = mas anomalo**, que es la
    convencion de la metodologia y la que hace legible el umbral de la Capa 4.
    """
    from sklearn.ensemble import IsolationForest  # type: ignore[import-untyped]

    model = IsolationForest(
        n_estimators=int(config.n_estimators),
        contamination=config.contamination,
        random_state=int(config.random_state),
        max_features=config.max_features,
        n_jobs=int(n_jobs),
    )
    model.fit(x)
    return -np.asarray(model.decision_function(x), dtype=float)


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


def compute_anomaly_scores(
    x: np.ndarray,
    *,
    strata: list[str],
    config: IsolationForestConfig,
    n_jobs: int = -1,
    eligible: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, list[str], list[str]]:
    """
    Puntua cada fila con el modelo de su estrato.

    Dos reglas que no son evidentes:

    **Solo entrenan las filas elegibles.** ``eligible`` excluye las filas que ya fallaron la
    Capa 1. Un valor imposible (95 grados, salinidad 0) no solo esta mal: mientras esta dentro
    de la matriz desplaza los cortes aleatorios de los arboles y contamina la puntuacion de
    todas las demas filas del estrato. Esas filas no necesitan al modelo, ya tienen Flag 4 por
    fisica, asi que salen del entrenamiento y quedan sin puntuar.

    **Estrato de respaldo por radial.** Si un estrato ``radial|banda`` no reune
    ``min_rows_per_stratum`` filas elegibles, sus filas no se descartan: se agrupan con las de
    los demas estratos cortos del mismo radial y se entrena un modelo a nivel de radial
    (etiqueta ``radial|merged``). Sin esto, con muestreo cada 5 m la banda 0-20 m solo reune
    3 o 4 niveles y la capa de mezcla —la parte mas ruidosa de la columna— se quedaba
    sistematicamente sin evaluar.

    Devuelve ``(scores, evaluated, estrato_por_fila, estratos_entrenados)``.
    """
    n = len(strata)
    scores = np.full(n, np.nan, dtype=float)
    evaluated = np.zeros(n, dtype=bool)
    stratum_used: list[str] = [STRATUM_NONE] * n
    trained: list[str] = []

    ok = np.ones(n, dtype=bool) if eligible is None else np.asarray(eligible, dtype=bool)
    min_rows = int(config.min_rows_per_stratum)

    def _fit(train_idx: list[int], label: str, *, assign_idx: list[int] | None = None) -> None:
        """Entrena con ``train_idx`` y guarda la puntuacion de ``assign_idx`` (por defecto, los
        mismos). Separarlos permite puntuar una banda corta con el modelo de todo su radial."""
        sub = _impute_nan_with_median(x[train_idx, :].astype(float).copy())
        s = _run_isolation_forest_on_matrix(sub, config=config, n_jobs=n_jobs)
        position = {row: pos for pos, row in enumerate(train_idx)}
        for row in assign_idx if assign_idx is not None else train_idx:
            scores[row] = s[position[row]]
            evaluated[row] = True
            stratum_used[row] = label
        trained.append(label)

    by_stratum: dict[str, list[int]] = {}
    for i, s_label in enumerate(strata):
        by_stratum.setdefault(s_label, []).append(i)

    # Nivel 1: radial x banda de profundidad.
    short: dict[str, list[int]] = {}
    for label, rows in by_stratum.items():
        idx = [i for i in rows if ok[i]]
        if len(idx) >= min_rows:
            _fit(idx, label)
        elif idx:
            short[label] = idx

    # Nivel 2: las bandas cortas se puntuan con un modelo de TODO su radial, no solo con las
    # otras bandas cortas: una banda de 3 niveles nunca reuniria el minimo por si sola.
    short_by_radial: dict[str, list[int]] = {}
    for label, idx in short.items():
        short_by_radial.setdefault(label.split("|", 1)[0], []).extend(idx)
    for radial, short_idx in short_by_radial.items():
        pool = sorted(
            i
            for i, s_label in enumerate(strata)
            if ok[i] and s_label.split("|", 1)[0] == radial
        )
        if len(pool) >= min_rows:
            _fit(pool, f"{radial}{MERGED_STRATUM_SUFFIX}", assign_idx=sorted(short_idx))

    # Nivel 3: lo que sigue siendo demasiado pequeno queda sin evaluar (Flag 0).
    return scores, evaluated, stratum_used, trained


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


def _build_layer2_features(
    df: pl.DataFrame,
    *,
    climatology: ClimatologyLookup | None,
) -> tuple[np.ndarray, list[str], dict[str, Any], list[str]]:
    """
    Construye la matriz X (N x 6) de la Capa 2 a partir del canonico.

    Si no hay climatologia disponible, los residuos quedan a 0 y el IF se apoya solo en
    gradientes y spikes: sigue siendo espacio de residuos, pero sin el componente historico.
    """
    depth = _column_or_nan(df, "profundidad_m")
    temp = _column_or_nan(df, "temperatura_c")
    sal = _column_or_nan(df, "salinidad_psu")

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
    scored = df.with_columns(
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
    n_jobs: int = -1,
    climatology: ClimatologyLookup | None = None,
    threshold: float | None = None,
    physical_gates: PhysicalGateResult | None = None,
) -> AnomalyOutputs:
    """
    Cadena completa: puertas fisicas -> features -> Isolation Forest -> flags QC.

    Devuelve:
    - ``clean``: filas con Flag 1 o Flag 0 (no condenadas), con ``qc_flag`` incorporado.
    - ``anomalies``: filas con Flag 4.
    - ``audit_log``: una fila por nivel, con flag, motivo, puntuacion, umbral y features.
    - ``scored``: el canonico completo con puntuacion y flag, sin partir.

    Las tres capas estan **encadenadas**, no en paralelo: un fallo fisico produce Flag 4 por si
    solo, sin depender de lo que opine el modelo.
    """
    try:
        from sklearn.ensemble import IsolationForest  # noqa: F401
    except Exception as exc:  # pragma: no cover
        raise ImportError("Falta scikit-learn para IsolationForest.") from exc

    if df.is_empty():
        return _empty_outputs()

    n = df.height
    depth = _column_or_nan(df, "profundidad_m")
    temp = _column_or_nan(df, "temperatura_c")
    sal = _column_or_nan(df, "salinidad_psu")

    # --- Capa 1: puertas fisicas -----------------------------------------
    gates = physical_gates
    if gates is None:
        radial = None
        if "radial_id" in df.columns:
            vals = [v for v in df["radial_id"].to_list() if v]
            radial = str(vals[0]) if vals else None
        gates = run_physical_gates(depth=depth, temp=temp, sal=sal, radial_id=radial)

    # --- Capa 2: features -------------------------------------------------
    usable_profile = bool(np.isfinite(depth).any()) and bool(np.isfinite(temp).any())
    if usable_profile:
        x, feature_cols, feat_metrics, clim_scopes = _build_layer2_features(
            df, climatology=climatology
        )
        feature_mode = "residual_features"
    else:
        feature_cols = _select_numeric_feature_columns(df, exclude={row_id_col})
        clim_scopes = ["none"] * n
        feat_metrics = {"fallback": True}
        feature_mode = REASON_FALLBACK_FEATURES
        if len(feature_cols) < 2:
            return _insufficient_features_outputs(
                df=df,
                row_id_col=row_id_col,
                run_id=run_id,
                source_file=source_file,
                gates=gates,
            )
        x = df.select(feature_cols).to_numpy().astype(float).copy()

    # --- Capa 3: Isolation Forest por estrato -----------------------------
    # Las filas que ya fallaron la Capa 1 salen del entrenamiento: no las necesitan (tienen
    # Flag 4 por fisica) y dentro de la matriz desplazarian los cortes de los arboles.
    strata = _resolve_strata(df, config=config)
    scores, evaluated, stratum_used, unique_strata = compute_anomaly_scores(
        x, strata=strata, config=config, n_jobs=n_jobs, eligible=~gates.excluded_from_training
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

    scored = df.with_columns(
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
