"""
Isolation Forest v2 para la serie CTD de Cudillero E2 (especificacion: ``docs/IF.md``).

Entrada: Parquet armonizado a 2 dbar (``perfiles_all.ctd_2dbar.parquet``) mas ``ingest_manifest.csv``.
El modulo nunca modifica T ni S: solo anade puntuaciones y banderas de auditoria.

Uso::

    python -m ieo.monitoring.iforest_v2 --run-dir outputs/runs/<run_id>

Escribe en ``<run_dir>/iforest_v2/``: ``anomalies_4d.parquet``, ``anomalies_6d.parquet`` y
``iforest_v2_summary.json`` mas los CSV de revision experta.

Conceptos (equivalente clasico entre parentesis):
- *score_samples*: puntuacion de aislamiento, en [-1, 0). Cuanto mas negativa, mas raro es el punto
  (como un percentil muy bajo de una distribucion multivariante, sin suponer que sea normal).
- *covariate shift*: que las variables de entrada de test tengan otra distribucion que las de train
  (por ejemplo, perfiles mas profundos). No es un error de medida: es que el modelo no ha visto ese rango.
- *data leakage*: que el ajuste use informacion del periodo que luego se evalua. Aqui se evita
  calculando climatologia y modelo solo con las campañas mas antiguas.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

# --------------------------------------------------------------------------- constantes

#: Profundidad maxima fisica de la estacion E2 en presion (dbar). Los lances reales llegan a ~148 dbar.
#: El rango global del contrato (QARTOD) no ve como error una fila a 1386 dbar con 15,65 degC.
MAX_STATION_PRESSURE_DBAR = 160.0
#: Lances excluidos a mano, con motivo trazado.
EXCLUDED_CASTS: dict[str, str] = {
    "rcan201206stC2cast001": (
        "E2jun2012.cnv: fichero crudo sin binavg, con soak en superficie y 178 rebotes de presion "
        "durante la bajada; las 53 celdas de 2 dbar salen con qf_contract=4"
    ),
}
#: Resolucion nominal del CTD, usada como suelo del MAD (degC y PSU).
MAD_FLOOR_T = 0.001
MAD_FLOOR_S = 0.001
MAD_SCALE = 1.4826
EPSILON = 1e-6
#: Vecinos a mas de esta distancia en presion no se usan para gradientes ni picos.
MAX_NEIGHBOR_DP = 4.0
MIN_N_MONTH = 15
MIN_N_QUARTER = 6
TRAIN_FRACTION = 0.8
SEED = 42
PERCENTILES = (0.5, 1.0, 1.5, 5.0)
THEORETICAL_THRESHOLD = -0.5  # en escala score_samples
SCALE_NOTE = (
    "Escala unica de informes: decision_function = score_samples + 0,5; anomalia si decision_function < corte. "
    "El corte teorico de Liu et al. es decision_function < 0 (equivale a score_samples < -0,5)."
)

FEATURES_4D = ("t_res", "s_res", "g_t", "spike_t")
FEATURES_6D = ("t_res", "s_res", "g_t", "spike_t", "g_s", "spike_s")
FEATURE_SETS = {"4d": FEATURES_4D, "6d": FEATURES_6D}

SEVERITIES: dict[str, float] = {"leve": 2.0, "moderado": 4.0, "severo": 7.0}
FAULTS = ("spikes", "drift", "decoupled_ts")


# --------------------------------------------------------------------------- carga


def load_station_profiles(
    parquet_path: Path,
    manifest_path: Path,
    *,
    radial_id: str = "cudillero",
    station: int = 2,
    min_year: int = 2004,
) -> pl.DataFrame:
    """Une el Parquet de 2 dbar con el manifiesto y devuelve columnas con los nombres de ``IF.md``."""
    man = pl.read_csv(manifest_path, infer_schema_length=10000).with_columns(
        pl.col("start_time_iso").str.slice(0, 4).cast(pl.Int32, strict=False).alias("year")
    )
    man = man.filter(
        (pl.col("radial_id") == radial_id)
        & (pl.col("station") == station)
        & (pl.col("year") >= min_year)
        & pl.col("kept_after_dedup")
    ).select("canonical_cast_id", "start_time_iso", "year", "raw_path", "vertical_step_dbar")
    raw = pl.read_parquet(parquet_path)
    df = raw.join(man, left_on="cast_id", right_on="canonical_cast_id", how="inner")
    ts = pl.col("start_time_iso").str.to_datetime(strict=True)
    out = df.select(
        "cast_id",
        "campaign_id",
        pl.lit(station).cast(pl.Int32).alias("station"),
        ts.alias("timestamp"),
        pl.col("year"),
        pl.col("pressure_dbar").alias("pressure"),
        pl.col("temperatura_c").alias("temperature"),
        pl.col("salinidad_psu").alias("salinity"),
        pl.col("qf_contract"),
        pl.col("n_samples_in_bin"),
        pl.col("raw_path"),
        pl.col("vertical_step_dbar"),
        pl.col("lat_deg"),
        pl.col("lon_deg"),
        pl.col("profundidad_m"),
        pl.col("radial_id"),
    ).with_columns(
        pl.col("timestamp").dt.month().cast(pl.Int32).alias("month"),
        ((pl.col("timestamp").dt.month() - 1) // 3 + 1).cast(pl.Int32).alias("quarter"),
    )
    return out.sort("cast_id", "pressure")


# --------------------------------------------------------------------------- saneamiento


def _is_finite(col: str) -> pl.Expr:
    """``is_finite`` devuelve null sobre null; se trata como falso. Captura NaN, Inf y null."""
    return pl.col(col).cast(pl.Float64).is_finite().fill_null(False)


def clean_profiles(df: pl.DataFrame) -> tuple[pl.DataFrame, dict[str, Any]]:
    """
    Aplica los filtros de entrada en orden y cuenta cuantas filas cae en cada uno.

    No se descartan filas con T y S finitas aunque hereden ``qf_contract == 9``
    (es lo que ocurre si un tramo de 2 dbar mezcla una celda valida y otra ausente).
    """
    report: dict[str, Any] = {"filas_entrada": df.height, "lances_entrada": df["cast_id"].n_unique()}
    steps: list[dict[str, Any]] = []
    cur = df

    def _step(name: str, keep: pl.Expr) -> None:
        nonlocal cur
        before = cur.height
        dropped = cur.filter(~keep)
        cur = cur.filter(keep)
        steps.append({"regla": name, "filas_descartadas": before - cur.height, "lances_afectados": dropped["cast_id"].n_unique()})

    _step("lance_excluido_manual", ~pl.col("cast_id").is_in(list(EXCLUDED_CASTS)))
    _step(
        "presion_T_o_S_no_finita (NaN, Inf o null)",
        _is_finite("pressure") & _is_finite("temperature") & _is_finite("salinity"),
    )
    _step("qf_contract_igual_4", pl.col("qf_contract") != 4)
    _step(f"presion_mayor_{MAX_STATION_PRESSURE_DBAR:g}_dbar", pl.col("pressure") <= MAX_STATION_PRESSURE_DBAR)
    report["pasos"] = steps
    report["filas_usables"] = cur.height
    report["lances_usables"] = cur["cast_id"].n_unique()
    report["campañas_usables"] = cur["campaign_id"].n_unique()
    report["lances_excluidos_manual"] = EXCLUDED_CASTS
    report["filas_finitas_con_qf9_conservadas"] = cur.filter(pl.col("qf_contract") == 9).height
    if cur.group_by("cast_id").agg(pl.col("pressure").is_unique().all().alias("u"))["u"].all() is not True:
        raise ValueError("Hay presiones repetidas dentro de un lance: la malla de 2 dbar debe ser unica.")
    return cur.sort("cast_id", "pressure"), report


# --------------------------------------------------------------------------- particion


def split_campaigns(df: pl.DataFrame, train_fraction: float = TRAIN_FRACTION) -> pl.DataFrame:
    """Añade ``split``: el 80 % de las campañas mas antiguas es train, el resto test (campañas completas)."""
    camp = df.group_by("campaign_id").agg(pl.col("timestamp").min().alias("t0")).sort("t0", "campaign_id")
    n = camp.height
    n_train = math.floor(train_fraction * n + 1e-9)
    train_ids = set(camp["campaign_id"].head(n_train).to_list())
    return df.with_columns(
        pl.when(pl.col("campaign_id").is_in(list(train_ids)))
        .then(pl.lit("train"))
        .otherwise(pl.lit("test"))
        .alias("split")
    )


# --------------------------------------------------------------------------- climatologia


def pressure_bin(col: str = "pressure") -> pl.Expr:
    """Estratos tipo World Ocean Atlas: 5 dbar hasta 100, 25 dbar hasta 500, 50 dbar por debajo."""
    p = pl.col(col)
    return (
        pl.when(p < 100)
        .then((p / 5).floor() * 5)
        .when(p < 500)
        .then((p / 25).floor() * 25)
        .otherwise((p / 50).floor() * 50)
    )


_LEVEL_KEYS = {
    1: ["station", "month", "p_bin"],
    2: ["station", "quarter", "p_bin"],
    3: ["station", "p_bin"],
}


def _cell_stats(train: pl.DataFrame, keys: list[str]) -> pl.DataFrame:
    t = train.with_columns(
        (pl.col("temperature") - pl.col("temperature").median().over(keys)).abs().alias("_dt"),
        (pl.col("salinity") - pl.col("salinity").median().over(keys)).abs().alias("_ds"),
    )
    return t.group_by(keys).agg(
        pl.len().alias("n"),
        pl.col("temperature").median().alias("med_t"),
        pl.col("_dt").median().alias("mad_t"),
        pl.col("salinity").median().alias("med_s"),
        pl.col("_ds").median().alias("mad_s"),
    )


@dataclass
class Climatology:
    """Medianas y MAD por celda en tres niveles, calculadas solo con train."""

    level1: pl.DataFrame
    level2: pl.DataFrame
    level3: pl.DataFrame


def build_climatology(train: pl.DataFrame) -> Climatology:
    """Climatologia robusta (mediana y MAD) solo con filas de train."""
    t = train.with_columns(pressure_bin().alias("p_bin"))
    return Climatology(
        level1=_cell_stats(t, _LEVEL_KEYS[1]),
        level2=_cell_stats(t, _LEVEL_KEYS[2]),
        level3=_cell_stats(t, _LEVEL_KEYS[3]),
    )


def attach_climatology(df: pl.DataFrame, clim: Climatology) -> pl.DataFrame:
    """
    Añade ``p_bin``, ``clim_level`` (1 mensual, 2 trimestral, 3 anual), ``clim_n`` y la mediana y MAD usados.

    Se usa el primer nivel cuyo numero de datos en su propia celda alcanza el minimo
    (15 mensual, 6 trimestral); si ninguno llega, el anual. Sin climatologia anual: ``clim_level`` nulo.
    """
    out = df.with_columns(pressure_bin().alias("p_bin")).drop(
        [c for c in ("clim_level", "clim_n", "med_t", "mad_t", "med_s", "mad_s") if c in df.columns]
    )
    for lvl, tab in ((1, clim.level1), (2, clim.level2), (3, clim.level3)):
        ren = {c: f"l{lvl}_{c}" for c in ("n", "med_t", "mad_t", "med_s", "mad_s")}
        out = out.join(tab.rename(ren), on=_LEVEL_KEYS[lvl], how="left")
    level = (
        pl.when(pl.col("l1_n").fill_null(0) >= MIN_N_MONTH)
        .then(1)
        .when(pl.col("l2_n").fill_null(0) >= MIN_N_QUARTER)
        .then(2)
        .when(pl.col("l3_n").is_not_null())
        .then(3)
        .otherwise(None)
        .cast(pl.Int8)
    )
    out = out.with_columns(level.alias("clim_level"))

    def pick(name: str) -> pl.Expr:
        return (
            pl.when(pl.col("clim_level") == 1)
            .then(pl.col(f"l1_{name}"))
            .when(pl.col("clim_level") == 2)
            .then(pl.col(f"l2_{name}"))
            .when(pl.col("clim_level") == 3)
            .then(pl.col(f"l3_{name}"))
            .otherwise(None)
            .alias(name)
        )

    out = out.with_columns(pick("n").alias("clim_n"), pick("med_t"), pick("mad_t"), pick("med_s"), pick("mad_s"))
    drop = [f"l{lvl}_{c}" for lvl in (1, 2, 3) for c in ("n", "med_t", "mad_t", "med_s", "mad_s")]
    return out.drop(drop)


def residual_features(df: pl.DataFrame) -> pl.DataFrame:
    """Residuo robusto con signo: (x - mediana) / (1,4826 * max(MAD, resolucion) + epsilon)."""
    return df.with_columns(
        (
            (pl.col("temperature") - pl.col("med_t"))
            / (MAD_SCALE * pl.max_horizontal(pl.col("mad_t"), pl.lit(MAD_FLOOR_T)) + EPSILON)
        ).alias("t_res"),
        (
            (pl.col("salinity") - pl.col("med_s"))
            / (MAD_SCALE * pl.max_horizontal(pl.col("mad_s"), pl.lit(MAD_FLOOR_S)) + EPSILON)
        ).alias("s_res"),
    )


# --------------------------------------------------------------------------- gradientes y picos


def vertical_features(df: pl.DataFrame) -> pl.DataFrame:
    """
    Gradiente vertical y pico por variable, con la distancia real en presion entre niveles.

    - Gradiente: diferencia hacia atras (x_i - x_{i-1}) / dp si el nivel anterior esta a <= 4 dbar; si no,
      diferencia hacia delante si el siguiente esta a <= 4 dbar; si ninguno, nulo (nivel aislado).
    - Pico: |x_i - x_interpolado| - |x_{i+1} - x_{i-1}| / 2, con x_interpolado lineal ponderado por la
      distancia en presion a los dos vecinos (si estan a igual distancia es la media, como en QARTOD).
      Primer y ultimo nivel del lance: 0.0. Interior con un vecino a > 4 dbar: nulo.
    Los nulos se excluyen despues del ajuste y se cuentan; nunca se rellenan con cero.
    """
    d = df.sort("cast_id", "pressure")
    cid = "cast_id"
    p = pl.col("pressure")
    d = d.with_columns(
        p.shift(1).over(cid).alias("_p_prev"),
        p.shift(-1).over(cid).alias("_p_next"),
        pl.col("temperature").shift(1).over(cid).alias("_t_prev"),
        pl.col("temperature").shift(-1).over(cid).alias("_t_next"),
        pl.col("salinity").shift(1).over(cid).alias("_s_prev"),
        pl.col("salinity").shift(-1).over(cid).alias("_s_next"),
    ).with_columns(
        (p - pl.col("_p_prev")).alias("_dp_prev"),
        (pl.col("_p_next") - p).alias("_dp_next"),
    )
    ok_prev = (pl.col("_dp_prev") <= MAX_NEIGHBOR_DP).fill_null(False)
    ok_next = (pl.col("_dp_next") <= MAX_NEIGHBOR_DP).fill_null(False)
    is_edge = pl.col("_p_prev").is_null() | pl.col("_p_next").is_null()

    def grad(x: str) -> pl.Expr:
        back = (pl.col(x) - pl.col(f"_{x[0]}_prev")) / pl.col("_dp_prev")
        fwd = (pl.col(f"_{x[0]}_next") - pl.col(x)) / pl.col("_dp_next")
        return pl.when(ok_prev).then(back).when(ok_next).then(fwd).otherwise(None)

    def spike(x: str) -> pl.Expr:
        k = x[0]
        interp = pl.col(f"_{k}_prev") + (pl.col(f"_{k}_next") - pl.col(f"_{k}_prev")) * (
            pl.col("_dp_prev") / (pl.col("_dp_prev") + pl.col("_dp_next"))
        )
        val = (pl.col(x) - interp).abs() - (pl.col(f"_{k}_next") - pl.col(f"_{k}_prev")).abs() / 2.0
        return pl.when(is_edge).then(0.0).when(ok_prev & ok_next).then(val).otherwise(None)

    d = d.with_columns(
        grad("temperature").alias("g_t"),
        grad("salinity").alias("g_s"),
        spike("temperature").alias("spike_t"),
        spike("salinity").alias("spike_s"),
        is_edge.alias("is_edge_level"),
    )
    return d.drop([c for c in d.columns if c.startswith("_")])


# --------------------------------------------------------------------------- modelo


def feature_frame(df: pl.DataFrame, clim: Climatology) -> pl.DataFrame:
    """Climatologia, residuos y variables verticales para un DataFrame ordenable por lance y presion."""
    return residual_features(attach_climatology(vertical_features(df), clim))


def _valid_mask(df: pl.DataFrame, cols: tuple[str, ...]) -> pl.Series:
    expr = pl.lit(True)
    for c in cols:
        expr = expr & pl.col(c).cast(pl.Float64).is_finite().fill_null(False)
    return df.select(expr.alias("m"))["m"]


def fit_model(x_train: np.ndarray) -> Any:
    from sklearn.ensemble import IsolationForest

    model = IsolationForest(
        n_estimators=100,
        max_samples=256,
        contamination="auto",
        random_state=SEED,
        n_jobs=-1,
    )
    model.fit(x_train)
    return model


def score_rows(model: Any, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``score_samples``, ``decision_function = score_samples - offset_`` y etiqueta (-1 / +1)."""
    s = model.score_samples(x)
    dfn = s - model.offset_
    lab = np.where(dfn < 0, -1, 1)
    return s, dfn, lab


