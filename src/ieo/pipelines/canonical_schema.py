from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
import pandas as pd
import polars as pl

from ieo.catalog.radials import DEFAULT_REFERENCE_COORDS, RADIAL_REFERENCE_COORDS

# Factor exacto NIST: 1 psi = 6894.757293168361 Pa = 0.6894757293168361 dbar.
PSI_TO_DBAR: float = 0.6894757293168361

# Conversión estándar ITS-68 → ITS-90: T_90 = T_68 / 1.00024.
ITS68_TO_ITS90_DIVISOR: float = 1.00024
_ITS68_TEMP_COLUMNS: frozenset[str] = frozenset(
    {"t068", "t068c", "ts068", "potemp068", "potemp068c"}
)

# Columnas verdaderas de profundidad en metros.
_DEPTH_METERS_CANDIDATES: tuple[str, ...] = (
    "profundidad_m",
    "profundidad",
    "depth",
    "deps",
    "depsm",
    "dep_sm",
    "dep_sm [m]",
    "dep",
)

# Columnas verdaderas de presión en decibares (nunca psi sin convertir).
_PRESSURE_DBAR_CANDIDATES: tuple[str, ...] = (
    "pressure_dbar",
    "pressure",
    "presion_dbar",
    "presion",
    "prdm",
    "prdm [db]",
    "prdm [m]",
    "prsm",
    "prsm [db]",
    "prm",
    "press",
    "pr",
)

# Columnas de presión en psi (requieren conversión explícita a dbar).
_PRESSURE_PSI_CANDIDATES: tuple[str, ...] = (
    "prse",
    "prse [psi]",
)

# Candidatos legados para utilidades pandas de profundidad (sin incluir psi crudo).
_DEPTH_SOURCE_CANDIDATES: tuple[str, ...] = (
    *_DEPTH_METERS_CANDIDATES,
    *_PRESSURE_DBAR_CANDIDATES,
)


@dataclass(frozen=True, slots=True)
class CTDCanonicalSchema:
    """
    Esquema canónico CTD (no destructivo).

    Conserva todas las columnas históricas en español (`fecha`, `estacion`, `cast`,
    `profundidad_m`, `temperatura_c`, `salinidad_psu`) e incorpora `pressure_dbar`
    (decibares reales) y `lat_deg` / `lon_deg` para TEOS-10.
    """

    # Identidad / claves
    run_id: str = "run_id"
    source_file: str = "source_file"
    row_id: str = "row_id"

    # Tiempo / muestreo / posición
    fecha: str = "fecha"  # Datetime (UTC si se conoce)
    estacion: str = "estacion"
    cast: str = "cast"
    lat_deg: str = "lat_deg"
    lon_deg: str = "lon_deg"

    # Variables oceanográficas base
    profundidad_m: str = "profundidad_m"
    pressure_dbar: str = "pressure_dbar"
    temperatura_c: str = "temperatura_c"
    salinidad_psu: str = "salinidad_psu"

    def required_columns(self) -> list[str]:
        return [
            self.fecha,
            self.estacion,
            self.cast,
            self.profundidad_m,
            self.pressure_dbar,
            self.temperatura_c,
        ]


def _first_present(candidates: Iterable[str], columns: list[str]) -> str | None:
    cols = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand.lower() in cols:
            return cols[cand.lower()]
    return None


def resolve_depth_source_column(columns: list[str]) -> str | None:
    """Nombre real de la columna de profundidad/presión (en m o dbar, nunca psi) en un CTD SBE."""
    return _first_present(_DEPTH_SOURCE_CANDIDATES, columns)


def resolve_pressure_dbar_column(columns: list[str]) -> str | None:
    """Nombre real de la columna de presión en decibares en un CTD SBE, si existe."""
    return _first_present(_PRESSURE_DBAR_CANDIDATES, columns)


