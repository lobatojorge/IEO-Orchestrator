"""
Armonización vertical post-contrato a malla común de 2 dbar (Fase 2).

Se ejecuta aguas abajo de ``radial_contract.py`` sin modificarlo:
- Agrega perfiles de 1 dbar (o paso nativo) a la malla común ``2, 4, 6... dbar``
  mediante promediado (nunca interpolando 2 dbar → 1 dbar).
- Excluye del promedio los niveles con ``qf_contract ∈ {4, 9}``.
- Propaga la peor bandera QARTOD al nivel agregado (severidad: ``4 > 3 > 9 > 2 > 1``).
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import polars as pl

# Orden de severidad QARTOD para propagación al nivel agregado de 2 dbar.
_QARTOD_SEVERITY: dict[int, int] = {
    1: 1,  # PASS
    2: 2,  # NOT_EVALUATED
    9: 3,  # MISSING
    3: 4,  # SUSPECT
    4: 5,  # FAIL
}
_SEVERITY_TO_QARTOD: dict[int, int] = {v: k for k, v in _QARTOD_SEVERITY.items()}


def _worst_qartod_flag(flags: Sequence[int | None]) -> int:
    worst_sev = 0
    for f in flags:
        if f is None:
            continue
        sev = _QARTOD_SEVERITY.get(int(f), 0)
        if sev > worst_sev:
            worst_sev = sev
    return _SEVERITY_TO_QARTOD.get(worst_sev, 9)


def _bin_pressure_2dbar(p: float | None, step_dbar: float = 2.0) -> float | None:
    if p is None or not math.isfinite(p):
        return None
    if p <= 0.0:
        return None
    binned = math.floor((p + step_dbar / 2.0) / step_dbar) * step_dbar
    return float(max(step_dbar, binned))


def regrid_to_2dbar(
    df: pl.DataFrame,
    *,
    step_dbar: float = 2.0,
    group_cols: Sequence[str] | None = None,
) -> pl.DataFrame:
    """
    Agrega un DataFrame CTD post-contrato a la malla común de ``step_dbar`` (por defecto 2 dbar:
    ``2, 4, 6, ...``).

    Reglas:
    - Excluye del promedio de ``temperatura_c``, ``salinidad_psu`` y ``profundidad_m`` las filas
      con ``qf_contract ∈ {4, 9}``.
    - Propaga la peor bandera QARTOD (``4 > 3 > 9 > 2 > 1``) para ``qf_contract`` y cualquier
      otra columna ``qf_*`` presente.
    """
    if df.is_empty():
        return df.clone()

    cols = list(df.columns)
    if "pressure_dbar" not in cols:
        raise ValueError("regrid_to_2dbar requiere la columna 'pressure_dbar'.")

    if group_cols is None:
        candidates = [c for c in ("cast_id", "source_file", "estacion", "fecha", "radial_id") if c in cols]
        if "cast_id" in candidates:
            eff_group_cols = ["cast_id"]
        elif "source_file" in candidates:
            eff_group_cols = ["source_file"]
        else:
            eff_group_cols = candidates[:2] or []
    else:
        eff_group_cols = [c for c in group_cols if c in cols]

    qf_cols = [c for c in cols if c.startswith("qf_")]
    value_cols = [c for c in ("temperatura_c", "salinidad_psu", "profundidad_m") if c in cols]
    meta_cols = [
        c
        for c in ("cast_id", "source_file", "campaign_id", "radial_id", "estacion", "cast", "fecha", "lat_deg", "lon_deg")
        if c in cols and c not in eff_group_cols
    ]

    p_bins = [
        _bin_pressure_2dbar(v, step_dbar=step_dbar)
        for v in df["pressure_dbar"].cast(pl.Float64, strict=False).to_list()
    ]
    work = df.with_columns(pl.Series("_p_bin_2dbar", p_bins, dtype=pl.Float64)).filter(
        pl.col("_p_bin_2dbar").is_not_null()
    )
    if work.is_empty():
        return df.head(0)

    has_qf_contract = "qf_contract" in cols
    valid_mask = (
        ~pl.col("qf_contract").is_in([4, 9]) & pl.col("qf_contract").is_not_null()
        if has_qf_contract
        else pl.lit(True)
    )

    agg_exprs: list[pl.Expr] = []
    for mc in meta_cols:
        agg_exprs.append(pl.col(mc).drop_nulls().first().alias(mc))

    for vc in value_cols:
        agg_exprs.append(
            pl.when(valid_mask)
            .then(pl.col(vc).cast(pl.Float64, strict=False))
            .otherwise(None)
            .mean()
            .alias(vc)
        )

    for qc in qf_cols:
        q_col = pl.col(qc).cast(pl.Int8, strict=False)
        sev_expr = (
            pl.when(q_col == 4)
            .then(5)
            .when(q_col == 3)
            .then(4)
            .when(q_col == 9)
            .then(3)
            .when(q_col == 2)
            .then(2)
            .when(q_col == 1)
            .then(1)
            .otherwise(0)
            .max()
        )
        worst_expr = (
            pl.when(sev_expr == 5)
            .then(4)
            .when(sev_expr == 4)
            .then(3)
            .when(sev_expr == 3)
            .then(9)
            .when(sev_expr == 2)
            .then(2)
            .when(sev_expr == 1)
            .then(1)
            .otherwise(9)
            .cast(pl.Int8)
            .alias(qc)
        )
        agg_exprs.append(worst_expr)

    agg_exprs.append(pl.len().cast(pl.Int32).alias("n_samples_in_bin"))

    by_cols = [*eff_group_cols, "_p_bin_2dbar"]
    out = (
        work.group_by(by_cols, maintain_order=True)
        .agg(agg_exprs)
        .rename({"_p_bin_2dbar": "pressure_dbar"})
        .sort([*eff_group_cols, "pressure_dbar"])
    )
    return out