@dataclass
class VariantResult:
    name: str
    features: tuple[str, ...]
    model: Any
    table: pl.DataFrame  # filas puntuables con todas las columnas
    n_unscored: int


def run_variant(
    df_split: pl.DataFrame,
    clim: Climatology,
    features: tuple[str, ...],
    name: str,
) -> VariantResult:
    """Ajusta con train y puntua todo. Las filas con una variable no definida no se puntuan."""
    ff = feature_frame(df_split, clim)
    mask = _valid_mask(ff, features)
    scorable = ff.filter(mask)
    train = scorable.filter(pl.col("split") == "train")
    model = fit_model(train.select(features).to_numpy())
    s, dfn, lab = score_rows(model, scorable.select(features).to_numpy())
    table = scorable.with_columns(
        pl.Series("score_samples", s),
        pl.Series("decision_function", dfn),
        pl.Series("is_anomaly", lab.astype(np.int8)),
    )
    return VariantResult(name, features, model, table, ff.height - scorable.height)


# --------------------------------------------------------------------------- resumen


def sensitivity(table: pl.DataFrame) -> dict[str, Any]:
    """
    Cortes de sensibilidad en la escala unica ``decision_function`` (= ``score_samples`` + 0,5).

    Anomalia = ``decision_function < corte``. El corte teorico de Liu et al. es 0 (equivale a
    ``score_samples < -0,5``). Los cortes calibrados son percentiles bajos de ``decision_function`` en train.
    """
    tr = table.filter(pl.col("split") == "train")["decision_function"].to_numpy()
    te = table.filter(pl.col("split") == "test")["decision_function"].to_numpy()
    rows = []
    for q in PERCENTILES:
        thr = float(np.percentile(tr, q))
        rows.append(
            {
                "corte": f"percentil_{q:g}_train",
                "umbral_decision_function": thr,
                "umbral_score_samples": thr - 0.5,
                "filas_test": int((te < thr).sum()),
                "pct_test": float((te < thr).mean() * 100),
                "pct_train": float((tr < thr).mean() * 100),
            }
        )
    rows.append(
        {
            "corte": "teorico_Liu",
            "umbral_decision_function": 0.0,
            "umbral_score_samples": THEORETICAL_THRESHOLD,
            "filas_test": int((te < 0).sum()),
            "pct_test": float((te < 0).mean() * 100),
            "pct_train": float((tr < 0).mean() * 100),
        }
    )
    return {"escala": SCALE_NOTE, "n_train": int(tr.size), "n_test": int(te.size), "cortes": rows}


