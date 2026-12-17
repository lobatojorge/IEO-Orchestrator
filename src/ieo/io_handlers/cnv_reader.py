"""
Lector de ficheros SeaBird .cnv → LazyFrame normalizado.

Formato típico IEO (SBE 19/25, SeaSoft)
--------------------------------------
- Metadatos con ``*`` y ``**`` (estación, posición, etc.).
- Variables: ``# name N = prSM: ...``, ``t090C``, ``c0S/m``, ``sal00``, …
- ``# start_time = Jul 17 2001 11:54:25`` (a menudo **sin** columna ``timeJ`` en datos).
- Datos tras ``*END*``, columnas separadas por espacios.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
from pathlib import Path

import polars as pl

from ieo.io_handlers.base import ReadResult
from ieo.io_handlers.cnv_header import (
    CNV_NAME_LINE_RE,
    CNV_START_TIME_RE,
    _start_time_iso_from_match,
    parse_cnv_start_time_iso_from_path,
    parse_cnv_station_number_from_path,
    parse_station_from_filename,
    parse_station_from_folder_name,
    reconcile_start_time_year,
)
from ieo.io_handlers.cnv_radial import classify_cnv_radial, read_cnv_radial_hints

CNV_BAD_FLAG_RE = re.compile(
    r"^#\s*bad_flag\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
    re.IGNORECASE,
)

# Columnas candidatas para localizar el máximo de presión y recortar al downcast.
_DOWNCAST_COL_CANDIDATES: tuple[str, ...] = (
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
    "prse",
    "profundidad_m",
    "profundidad",
    "depth",
    "depsm",
    "deps",
    "dep_sm",
    "dep",
)


def _parse_cnv_header(lines: list[str]) -> tuple[list[str], str | None, int, float | None]:
    col_names: list[str] = []
    start_time_iso: str | None = None
    data_start_line = 0
    bad_flag: float | None = None

    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.upper() == "*END*":
            data_start_line = i + 1
            break

        m_name = CNV_NAME_LINE_RE.match(stripped)
        if m_name:
            col_names.append(m_name.group(1).strip().lower())
            continue

        m_time = CNV_START_TIME_RE.search(stripped)
        if m_time and start_time_iso is None:
            start_time_iso = _start_time_iso_from_match(m_time)
            continue

        m_bf = CNV_BAD_FLAG_RE.match(stripped)
        if m_bf and bad_flag is None:
            with contextlib.suppress(ValueError):
                bad_flag = float(m_bf.group(1))

    return col_names, start_time_iso, data_start_line, bad_flag


def _is_bad_flag(val: float, bad_flag: float | None) -> bool:
    if bad_flag is None or not math.isfinite(val):
        return False
    return math.isclose(val, bad_flag, rel_tol=1e-5, abs_tol=1e-30)


def _trim_to_downcast(rows: list[list[float]], col_names: list[str]) -> list[list[float]]:
    """Recorta las filas al downcast (hasta el índice del primer máximo de presión/profundidad)."""
    if len(rows) <= 1:
        return rows
    p_idx: int | None = None
    for cand in _DOWNCAST_COL_CANDIDATES:
        if cand in col_names:
            p_idx = col_names.index(cand)
            break
    if p_idx is None:
        return rows

    max_val: float | None = None
    max_row_idx: int | None = None
    for idx, row in enumerate(rows):
        pv = row[p_idx]
        if not math.isfinite(pv):
            continue
        if max_val is None or pv > max_val:
            max_val = pv
            max_row_idx = idx
    if max_row_idx is None:
        return rows
    return rows[: max_row_idx + 1]


class CnvReader:
    """Lector de ficheros SeaBird .cnv."""

    def read(self, source: Path, *, staging_dir: Path) -> ReadResult:
        staging_dir.mkdir(parents=True, exist_ok=True)

        raw_text = source.read_text(encoding="latin-1", errors="replace")
        all_lines = raw_text.splitlines()

        col_names, start_time_iso, data_start_line, bad_flag = _parse_cnv_header(all_lines)
        if start_time_iso is None:
            start_time_iso = parse_cnv_start_time_iso_from_path(source)

        start_time_iso = reconcile_start_time_year(start_time_iso, source)

        if not col_names:
            raise ValueError(
                f"No se encontraron columnas en la cabecera de {source.name}. "
                "¿Es un fichero .cnv de SeaBird válido?"
            )

        data_lines = all_lines[data_start_line:]
        if not data_lines:
            raise ValueError(f"No se encontraron datos tras la cabecera de {source.name}.")

        rows: list[list[float]] = []
        for raw_line in data_lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("*"):
                continue
            try:
                values = [
                    float("nan") if _is_bad_flag(fv, bad_flag) else fv
                    for fv in (float(v) for v in stripped.split())
                ]
            except ValueError:
                continue
            while len(values) < len(col_names):
                values.append(float("nan"))
            rows.append(values[:len(col_names)])

        if not rows:
            raise ValueError(f"El fichero {source.name} no contiene filas de datos válidas.")

        rows = _trim_to_downcast(rows, col_names)

        df = pl.DataFrame(
            {name: [row[i] for row in rows] for i, name in enumerate(col_names)},
            schema=dict.fromkeys(col_names, pl.Float64),
        )

        lf = df.lazy()

        schema_cols = lf.collect_schema().names()
        if "fecha" not in schema_cols and start_time_iso is not None:
            ts = pl.lit(start_time_iso).str.to_datetime("%Y-%m-%dT%H:%M:%S", strict=False)
            lf = lf.with_columns(ts.alias("fecha"))

        st_num = parse_cnv_station_number_from_path(source)
        if st_num is None:
            st_num = parse_station_from_folder_name(source)
        if st_num is None:
            st_num = parse_station_from_filename(source)

        if st_num is not None and "estacion" not in schema_cols:
            lf = lf.with_columns(pl.lit(st_num).cast(pl.Int32).alias("estacion"))

        if "cast" not in schema_cols and "acronimo" not in lf.collect_schema().names():
            lf = lf.with_columns(pl.lit(source.stem).alias("cast"))

        rid = classify_cnv_radial(source)
        lf = lf.with_columns(pl.lit(rid).cast(pl.Utf8).alias("radial_id"))

        from ieo.catalog.canonical_station import resolve_canonical_station
        from ieo.catalog.radials import reference_coords_for_radial

        hints = read_cnv_radial_hints(source)
        ref_lat, ref_lon = reference_coords_for_radial(rid)
        lat_deg = float(hints.lat_deg) if hints.lat_deg is not None else float(ref_lat)
        lon_deg = float(hints.lon_deg) if hints.lon_deg is not None else float(ref_lon)
        lf = lf.with_columns(
            pl.lit(lat_deg).cast(pl.Float64).alias("lat_deg"),
            pl.lit(lon_deg).cast(pl.Float64).alias("lon_deg"),
        )

        st_folder = parse_station_from_folder_name(source)
        canon = resolve_canonical_station(
            rid or "",
            cast=source.stem,
            source_file=source.name,
            station_sbe=st_num,
            station_folder=st_folder,
            cruise=hints.cruise,
        )
        if canon is not None:
            lf = lf.with_columns(pl.lit(int(canon)).cast(pl.Int32).alias("estacion_canonica"))

        handoff = {
            "source": source.name,
            "columns": lf.collect_schema().names(),
            "reader": "CnvReader",
            "start_time_iso": start_time_iso,
            "cnv_columns_raw": col_names,
            "station_from_header": st_num,
            "lat_deg": lat_deg,
            "lon_deg": lon_deg,
        }
        notes = [
            "Ingesta fichero SeaBird .cnv (handoff para pasos posteriores).",
            "IEO_HANDOFF_JSON:" + json.dumps(handoff, ensure_ascii=False),
        ]
        return ReadResult(lazyframe=lf, source=source, notes=notes)
