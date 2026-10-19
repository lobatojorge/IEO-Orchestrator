from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import polars as pl

from ieo.observability.qc_flags import (
    FLAG_BAD,
    FLAG_GOOD,
    FLAG_MISSING,
    FLAG_NOT_EVALUATED,
    FLAG_SUSPECT,
)


@dataclass(frozen=True, slots=True)
class DatasetHealth:
    """
    Resumen de salud del dataset.

    Explicación práctica
    --------------------
    Esto no es “ML”: es un resumen legible para gestión:
    - cuántos datos entraron
    - cuántos quedaron en limpio
    - cuántos se marcaron como sospechosos
    - si faltan columnas clave
    """

    metrics: dict[str, Any]


def build_health_summary(
    *,
    canonical: pl.DataFrame,
    clean: pl.DataFrame,
    anomalies: pl.DataFrame,
    audit_log: pl.DataFrame,
) -> DatasetHealth:
    n_in = int(canonical.height)
    n_clean = int(clean.height)
    n_anom = int(anomalies.height)
    frac_anom = float(n_anom / n_in) if n_in else 0.0

    required = ["fecha", "estacion", "cast", "profundidad_m", "temperatura_c"]
    missing_required = [c for c in required if c not in canonical.columns]

    # Completitud (simple): % de nulos por columna (top 10)
    null_fracs: dict[str, float] = {}
    for c in canonical.columns:
        try:
            null_fracs[c] = float(canonical.select(pl.col(c).is_null().mean()).item())
        except Exception:
            continue
    top_nulls = sorted(null_fracs.items(), key=lambda kv: -kv[1])[:10]

    metrics: dict[str, Any] = {
        "n_rows_in": n_in,
        "n_rows_clean": n_clean,
        "n_rows_anomalies": n_anom,
        "fraction_anomalies": frac_anom,
        "missing_required_columns": missing_required,
        "top_null_fractions": [{"column": k, "null_fraction": v} for k, v in top_nulls],
        "audit_log_rows": int(audit_log.height),
    }
    metrics.update(summarize_qc_flags(audit_log))
    return DatasetHealth(metrics=metrics)


def summarize_qc_flags(audit_log: pl.DataFrame) -> dict[str, Any]:
    """
    Recuento por flag IOC/UNESCO y motivos, leídos del audit.

    Sin esto, el resumen solo decía "cuántas filas se marcaron". Ahora distingue las cinco
    situaciones de la escala IODE, que no son lo mismo: bueno (1), sin evaluar (2), dudoso (3),
    malo (4) y sin dato (9). Las filas Flag 2 y Flag 3 viajan dentro de `ctd_clean` porque no
    están condenadas, pero tampoco están verificadas, y quien lea el resumen debe poder verlo.
    """
    if audit_log.is_empty() or "qc_flag" not in audit_log.columns:
        return {"qc_flags_available": False}

    counts = {
        int(row["qc_flag"]): int(row["len"])
        for row in audit_log.group_by("qc_flag").len().iter_rows(named=True)
    }
    n = int(audit_log.height)
    out: dict[str, Any] = {
        "qc_flags_available": True,
        "n_flag_1_good": counts.get(FLAG_GOOD, 0),
        "n_flag_2_not_evaluated": counts.get(FLAG_NOT_EVALUATED, 0),
        "n_flag_3_suspect": counts.get(FLAG_SUSPECT, 0),
        "n_flag_4_bad": counts.get(FLAG_BAD, 0),
        "n_flag_9_missing": counts.get(FLAG_MISSING, 0),
        "fraction_flag_4_bad": (counts.get(FLAG_BAD, 0) / n) if n else 0.0,
        "fraction_flag_3_suspect": (counts.get(FLAG_SUSPECT, 0) / n) if n else 0.0,
        "fraction_flag_2_not_evaluated": (counts.get(FLAG_NOT_EVALUATED, 0) / n) if n else 0.0,
    }

    if "qc_reason" in audit_log.columns:
        for key, flag in (("bad_reasons", FLAG_BAD), ("suspect_reasons", FLAG_SUSPECT)):
            grouped = (
                audit_log.filter(pl.col("qc_flag") == flag)
                .group_by("qc_reason")
                .len()
                .sort("len", descending=True)
            )
            out[key] = [
                {"reason": r["qc_reason"], "n": int(r["len"])}
                for r in grouped.iter_rows(named=True)
            ]
    if "threshold" in audit_log.columns:
        thr = audit_log["threshold"].drop_nulls()
        out["threshold"] = float(thr[0]) if thr.len() else None
        out["threshold_source"] = "expert_labels" if thr.len() else "uncalibrated"
    return out