def worst_casts(table: pl.DataFrame, n: int = 15) -> pl.DataFrame:
    """Los ``n`` lances de test con peor ``decision_function`` minima, con la fila responsable."""
    te = table.filter(pl.col("split") == "test").sort("decision_function")
    return te.group_by("cast_id", maintain_order=True).first().head(n).select(
        "cast_id", "campaign_id", "timestamp", "pressure", "temperature", "salinity", "qf_contract", "decision_function", "score_samples"
    )


def control_casts(table: pl.DataFrame, n: int = 25, seed: int = SEED, score_cut: float | None = None) -> pl.DataFrame:
    """
    Muestra aleatoria de lances de test sin ninguna fila marcada.

    Por defecto, marcada = ``decision_function < 0`` (corte teorico -0.5). Con ``score_cut`` (por ejemplo, el
    percentil 1 de train) marcada = ``score_samples < score_cut``.
    """
    te = table.filter(pl.col("split") == "test")
    flagged = (pl.col("decision_function") < 0) if score_cut is None else (pl.col("score_samples") < score_cut)
    clean = te.group_by("cast_id").agg((~flagged).all().alias("ok"), pl.col("decision_function").min().alias("min_dec"), pl.col("timestamp").first(), pl.len().alias("n_filas"))
    clean = clean.filter(pl.col("ok")).sort("cast_id")
    k = min(n, clean.height)
    return clean.sample(n=k, seed=seed, shuffle=True).sort("cast_id") if k else clean


