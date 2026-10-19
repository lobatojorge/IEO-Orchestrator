"""
Climatologia por profundidad - insumo de la Capa 2 (IF_new_methodology, Modulo 2).

Para que sirve
--------------
Para poder decir "este valor se aparta X desviaciones de lo normal" hace falta saber que es
lo normal **a esa profundidad, en ese mes y en esa estacion**. Esta tabla lo guarda.

Se usa la mediana y la MAD escalada (1.4826 * MAD, equivalente robusto de la desviacion
tipica) en lugar de media y sigma, porque la propia serie historica contiene errores que aun
no se han filtrado: la mediana no se mueve por unos pocos valores absurdos, la media si.

Por que se construye antes del paso 02
--------------------------------------
`run_qc_batch` reparte los perfiles entre procesos y cada trabajador solo ve su fichero, asi
que ninguno puede calcular una climatologia global. La tabla se calcula una vez sobre todos
los canonicos, se cachea en Parquet y los trabajadores la leen.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import polars as pl

CLIMATOLOGY_FILENAME = "ctd_clim.parquet"

#: Bordes de los bins de profundidad (m): finos en superficie, gruesos en el fondo.
DEPTH_BIN_EDGES: tuple[float, ...] = tuple(
    [*np.arange(0.0, 50.0, 5.0), *np.arange(50.0, 200.0, 10.0), *np.arange(200.0, 2000.0, 25.0)]
)

#: Minimo de muestras historicas para fiarse de una celda de la climatologia.
MIN_SAMPLES_PER_CELL = 10

_MAD_TO_SIGMA = 1.4826


def depth_bin(depth: np.ndarray) -> np.ndarray:
    """Indice del bin de profundidad de cada nivel (-1 si la profundidad no es utilizable)."""
    edges = np.asarray(DEPTH_BIN_EDGES, dtype=float)
    out = np.searchsorted(edges, np.asarray(depth, dtype=float), side="right") - 1
    out = np.where(np.isfinite(depth), out, -1)
    return out.astype(int)


def _robust_stats(values: np.ndarray) -> tuple[float, float]:
    """(mediana, 1.4826 * MAD) ignorando NaN."""
    v = values[np.isfinite(values)]
    if v.size == 0:
        return float("nan"), float("nan")
    med = float(np.median(v))
    mad = float(np.median(np.abs(v - med)))
    return med, _MAD_TO_SIGMA * mad


VARIABLES: tuple[str, ...] = ("temperatura_c", "salinidad_psu")

#: Orden de respaldo cuando una celda no tiene suficientes muestras historicas.
SCOPE_STATION_BIN_MONTH = "station_bin_month"
SCOPE_STATION_BIN = "station_bin"
SCOPE_RADIAL_BIN_MONTH = "radial_bin_month"
SCOPE_ORDER: tuple[str, ...] = (
    SCOPE_STATION_BIN_MONTH,
    SCOPE_STATION_BIN,
    SCOPE_RADIAL_BIN_MONTH,
)

_CLIM_SCHEMA = {
    "scope": pl.Utf8,
    "key": pl.Utf8,
    "variable": pl.Utf8,
    "median": pl.Float64,
    "spread": pl.Float64,
    "n": pl.Int64,
}


def _cell_key(scope: str, estacion: str, radial: str, dbin: int, month: int) -> str:
    """Clave textual de una celda climatologica, estable entre ejecuciones."""
    if scope == SCOPE_STATION_BIN_MONTH:
        return f"{estacion}|{dbin}|{month}"
    if scope == SCOPE_STATION_BIN:
        return f"{estacion}|{dbin}"
    return f"{radial}|{dbin}|{month}"


def _long_frame(records: list[dict[str, object]]) -> pl.DataFrame:
    if not records:
        return pl.DataFrame(schema=_CLIM_SCHEMA)
    return pl.DataFrame(records, schema=_CLIM_SCHEMA)


def _collect_levels(canonical_paths: list[Path]) -> pl.DataFrame:
    """Une los canonicos en una tabla plana de niveles con bin de profundidad y mes."""
    frames: list[pl.DataFrame] = []
    wanted = ["estacion", "radial_id", "fecha", "profundidad_m", *VARIABLES]
    for path in canonical_paths:
        try:
            df = pl.read_parquet(path)
        except Exception:
            continue
        cols = {c: c for c in wanted if c in df.columns}
        if "profundidad_m" not in cols:
            continue
        sel = df.select(list(cols.values()))
        for missing in (c for c in wanted if c not in cols):
            dtype = pl.Utf8 if missing in ("estacion", "radial_id") else pl.Float64
            if missing == "fecha":
                dtype = pl.Datetime
            sel = sel.with_columns(pl.lit(None, dtype=dtype).alias(missing))
        frames.append(sel.select(wanted))
    if not frames:
        return pl.DataFrame(schema={c: pl.Utf8 for c in wanted})
    out = pl.concat(frames, how="vertical_relaxed")
    month = (
        pl.col("fecha").dt.month().fill_null(0)
        if out.schema.get("fecha") == pl.Datetime
        else pl.lit(0)
    )
    return out.with_columns(
        pl.col("estacion").cast(pl.Utf8, strict=False).fill_null("?").alias("estacion"),
        pl.col("radial_id").cast(pl.Utf8, strict=False).fill_null("?").alias("radial_id"),
        month.cast(pl.Int32).alias("mes"),
        pl.Series("dbin", depth_bin(out["profundidad_m"].to_numpy())).cast(pl.Int32),
    )


def build_climatology(canonical_paths: list[Path]) -> pl.DataFrame:
    """
    Construye la tabla climatologica en formato largo.

    Una fila por (ambito, celda, variable) con mediana, dispersion robusta y numero de
    muestras. Los tres ambitos se calculan siempre; la eleccion entre ellos se hace al
    consultar, segun cuantas muestras tenga cada celda.
    """
    levels = _collect_levels(canonical_paths)
    if levels.is_empty() or "dbin" not in levels.columns:
        return _long_frame([])

    records: list[dict[str, object]] = []
    group_cols = {
        SCOPE_STATION_BIN_MONTH: ["estacion", "dbin", "mes"],
        SCOPE_STATION_BIN: ["estacion", "dbin"],
        SCOPE_RADIAL_BIN_MONTH: ["radial_id", "dbin", "mes"],
    }
    for scope, keys in group_cols.items():
        for var in VARIABLES:
            if var not in levels.columns:
                continue
            for group, sub in levels.group_by(keys, maintain_order=True):
                values = sub[var].to_numpy().astype(float)
                med, spread = _robust_stats(values)
                if not np.isfinite(med):
                    continue
                parts = [str(g) for g in (group if isinstance(group, tuple) else (group,))]
                records.append(
                    {
                        "scope": scope,
                        "key": "|".join(parts),
                        "variable": var,
                        "median": float(med),
                        "spread": float(spread) if np.isfinite(spread) else float("nan"),
                        "n": int(np.isfinite(values).sum()),
                    }
                )
    return _long_frame(records)


def climatology_path(project_root: Path) -> Path:
    """Ruta cacheada de la tabla climatologica."""
    return project_root / "data" / "climatology" / CLIMATOLOGY_FILENAME


def write_climatology(table: pl.DataFrame, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    table.write_parquet(path)
    return path


@dataclass(frozen=True, slots=True)
class ClimatologyLookup:
    """Consulta de la tabla climatologica con cadena de respaldo explicita."""

    cells: dict[tuple[str, str, str], tuple[float, float, int]]
    min_samples: int = MIN_SAMPLES_PER_CELL

    @classmethod
    def from_frame(cls, table: pl.DataFrame, *, min_samples: int = MIN_SAMPLES_PER_CELL) -> "ClimatologyLookup":
        cells: dict[tuple[str, str, str], tuple[float, float, int]] = {}
        if table is not None and not table.is_empty():
            for row in table.iter_rows(named=True):
                cells[(row["scope"], row["key"], row["variable"])] = (
                    float(row["median"]),
                    float(row["spread"]),
                    int(row["n"]),
                )
        return cls(cells=cells, min_samples=int(min_samples))

    @classmethod
    def load(cls, path: Path, *, min_samples: int = MIN_SAMPLES_PER_CELL) -> "ClimatologyLookup":
        try:
            return cls.from_frame(pl.read_parquet(path), min_samples=min_samples)
        except Exception:
            return cls(cells={}, min_samples=int(min_samples))

    def is_empty(self) -> bool:
        return not self.cells

    def resolve(
        self,
        *,
        variable: str,
        estacion: np.ndarray,
        radial_id: np.ndarray,
        dbin: np.ndarray,
        month: np.ndarray,
        fallback_values: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, list[str]]:
        """
        Devuelve (mediana, dispersion, ambito_usado) por fila.

        Cadena de respaldo: estacion+bin+mes -> estacion+bin -> radial+bin+mes ->
        mediana/MAD del propio tramo de profundidad (ambito ``profile``). El ambito usado se
        guarda fila a fila en el audit, para que un revisor sepa con que se comparo el dato.
        """
        n = int(len(dbin))
        med_out = np.full(n, np.nan, dtype=float)
        spread_out = np.full(n, np.nan, dtype=float)
        scopes: list[str] = ["profile"] * n

        for i in range(n):
            est = str(estacion[i])
            rad = str(radial_id[i])
            b = int(dbin[i])
            m = int(month[i])
            for scope in SCOPE_ORDER:
                hit = self.cells.get((scope, _cell_key(scope, est, rad, b, m), variable))
                if hit is None:
                    continue
                med, spread, count = hit
                if count < self.min_samples or not np.isfinite(med):
                    continue
                med_out[i] = med
                spread_out[i] = spread
                scopes[i] = scope
                break

        # Respaldo final: estadistica robusta del propio perfil por bin de profundidad.
        missing = ~np.isfinite(med_out)
        if bool(missing.any()):
            for b in np.unique(dbin[missing]):
                sel = missing & (dbin == b)
                med, spread = _robust_stats(fallback_values[sel])
                med_out[sel] = med
                spread_out[sel] = spread
        return med_out, spread_out, scopes
