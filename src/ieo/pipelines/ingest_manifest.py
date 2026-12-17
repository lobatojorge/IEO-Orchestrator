"""
Identificador canónico (``cast_id``), deduplicación por campaña y manifiesto de auditoría
(Fase 2 — Tarea 2).

Mantiene ``data/raw/`` completamente inmutable: no mueve ni renombra ningún fichero físico.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from ieo.catalog.radials import (
    RADIAL_ID_CORUNA,
    RADIAL_ID_CUDILLERO,
    RADIAL_ID_GIJON,
    RADIAL_ID_SANTANDER,
    RADIAL_ID_VIGO,
)
from ieo.io_handlers.cnv_header import parse_cnv_filename_meta

_RADIAL_ID_TO_CODE: dict[str, str] = {
    RADIAL_ID_CUDILLERO: "C",
    RADIAL_ID_GIJON: "G",
    RADIAL_ID_SANTANDER: "S",
    RADIAL_ID_VIGO: "V",
    RADIAL_ID_CORUNA: "CO",
}

_EXPLICIT_RADCAN_RE = re.compile(
    r"R(?:AD)?CAN[\s_-]*(?P<yyyy>19\d{2}|20\d{2})(?P<mm>0[1-9]|1[0-2])",
    re.IGNORECASE,
)


def _normalize_explicit_campaign_id(raw_val: str | None) -> str:
    """Normaliza un código ``RADCANYYYYMM`` explícito en mayúsculas si está presente."""
    if not raw_val:
        return ""
    s = str(raw_val).strip()
    if not s:
        return ""
    m = _EXPLICIT_RADCAN_RE.search(s)
    if m:
        return f"RADCAN{m.group('yyyy')}{m.group('mm')}"
    return s.upper()


def _derive_base_radcan_id(rec: dict[str, Any]) -> str:
    """
    Deriva determinísticamente ``RADCAN{YYYY}{MM}`` desde ``start_time_iso`` (o como respaldo
    desde el prefijo ``YYYYMM`` de ``canonical_cast_id``), garantizando un valor nunca vacío.
    """
    iso = str(rec.get("start_time_iso") or "").strip()
    if len(iso) >= 7 and iso[:4].isdigit() and iso[5:7].isdigit():
        return f"RADCAN{iso[:4]}{iso[5:7]}"
    cid = str(rec.get("canonical_cast_id") or "").strip()
    if len(cid) >= 10 and cid.lower().startswith("rcan") and cid[4:10].isdigit():
        return f"RADCAN{cid[4:10]}"
    year = rec.get("year")
    month = rec.get("month")
    yyyy = f"{int(year):04d}" if year is not None else "0000"
    mm = f"{int(month):02d}" if month is not None else "00"
    return f"RADCAN{yyyy}{mm}"


def build_canonical_cast_id(
    *,
    year: int | None,
    month: int | None,
    radial_code: str = "C",
    station: int | str | None = None,
    cast_num: int = 1,
) -> str:
    """Construye el identificador normalizado ``rcanYYYYMMstC<N>cast<XXX>``."""
    yyyy = f"{int(year):04d}" if year is not None else "0000"
    mm = f"{int(month):02d}" if month is not None else "00"
    rad = (radial_code or "C").strip().upper()
    st_str = str(station).strip() if station is not None and str(station).strip() else "0"
    return f"rcan{yyyy}{mm}st{rad}{st_str}cast{int(cast_num):03d}"


def _estimate_vertical_step_dbar(pressures: np.ndarray) -> float | None:
    vals = pressures[np.isfinite(pressures)]
    if vals.size < 2:
        return None
    diffs = np.diff(np.sort(vals))
    pos = diffs[diffs > 1e-6]
    if pos.size == 0:
        return None
    return round(float(np.median(pos)), 3)


def _coerce_datetime(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val))
    except ValueError:
        return None


def _radial_code_from_value(radial_id: str | None, meta_code: str | None) -> str:
    if radial_id:
        rid = str(radial_id).strip().lower()
        if rid in _RADIAL_ID_TO_CODE:
            return _RADIAL_ID_TO_CODE[rid]
    if meta_code:
        return meta_code.strip().upper()
    return "C"


def assign_canonical_cast_ids_and_deduplicate(
    df: pl.DataFrame,
    *,
    manifest_csv_path: Path | None = None,
    dedup_window_days: int = 7,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """
    Genera ``cast_id`` canónico (``rcanYYYYMMstC<N>cast<XXX>``), deduplica por
    ``(station, campaign_id)`` (o ventana ``<= dedup_window_days`` días en pre-2018 sin
    ``RADCAN``) conservando el perfil con mayor ``max_pressure_dbar``, y opcionalmente
    exporta ``ingest_manifest.csv``.

    Devuelve ``(df_deduplicado, manifest_df)``.
    """
    if df.is_empty():
        empty_manifest = pl.DataFrame(
            schema={
                "raw_path": pl.Utf8,
                "canonical_cast_id": pl.Utf8,
                "campaign_id": pl.Utf8,
                "radial_id": pl.Utf8,
                "station": pl.Utf8,
                "start_time_iso": pl.Utf8,
                "max_pressure_dbar": pl.Float64,
                "vertical_step_dbar": pl.Float64,
                "kept_after_dedup": pl.Boolean,
            }
        )
        if manifest_csv_path is not None:
            manifest_csv_path.parent.mkdir(parents=True, exist_ok=True)
            empty_manifest.write_csv(manifest_csv_path)
        out_df = df.with_columns(
            [
                pl.lit(None, dtype=pl.Utf8).alias("cast_id"),
                pl.lit(None, dtype=pl.Utf8).alias("campaign_id"),
            ]
        )
        return out_df, empty_manifest

    cols = set(df.columns)
    source_col = "source_file" if "source_file" in cols else "cast"
    p_col = "pressure_dbar" if "pressure_dbar" in cols else "profundidad_m"

    records: list[dict[str, Any]] = []
    for (raw_path,), part in df.group_by([source_col], maintain_order=True):
        raw_str = str(raw_path)
        meta = parse_cnv_filename_meta(Path(raw_str).name)

        dt_val: datetime | None = None
        if "fecha" in cols:
            non_null_dt = part["fecha"].drop_nulls()
            if len(non_null_dt) > 0:
                dt_val = _coerce_datetime(non_null_dt.min())

        year = dt_val.year if dt_val is not None else (meta.year if meta else None)
        month = dt_val.month if dt_val is not None else (meta.month if meta else None)

        station_val: str = ""
        if "estacion" in cols:
            non_null_st = part["estacion"].drop_nulls()
            if len(non_null_st) > 0:
                station_val = str(non_null_st[0]).strip()
        if not station_val and meta is not None and meta.station is not None:
            station_val = str(meta.station)

        radial_id_val: str = ""
        if "radial_id" in cols:
            non_null_rad = part["radial_id"].drop_nulls()
            if len(non_null_rad) > 0:
                radial_id_val = str(non_null_rad[0]).strip()

        radial_code = _radial_code_from_value(radial_id_val or None, meta.radial_code if meta else None)

        p_arr = part[p_col].cast(pl.Float64, strict=False).to_numpy()
        finite_p = p_arr[np.isfinite(p_arr)]
        max_p = float(np.max(finite_p)) if finite_p.size > 0 else float("nan")
        v_step = _estimate_vertical_step_dbar(p_arr)

        explicit_campaign_id = ""
        if "campaign_id" in cols:
            non_null_camp = part["campaign_id"].drop_nulls()
            for c_val in non_null_camp.to_list():
                norm_c = _normalize_explicit_campaign_id(str(c_val))
                if norm_c:
                    explicit_campaign_id = norm_c
                    break
        if not explicit_campaign_id and "cruise" in cols:
            non_null_cruise = part["cruise"].drop_nulls()
            for cr_val in non_null_cruise.to_list():
                m_cr = _EXPLICIT_RADCAN_RE.search(str(cr_val))
                if m_cr:
                    explicit_campaign_id = f"RADCAN{m_cr.group('yyyy')}{m_cr.group('mm')}"
                    break
        if not explicit_campaign_id and meta is not None and meta.era == "2018+_rcan":
            y_rcan = meta.year or year
            m_rcan = meta.month or month
            if y_rcan and m_rcan:
                explicit_campaign_id = f"RADCAN{int(y_rcan):04d}{int(m_rcan):02d}"

        records.append(
            {
                "raw_path": raw_str,
                "year": year,
                "month": month,
                "radial_id": radial_id_val,
                "radial_code": radial_code,
                "station": station_val,
                "dt": dt_val,
                "start_time_iso": dt_val.isoformat() if dt_val is not None else "",
                "explicit_campaign_id": explicit_campaign_id,
                "campaign_id": explicit_campaign_id,
                "explicit_cast": meta.cast if meta is not None else None,
                "max_pressure_dbar": max_p if np.isfinite(max_p) else None,
                "vertical_step_dbar": v_step,
            }
        )

    # Orden determinista para asignar cast001, cast002... en pre-2018 sin número de lance.
    records.sort(
        key=lambda r: (
            r["station"],
            r["dt"] or datetime.min,
            r["raw_path"],
        )
    )
    seq_counters: dict[tuple[int | None, int | None, str, str], int] = {}
    for rec in records:
        if rec["explicit_cast"] is not None:
            cast_num = int(rec["explicit_cast"])
        else:
            key = (rec["year"], rec["month"], rec["radial_code"], rec["station"])
            seq_counters[key] = seq_counters.get(key, 0) + 1
            cast_num = seq_counters[key]
        rec["canonical_cast_id"] = build_canonical_cast_id(
            year=rec["year"],
            month=rec["month"],
            radial_code=rec["radial_code"],
            station=rec["station"] or None,
            cast_num=cast_num,
        )
        rec["kept_after_dedup"] = False

    # Deduplicación:
    # 1) Con campaign_id explícito (RADCAN) -> agrupar por (station, explicit_campaign_id).
    by_campaign: dict[tuple[str, str], list[dict[str, Any]]] = {}
    pre2018_by_station: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec["explicit_campaign_id"]:
            by_campaign.setdefault((rec["station"], rec["explicit_campaign_id"]), []).append(rec)
        else:
            pre2018_by_station.setdefault(rec["station"], []).append(rec)

    def _pick_deepest(group: list[dict[str, Any]]) -> dict[str, Any]:
        best = max(
            group,
            key=lambda r: (
                r["max_pressure_dbar"] if r["max_pressure_dbar"] is not None else -1.0,
                r["start_time_iso"],
                r["raw_path"],
            ),
        )
        best["kept_after_dedup"] = True
        return best

    for group in by_campaign.values():
        _pick_deepest(group)

    # 2) Pre-2018 sin campaign_id explícito -> clustering por ventana <= dedup_window_days por estación.
    #    Después se asigna RADCAN{YYYY}{MM} determinístico por cluster, desambiguando con sufijo
    #    cronológico (_01, _02...) si dos campañas distintas (> 7 días) caen en el mismo YYYYMM.
    window = timedelta(days=dedup_window_days)
    for st_recs in pre2018_by_station.values():
        st_recs.sort(key=lambda r: (r["dt"] or datetime.min, r["raw_path"]))
        clusters: list[list[dict[str, Any]]] = []
        for rec in st_recs:
            if not clusters or rec["dt"] is None or clusters[-1][-1]["dt"] is None:
                clusters.append([rec])
                continue
            if (rec["dt"] - clusters[-1][-1]["dt"]) <= window:
                clusters[-1].append(rec)
            else:
                clusters.append([rec])

        cluster_info: list[tuple[list[dict[str, Any]], dict[str, Any], str]] = []
        base_counts: dict[str, int] = {}
        for cluster in clusters:
            best_rec = _pick_deepest(cluster)
            base_cid = _derive_base_radcan_id(best_rec)
            base_counts[base_cid] = base_counts.get(base_cid, 0) + 1
            cluster_info.append((cluster, best_rec, base_cid))

        # También desambiguar si ya existía una campaña explícita con ese mismo RADCANYYYYMM en la estación
        explicit_in_station = {
            cid for (st_key, cid) in by_campaign if st_key == (st_recs[0]["station"] if st_recs else "")
        }
        seq_in_base: dict[str, int] = {}
        for cluster, _best_rec, base_cid in cluster_info:
            if base_counts[base_cid] > 1 or base_cid in explicit_in_station:
                seq_in_base[base_cid] = seq_in_base.get(base_cid, 0) + 1
                derived_cid = f"{base_cid}_{seq_in_base[base_cid]:02d}"
            else:
                derived_cid = base_cid
            for rec in cluster:
                rec["campaign_id"] = derived_cid

    # Invariante estricto: ninguna fila queda con campaign_id nulo o vacío.
    for rec in records:
        if not rec.get("campaign_id"):
            rec["campaign_id"] = _derive_base_radcan_id(rec)

    manifest_rows = [
        {
            "raw_path": r["raw_path"],
            "canonical_cast_id": r["canonical_cast_id"],
            "campaign_id": r["campaign_id"],
            "radial_id": r["radial_id"],
            "station": r["station"],
            "start_time_iso": r["start_time_iso"],
            "max_pressure_dbar": r["max_pressure_dbar"],
            "vertical_step_dbar": r["vertical_step_dbar"],
            "kept_after_dedup": r["kept_after_dedup"],
        }
        for r in records
    ]
    manifest_df = pl.DataFrame(
        manifest_rows,
        schema={
            "raw_path": pl.Utf8,
            "canonical_cast_id": pl.Utf8,
            "campaign_id": pl.Utf8,
            "radial_id": pl.Utf8,
            "station": pl.Utf8,
            "start_time_iso": pl.Utf8,
            "max_pressure_dbar": pl.Float64,
            "vertical_step_dbar": pl.Float64,
            "kept_after_dedup": pl.Boolean,
        },
    )

    if manifest_csv_path is not None:
        manifest_csv_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_df.write_csv(manifest_csv_path)

    kept_map = manifest_df.filter(pl.col("kept_after_dedup")).select(
        [
            pl.col("raw_path").alias(source_col),
            pl.col("canonical_cast_id").alias("cast_id"),
            pl.col("campaign_id"),
        ]
    )
    drop_existing = [c for c in ("cast_id", "campaign_id") if c in df.columns]
    out_df = df.drop(drop_existing) if drop_existing else df
    out_df = out_df.join(kept_map, on=source_col, how="inner")

    return out_df, manifest_df