def depth_breakdown(table: pl.DataFrame) -> list[dict[str, Any]]:
    """Tasa de anomalias por estrato de profundidad y bloque, con el soporte de la climatologia."""
    edges = [("<=100", pl.col("pressure") <= 100), ("100-125", (pl.col("pressure") > 100) & (pl.col("pressure") <= 125)), (">125", pl.col("pressure") > 125)]
    train_scores = table.filter(pl.col("split") == "train")["score_samples"].to_numpy()
    p1 = float(np.percentile(train_scores, 1.0))
    p5 = float(np.percentile(train_scores, 5.0))
    out = []
    for label, cond in edges:
        for split in ("train", "test"):
            sub = table.filter(cond & (pl.col("split") == split))
            if sub.height == 0:
                out.append({"estrato_dbar": label, "split": split, "filas": 0})
                continue
            out.append(
                {
                    "estrato_dbar": label,
                    "split": split,
                    "filas": sub.height,
                    "lances": sub["cast_id"].n_unique(),
                    "tasa_corte_teorico_pct": float((sub["decision_function"] < 0).mean() * 100),
                    "tasa_bajo_p1_train_pct": float((sub["score_samples"] < p1).mean() * 100),
                    "tasa_bajo_p5_train_pct": float((sub["score_samples"] < p5).mean() * 100),
                    "clim_n_mediana": float(sub["clim_n"].median()),
                    "pct_filas_nivel_anual": float((sub["clim_level"] == 3).mean() * 100),
                    "pct_filas_nivel_mensual": float((sub["clim_level"] == 1).mean() * 100),
                }
            )
    return out