def ensure_profundidad_m_pandas(df: pd.DataFrame, *, col_out: str = "profundidad_m") -> pd.DataFrame:
    """Garantiza ``profundidad_m`` en pandas convirtiendo desde ``pressure_dbar`` o ``prse`` si falta."""
    if col_out in df.columns:
        return df
    cols_list = [str(c) for c in df.columns]
    src_m = _first_present(_DEPTH_METERS_CANDIDATES, cols_list)
    out = df.copy()
    if src_m is not None:
        out[col_out] = pd.to_numeric(out[src_m], errors="coerce")
        return out
    src_p = _first_present(_PRESSURE_DBAR_CANDIDATES, cols_list)
    src_psi = _first_present(_PRESSURE_PSI_CANDIDATES, cols_list)
    if src_p is not None or src_psi is not None:
        p_vals = (
            pd.to_numeric(out[src_p], errors="coerce").to_numpy(dtype=float)
            if src_p is not None
            else pd.to_numeric(out[src_psi], errors="coerce").to_numpy(dtype=float) * PSI_TO_DBAR
        )
        lat_col = _first_present(("lat_deg", "lat", "latitude"), cols_list)
        lat_vals = (
            pd.to_numeric(out[lat_col], errors="coerce").fillna(DEFAULT_REFERENCE_COORDS[0]).to_numpy(dtype=float)
            if lat_col is not None
            else np.full(len(out), DEFAULT_REFERENCE_COORDS[0], dtype=float)
        )
        try:
            import gsw  # type: ignore[import-untyped]

            z_out = np.full(len(out), np.nan, dtype=float)
            ok = np.isfinite(p_vals) & np.isfinite(lat_vals)
            if bool(ok.any()):
                z_out[ok] = -gsw.z_from_p(p_vals[ok], lat_vals[ok])
            out[col_out] = z_out
        except ImportError:
            out[col_out] = p_vals
        return out
    out[col_out] = pd.NA
    return out


def _radial_coord_expr(has_radial_col: bool, *, idx: int) -> pl.Expr:
    """Expresión Polars con el centroide (lat si idx=0, lon si idx=1) por ``radial_id``."""
    default_val = float(DEFAULT_REFERENCE_COORDS[idx])
    if not has_radial_col:
        return pl.lit(default_val, dtype=pl.Float64)
    r_norm = pl.col("radial_id").cast(pl.Utf8, strict=False).str.strip_chars().str.to_lowercase()
    expr: pl.Expr = pl.lit(default_val, dtype=pl.Float64)
    for rid, coords in RADIAL_REFERENCE_COORDS.items():
        expr = pl.when(r_norm == rid).then(pl.lit(float(coords[idx]), dtype=pl.Float64)).otherwise(expr)
    return expr


def _depth_to_pressure_struct_batch(s: pl.Series) -> pl.Series:
    try:
        import gsw  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(
            "La librería 'gsw' (TEOS-10) es obligatoria para convertir profundidad (m) a pressure_dbar."
        ) from exc

    unnested = s.struct.unnest()
    z = unnested["z"].to_numpy().astype(float)
    lat = unnested["lat"].to_numpy().astype(float)
    out = np.full(z.shape, np.nan, dtype=float)
    ok = np.isfinite(z) & np.isfinite(lat)
    if bool(ok.any()):
        out[ok] = gsw.p_from_z(-z[ok], lat[ok])
    return pl.Series(
        "pressure_dbar",
        [float(v) if np.isfinite(v) else None for v in out.tolist()],
        dtype=pl.Float64,
    )


def _pressure_to_depth_struct_batch(s: pl.Series) -> pl.Series:
    try:
        import gsw  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(
            "La librería 'gsw' (TEOS-10) es obligatoria para convertir pressure_dbar a profundidad_m."
        ) from exc

    unnested = s.struct.unnest()
    p = unnested["p"].to_numpy().astype(float)
    lat = unnested["lat"].to_numpy().astype(float)
    out = np.full(p.shape, np.nan, dtype=float)
    ok = np.isfinite(p) & np.isfinite(lat)
    if bool(ok.any()):
        out[ok] = -gsw.z_from_p(p[ok], lat[ok])
    return pl.Series(
        "profundidad_m",
        [float(v) if np.isfinite(v) else None for v in out.tolist()],
        dtype=pl.Float64,
    )