def feature_shift(table: pl.DataFrame) -> list[dict[str, Any]]:
    """Mediana de los residuos y de los gradientes por estrato y bloque: separa 'mas profundo' de 'mas calido'."""
    edges = [("<=100", pl.col("pressure") <= 100), (">100", pl.col("pressure") > 100)]
    out = []
    for label, cond in edges:
        for split in ("train", "test"):
            sub = table.filter(cond & (pl.col("split") == split))
            out.append(
                {
                    "estrato_dbar": label,
                    "split": split,
                    "filas": sub.height,
                    "mediana_t_res": float(sub["t_res"].median()),
                    "mediana_s_res": float(sub["s_res"].median()),
                    "pct_abs_t_res_mayor_3": float((sub["t_res"].abs() > 3).mean() * 100),
                    "pct_abs_s_res_mayor_3": float((sub["s_res"].abs() > 3).mean() * 100),
                    "pct_abs_g_t_mayor_0.2": float((sub["g_t"].abs() > 0.2).mean() * 100),
                }
            )
    return out


def mad_report(train_rows: pl.DataFrame, clim: Climatology) -> dict[str, Any]:
    """MAD minimo real en train y cuantas celdas y filas tocan el suelo."""
    rep: dict[str, Any] = {"suelo_T": MAD_FLOOR_T, "suelo_S": MAD_FLOOR_S}
    for lvl, tab in (("mensual", clim.level1), ("trimestral", clim.level2), ("anual", clim.level3)):
        rep[f"mad_min_T_{lvl}"] = float(tab["mad_t"].min())
        rep[f"mad_min_S_{lvl}"] = float(tab["mad_s"].min())
        rep[f"celdas_{lvl}"] = tab.height
        rep[f"celdas_{lvl}_con_MAD_T_bajo_suelo"] = int((tab["mad_t"] < MAD_FLOOR_T).sum())
        rep[f"celdas_{lvl}_con_MAD_S_bajo_suelo"] = int((tab["mad_s"] < MAD_FLOOR_S).sum())
    used = train_rows.filter(pl.col("mad_t").is_not_null())
    rep["filas_train_con_suelo_activo_T"] = int((used["mad_t"] < MAD_FLOOR_T).sum())
    rep["filas_train_con_suelo_activo_S"] = int((used["mad_s"] < MAD_FLOOR_S).sum())
    rep["mad_min_T_en_celdas_usadas"] = float(used["mad_t"].min())
    rep["mad_min_S_en_celdas_usadas"] = float(used["mad_s"].min())
    rep["filas_train_evaluadas"] = used.height
    rep["clim_n_minimo_en_filas_train"] = int(used["clim_n"].min())
    return rep


# --------------------------------------------------------------------------- banco sintetico


def _local_sigma(row_mad: np.ndarray, floor: float) -> np.ndarray:
    return MAD_SCALE * np.maximum(row_mad, floor)


def inject_faults(
    clean: pl.DataFrame,
    clim: Climatology,
    *,
    seed: int = SEED,
) -> pl.DataFrame:
    """
    Copias de lances limpios con un fallo inyectado (3 tipos x 3 severidades).

    Severidad = multiplo de sigma local (1,4826 * MAD de la climatologia de train). Cada fila lleva
    ``label`` (1 si se desplazo >= 1 sigma) y ``fault``, ``severity``.
    """
    rng = np.random.default_rng(seed)
    base = attach_climatology(clean.sort("cast_id", "pressure"), clim)
    frames: list[pl.DataFrame] = []
    for cid in base["cast_id"].unique(maintain_order=True).to_list():
        cast = base.filter(pl.col("cast_id") == cid)
        n = cast.height
        if n < 12 or cast["med_t"].null_count() > 0:
            continue
        sig_t = _local_sigma(cast["mad_t"].to_numpy(), MAD_FLOOR_T)
        sig_s = _local_sigma(cast["mad_s"].to_numpy(), MAD_FLOOR_S)
        t0 = cast["temperature"].to_numpy().astype(float)
        s0 = cast["salinity"].to_numpy().astype(float)
        for fault in FAULTS:
            for sev, mult in SEVERITIES.items():
                t, s = t0.copy(), s0.copy()
                dt, ds = np.zeros(n), np.zeros(n)
                if fault == "spikes":
                    idx = rng.choice(np.arange(2, n - 2), size=4, replace=False)
                    for j, i in enumerate(idx):
                        sign = rng.choice([-1.0, 1.0])
                        if j % 2 == 0:
                            dt[i] = sign * mult * sig_t[i]
                        else:
                            ds[i] = sign * mult * sig_s[i]
                elif fault == "drift":
                    start = int(rng.integers(n // 4, n // 2))
                    ramp = np.zeros(n)
                    ramp[start:] = np.linspace(0.0, 1.0, n - start)
                    sign = rng.choice([-1.0, 1.0])
                    dt = sign * mult * sig_t * ramp
                else:  # decoupled_ts: T sube y S baja a la vez en un bloque, cada una dentro de rango
                    start = int(rng.integers(2, n - 6))
                    blk = slice(start, start + 4)
                    dt[blk] = mult * sig_t[blk]
                    ds[blk] = -mult * sig_s[blk]
                t = t + dt
                s = s + ds
                lab = ((np.abs(dt) >= sig_t) | (np.abs(ds) >= sig_s)).astype(np.int8)
                frames.append(
                    cast.with_columns(
                        pl.Series("temperature", t),
                        pl.Series("salinity", s),
                        pl.lit(f"{cid}|{fault}|{sev}").alias("cast_id"),
                        pl.lit(cid).alias("base_cast_id"),
                        pl.lit(fault).alias("fault"),
                        pl.lit(sev).alias("severity"),
                        pl.Series("label", lab),
                    ).select(
                        [c for c in cast.columns if c not in ("med_t", "mad_t", "med_s", "mad_s", "clim_level", "clim_n", "p_bin")]
                        + ["base_cast_id", "fault", "severity", "label"]
                    )
                )
    return pl.concat(frames) if frames else clean.head(0)


def _contract_flags(df: pl.DataFrame) -> np.ndarray:
    """Marca de ``radial_contract.py`` (qf_contract en {3, 4}) evaluado sobre las series inyectadas."""
    from ieo.validators.radial_contract import evaluate_level1_arrays

    res = evaluate_level1_arrays(
        pressure=df["pressure"].to_numpy(),
        temp=df["temperature"].to_numpy(),
        sal=df["salinity"].to_numpy(),
        lat=df["lat_deg"].fill_null(43.7).to_numpy(),
        lon=df["lon_deg"].fill_null(-5.6).to_numpy(),
        cast_ids=df["cast_id"].to_numpy(),
    )
    q = np.asarray(res.qf_contract)
    return (q == 3) | (q == 4)


def _prf(y: np.ndarray, flag: np.ndarray) -> dict[str, float]:
    tp = float(((y == 1) & flag).sum())
    fp = float(((y == 0) & flag).sum())
    fn = float(((y == 1) & ~flag).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {"precision": prec, "recall": rec, "f1": f1, "tp": tp, "fp": fp, "fn": fn}


def synthetic_benchmark(
    df_split: pl.DataFrame,
    df_all_rows: pl.DataFrame,
    clim: Climatology,
    variants: dict[str, VariantResult],
    *,
    max_casts: int = 30,
) -> dict[str, Any]:
    """
    Banco sintetico sobre lances limpios de test, sin reentrenar.

    Lance limpio: ninguna de sus filas originales (antes de filtrar) tiene qf_contract == 4, todas tienen T y S
    finitas y tiene >= 40 niveles (se admite qf 3: en la capa homogenea el flatline marca como sospechoso un
    perfil normal); no depende de lo que opine el modelo. Se comparan tres sistemas: contrato solo, IF solo
    (decision_function < 0) y contrato + IF.
    """
    from sklearn.metrics import average_precision_score

    orig = df_all_rows.group_by("cast_id").agg(
        (pl.col("qf_contract") != 4).all().alias("todo_pass"),
        (_is_finite("temperature") & _is_finite("salinity")).all().alias("todo_finito"),
        pl.len().alias("n"),
    )
    ok_ids = orig.filter(pl.col("todo_pass") & pl.col("todo_finito") & (pl.col("n") >= 40))["cast_id"]
    test_ids = df_split.filter(pl.col("split") == "test")["cast_id"].unique()
    clean_ids = sorted(set(ok_ids.to_list()) & set(test_ids.to_list()))[:max_casts]
    clean = df_split.filter(pl.col("cast_id").is_in(clean_ids)).with_columns(pl.lit("test").alias("split"))
    inj = inject_faults(clean, clim)
    out: dict[str, Any] = {"lances_base": len(clean_ids), "filas_inyectadas": inj.height, "severidades_sigma": SEVERITIES}
    contract = _contract_flags(inj)
    y_all = inj["label"].to_numpy()
    for vname, var in variants.items():
        ff = feature_frame(inj, clim)
        ff = ff.with_columns(pl.Series("_contract", contract))
        mask = _valid_mask(ff, var.features).to_numpy()
        x = ff.filter(pl.Series(mask)).select(var.features).to_numpy()
        _, dfn, _ = score_rows(var.model, x)
        sub = ff.filter(pl.Series(mask)).with_columns(pl.Series("_dec", dfn))
        y = sub["label"].to_numpy()
        c = sub["_contract"].to_numpy()
        iff = sub["_dec"].to_numpy() < 0
        hyb = c | iff
        thr1 = float(np.percentile(var.table.filter(pl.col("split") == "train")["decision_function"].to_numpy(), 1.0))
        iff1 = sub["_dec"].to_numpy() < thr1
        hyb1 = c | iff1
        res: dict[str, Any] = {
            "filas_sin_features": int(inj.height - sub.height),
            "etiquetas_positivas_perdidas_por_falta_de_features": int(y_all.sum() - y.sum()),
        }
        res["pr_auc_if"] = float(average_precision_score(y, -sub["_dec"].to_numpy()))
        res["pr_auc_contrato"] = float(average_precision_score(y, c.astype(float)))
        res["umbral_if_teorico"] = "decision_function < 0 (score_samples < -0,5)"
        res["umbral_if_p1_decision_function"] = thr1
        res["global"] = {
            "contrato": _prf(y, c),
            "if": _prf(y, iff),
            "hibrido": _prf(y, hyb),
            "if_p1": _prf(y, iff1),
            "hibrido_p1": _prf(y, hyb1),
        }
        by = []
        for fault in FAULTS:
            for sev in SEVERITIES:
                m = ((sub["fault"] == fault) & (sub["severity"] == sev)).to_numpy()
                if not m.any() or y[m].sum() == 0:
                    continue
                by.append(
                    {
                        "fallo": fault,
                        "severidad": sev,
                        "filas_etiquetadas": int(y[m].sum()),
                        "pr_auc_if": float(average_precision_score(y[m], -sub["_dec"].to_numpy()[m])),
                        "contrato": _prf(y[m], c[m]),
                        "if": _prf(y[m], iff[m]),
                        "hibrido": _prf(y[m], hyb[m]),
                        "if_p1": _prf(y[m], iff1[m]),
                        "hibrido_p1": _prf(y[m], hyb1[m]),
                    }
                )
        res["por_fallo_y_severidad"] = by
        out[vname] = res
    return out


# --------------------------------------------------------------------------- casos reales


def real_cases(
    variants: dict[str, VariantResult],
    df_split: pl.DataFrame,
    clim: Climatology,
) -> dict[str, Any]:
    """
    Posicion de los casos reales llamativos en la distribucion de puntuaciones.

    ``rcan201205stC2cast001`` pertenece a train (campañas antiguas): se informa su puntuacion en la muestra
    y tambien la que daria un modelo reajustado sin ese lance (evaluacion fuera de muestra).
    """
    out: dict[str, Any] = {}
    cid = "rcan201205stC2cast001"
    for vname, var in variants.items():
        tab = var.table
        res: dict[str, Any] = {}
        sub = tab.filter(pl.col("cast_id") == cid)
        if sub.height == 0:
            out[vname] = {"aviso": f"{cid} no esta entre las filas puntuables"}
            continue
        split = sub["split"][0]
        scores_all = tab["score_samples"].to_numpy()
        # reajuste sin el lance (la climatologia no se toca: la mediana y el MAD son robustos)
        train_wo = tab.filter((pl.col("split") == "train") & (pl.col("cast_id") != cid))
        model_wo = fit_model(train_wo.select(var.features).to_numpy())
        _, dec_wo, _ = score_rows(model_wo, sub.select(var.features).to_numpy())
        train_dec_wo = score_rows(model_wo, train_wo.select(var.features).to_numpy())[1]
        pct_rank = [float((train_dec_wo < d).mean() * 100) for d in dec_wo]
        res["split_del_lance"] = split
        res["niveles"] = [
            {
                "pressure": float(r["pressure"]),
                "S": float(r["salinity"]),
                "T": float(r["temperature"]),
                "qf_contract": int(r["qf_contract"]),
                "decision_en_muestra": float(r["decision_function"]),
                "percentil_dentro_de_train_(en_muestra)": float((scores_all[tab["split"].to_numpy() == "train"] < r["score_samples"]).mean() * 100),
                "decision_fuera_de_muestra": float(dec_wo[i]),
                "percentil_fuera_de_muestra_(0=el_mas_raro)": pct_rank[i],
                "es_anomalia_fuera_de_muestra": bool(dec_wo[i] < 0),
            }
            for i, r in enumerate(sub.iter_rows(named=True))
            if r["pressure"] <= 10
        ]
        res["min_decision_lance_en_muestra"] = float(sub["decision_function"].min())
        res["min_decision_lance_fuera_de_muestra"] = float(dec_wo.min())
        out[vname] = res
    return out


# --------------------------------------------------------------------------- orquestacion


def isolated_report(df: pl.DataFrame) -> dict[str, Any]:
    """Cuantos niveles quedan sin gradiente o sin pico por vecinos a > 4 dbar (nunca se rellenan con 0)."""
    ff = vertical_features(df)
    interior = ~ff["is_edge_level"]
    return {
        "niveles_sin_g_t": int(ff["g_t"].is_null().sum()),
        "niveles_sin_g_s": int(ff["g_s"].is_null().sum()),
        "niveles_interiores_sin_pico": int((ff["spike_t"].is_null() & interior).sum()),
        "niveles_con_hueco_pero_con_gradiente": int(
            ff.select((pl.col("g_t").is_not_null() & (pl.col("pressure").diff().over("cast_id") > 2)).sum()).item()
        ),
        "lances_con_algun_nivel_aislado": ff.filter(pl.col("g_t").is_null() | (pl.col("spike_t").is_null() & interior))["cast_id"].n_unique(),
    }


class NoStationDataError(ValueError):
    """El run no contiene lances de Cudillero E2 desde 2004 (por ejemplo, un run de demostracion)."""


def run_pipeline(
    run_dir: Path,
    out_dir: Path | None = None,
    *,
    variants_to_run: tuple[str, ...] = ("4d", "6d"),
    benchmark: bool = True,
) -> dict[str, Any]:
    """
    Ejecuta el modulo sobre un run. ``variants_to_run`` admite ``"4d"`` y ``"6d"``; ``benchmark`` activa
    el banco sintetico y el analisis de casos reales (mas lento: reajusta modelos y evalua el contrato).
    """
    run_dir = Path(run_dir)
    out_dir = Path(out_dir) if out_dir else run_dir / "iforest_v2"
    harmonized = run_dir / "data" / "perfiles_all.ctd_2dbar.parquet"
    manifest = run_dir / "ingest_manifest.csv"
    if not harmonized.is_file() or not manifest.is_file():
        raise NoStationDataError(f"Faltan {harmonized.name} o {manifest.name} en {run_dir}")
    df_all = load_station_profiles(harmonized, manifest)
    if df_all.is_empty():
        raise NoStationDataError("Sin lances de cudillero estacion 2 desde 2004 en este run")
    out_dir.mkdir(parents=True, exist_ok=True)
    usable, clean_report = clean_profiles(df_all)
    df = split_campaigns(usable)
    train = df.filter(pl.col("split") == "train")
    clim = build_climatology(train)
    train_attached = attach_climatology(train, clim)
    summary: dict[str, Any] = {
        "run_id": run_dir.name,
        "escala_puntuacion": SCALE_NOTE,
        "saneamiento": clean_report,
        "particion": {
            "campañas_train": train["campaign_id"].n_unique(),
            "campañas_test": df.filter(pl.col("split") == "test")["campaign_id"].n_unique(),
            "train_hasta": str(train["timestamp"].max()),
            "test_desde": str(df.filter(pl.col("split") == "test")["timestamp"].min()),
        },
        "vecinos_aislados": isolated_report(df),
        "suelo_mad": mad_report(train_attached, clim),
        "nivel_climatologia_filas_train": {
            str(k): int(v) for k, v in train_attached.group_by("clim_level").len().iter_rows() if k is not None
        },
    }
    variants = {name: run_variant(df, clim, FEATURE_SETS[name], name) for name in variants_to_run}
    comparativa: dict[str, Any] = {}
    for name, var in variants.items():
        tab = var.table
        tab.write_parquet(out_dir / f"anomalies_{name}.parquet")
        w = worst_casts(tab)
        c = control_casts(tab)
        p1 = float(np.percentile(tab.filter(pl.col("split") == "train")["score_samples"].to_numpy(), 1.0))
        c1 = control_casts(tab, score_cut=p1)
        c1.write_csv(out_dir / f"audit_control_casts_p1_{name}.csv")
        w.write_csv(out_dir / f"audit_top15_casts_{name}.csv")
        c.write_csv(out_dir / f"audit_control_casts_{name}.csv")
        summary[name] = {
            "offset_": float(var.model.offset_),
            "filas_no_puntuadas_por_features": var.n_unscored,
            "sensibilidad": sensitivity(tab),
            "lances_prioritarios_test": w.to_dicts(),
            "lances_control_test": c.select("cast_id", "n_filas", "min_dec").to_dicts(),
            "lances_control_test_corte_p1_train": c1.select("cast_id", "n_filas", "min_dec").to_dicts(),
            "desplazamiento_variables": feature_shift(tab),
            "desglose_profundidad": depth_breakdown(tab),
            "filas_test_anomalas": int(((tab["split"] == "test") & (tab["is_anomaly"] == -1)).sum()),
            "filas_train_anomalas": int(((tab["split"] == "train") & (tab["is_anomaly"] == -1)).sum()),
        }
        comparativa[name] = {
            "top15_ids": w["cast_id"].to_list(),
        }
    if "4d" in comparativa and "6d" in comparativa:
        a, b = comparativa["4d"]["top15_ids"], comparativa["6d"]["top15_ids"]
        summary["comparativa_4d_6d"] = {"top15_en_comun": len(set(a) & set(b)), "solo_4d": sorted(set(a) - set(b)), "solo_6d": sorted(set(b) - set(a))}
    if benchmark:
        summary["banco_sintetico"] = synthetic_benchmark(df, df_all, clim, variants)
        summary["casos_reales"] = real_cases(variants, df, clim)
    summary["variantes"] = list(variants)
    (out_dir / "iforest_v2_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-dir", required=True, type=Path)
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--variants", choices=("4d", "6d", "both"), default="both")
    ap.add_argument("--no-benchmark", action="store_true", help="omite el banco sintetico y los casos reales")
    args = ap.parse_args()
    variants = ("4d", "6d") if args.variants == "both" else (args.variants,)
    s = run_pipeline(args.run_dir, args.out_dir, variants_to_run=variants, benchmark=not args.no_benchmark)
    print(f"OK: {len(s)} secciones en {(args.out_dir or args.run_dir / 'iforest_v2')}")


if __name__ == "__main__":
    main()