def normalize_ctd_columns(lf: pl.LazyFrame, *, schema: CTDCanonicalSchema) -> pl.LazyFrame:
    """
    Normaliza nombres y tipos a un CTD canónico **sin eliminar filas con NaN/null**
    en profundidad, presión o temperatura (llegan intactas al contrato para recibir Flag 9).
    """

    cols = lf.collect_schema().names()
    has_radial = "radial_id" in cols

    col_z_m = _first_present(_DEPTH_METERS_CANDIDATES, cols)
    col_p_db = _first_present(_PRESSURE_DBAR_CANDIDATES, cols)
    col_p_psi = _first_present(_PRESSURE_PSI_CANDIDATES, cols)

    col_t = _first_present(
        [
            "temperatura_c",
            "temperatura",
            "temp",
            "temperature",
            "t090c",
            "t190c",
            "t068",
            "t068c",
            "tv290c",
            "ts068",
            "potemp068",
            "potemp068c",
        ],
        cols,
    )
    col_s = _first_present(
        ["salinidad_psu", "salinidad", "salinity", "sal", "sal00", "sal11"],
        cols,
    )
    col_fecha = _first_present(
        ["fecha", "date", "datetime", "timestamp"],
        cols,
    )
    col_est = _first_present(["estacion", "station", "est"], cols)
    col_cast = _first_present(["cast"], cols)
    col_lat = _first_present(["lat_deg", "lat", "latitude", "latitud"], cols)
    col_lon = _first_present(["lon_deg", "lon", "longitude", "longitud"], cols)

    lat_fallback = _radial_coord_expr(has_radial, idx=0)
    lon_fallback = _radial_coord_expr(has_radial, idx=1)

    if col_lat is not None:
        lat_raw = pl.col(col_lat).cast(pl.Float64, strict=False)
        lat_expr = (
            pl.when(lat_raw.is_not_null() & ~lat_raw.is_nan())
            .then(lat_raw)
            .otherwise(lat_fallback)
            .alias(schema.lat_deg)
        )
    else:
        lat_expr = lat_fallback.alias(schema.lat_deg)

    if col_lon is not None:
        lon_raw = pl.col(col_lon).cast(pl.Float64, strict=False)
        lon_expr = (
            pl.when(lon_raw.is_not_null() & ~lon_raw.is_nan())
            .then(lon_raw)
            .otherwise(lon_fallback)
            .alias(schema.lon_deg)
        )
    else:
        lon_expr = lon_fallback.alias(schema.lon_deg)

    exprs: list[pl.Expr] = []
    if col_fecha is not None:
        exprs.append(pl.col(col_fecha).cast(pl.Datetime, strict=False).alias(schema.fecha))
    if col_est is not None:
        exprs.append(pl.col(col_est).cast(pl.Utf8, strict=False).alias(schema.estacion))
    if col_cast is not None:
        exprs.append(pl.col(col_cast).cast(pl.Utf8, strict=False).alias(schema.cast))

    exprs.extend([lat_expr, lon_expr])

    # Profundidad inicial (m) y presión inicial (dbar; psi convertido explícitamente si es la única presión).
    if col_z_m is not None:
        exprs.append(pl.col(col_z_m).cast(pl.Float64, strict=False).alias(schema.profundidad_m))
    else:
        exprs.append(pl.lit(None, dtype=pl.Float64).alias(schema.profundidad_m))

    if col_p_db is not None:
        exprs.append(pl.col(col_p_db).cast(pl.Float64, strict=False).alias(schema.pressure_dbar))
    elif col_p_psi is not None:
        exprs.append(
            (pl.col(col_p_psi).cast(pl.Float64, strict=False) * PSI_TO_DBAR).alias(schema.pressure_dbar)
        )
    else:
        exprs.append(pl.lit(None, dtype=pl.Float64).alias(schema.pressure_dbar))

    if col_t is not None:
        t_expr = pl.col(col_t).cast(pl.Float64, strict=False)
        if col_t.lower() in _ITS68_TEMP_COLUMNS:
            t_expr = t_expr / ITS68_TO_ITS90_DIVISOR
        exprs.append(t_expr.alias(schema.temperatura_c))
    else:
        exprs.append(pl.lit(None, dtype=pl.Float64).alias(schema.temperatura_c))
    if col_s is not None:
        exprs.append(pl.col(col_s).cast(pl.Float64, strict=False).alias(schema.salinidad_psu))
    else:
        exprs.append(pl.lit(None, dtype=pl.Float64).alias(schema.salinidad_psu))

    consumed = {
        col_fecha,
        col_est,
        col_cast,
        col_lat,
        col_lon,
        col_z_m,
        col_p_db,
        col_p_psi,
        col_t,
        col_s,
    }
    keep = [c for c in cols if c not in consumed]
    out = lf.select([*exprs, *[pl.col(c) for c in keep]])

    has_direct_p = col_p_db is not None or col_p_psi is not None
    if not has_direct_p and col_z_m is not None:
        # Solo hay profundidad en metros -> convertir a decibares reales con TEOS-10 gsw.p_from_z.
        out = out.with_columns(
            pl.struct([pl.col(schema.profundidad_m).alias("z"), pl.col(schema.lat_deg).alias("lat")])
            .map_batches(_depth_to_pressure_struct_batch, return_dtype=pl.Float64)
            .alias(schema.pressure_dbar)
        )
    elif has_direct_p and col_z_m is None:
        # Solo hay presión en decibares -> derivar profundidad en metros reales para el visor.
        out = out.with_columns(
            pl.struct([pl.col(schema.pressure_dbar).alias("p"), pl.col(schema.lat_deg).alias("lat")])
            .map_batches(_pressure_to_depth_struct_batch, return_dtype=pl.Float64)
            .alias(schema.profundidad_m)
        )

    if schema.fecha in out.collect_schema().names():
        from ieo.validators.radial_contract import default_thresholds_from_env

        th = default_thresholds_from_env()
        fcol = pl.col(schema.fecha)
        out = out.filter(
            fcol.is_null()
            | fcol.dt.year().is_between(th.sampling_year_min, th.sampling_year_max, closed="both")
        )
    return out
