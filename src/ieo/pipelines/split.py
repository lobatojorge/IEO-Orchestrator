"""
Particion cronologica por campanas - evita el data leakage entre climatologia/IF y evaluacion.

Idea
----
La climatologia (Capa 2) y el Isolation Forest (Capa 3) solo deben aprender de las campanas
**mas antiguas**. Las mas recientes quedan reservadas para evaluar. Una campana es un mes
(``YYYY-MM``) y nunca se parte: todos los lances de una campana van al mismo lado.
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl

UNDATED_CAMPAIGN = "undated"


def _median_fecha(path: Path) -> datetime | None:
    """Fecha mediana (columna ``fecha``) de un canonico, o None si no es utilizable."""
    try:
        fechas = pl.read_parquet(path, columns=["fecha"])["fecha"]
    except Exception:
        return None
    if fechas.dtype == pl.Utf8:
        fechas = fechas.str.to_datetime(strict=False)
    if fechas.dtype not in (pl.Datetime, pl.Date):
        return None
    vals = fechas.drop_nulls().sort()
    if vals.is_empty():
        return None
    mid = vals[vals.len() // 2]
    return datetime(mid.year, mid.month, mid.day)


def campaign_of(path: Path) -> str:
    """Campana mensual ``YYYY-MM`` del lance, o ``undated`` si no tiene fecha."""
    fecha = _median_fecha(path)
    return UNDATED_CAMPAIGN if fecha is None else f"{fecha.year:04d}-{fecha.month:02d}"


def _n_train_campaigns(n_campaigns: int, train_fraction: float) -> int:
    """Campanas de train: el redondeo de la fraccion, dejando siempre >= 1 a cada lado."""
    n = int(math.floor(train_fraction * n_campaigns + 0.5))
    return max(1, min(n_campaigns - 1, n))


def split_canonical_paths_chronological(
    canonical_paths: list[Path],
    train_fraction: float = 0.8,
) -> tuple[list[Path], list[Path], dict[str, Any]]:
    """
    Reparte los canonicos en ``(train_paths, test_paths, meta)`` por campana mensual.

    - Las campanas se ordenan cronologicamente; la fraccion ``train_fraction`` mas antigua va a
      train y el resto a test. Nunca se parte una campana ni un lance (un Parquet = un lance).
    - Con una unica campana todo es train y ``meta["warnings"]`` lo avisa.
    - Los lances sin fecha utilizable no se pueden situar en el tiempo: van a train (lado
      conservador para la evaluacion) y se cuentan en ``meta["n_undated"]``.
    """
    if not 0.0 < train_fraction < 1.0:
        raise ValueError(f"train_fraction debe estar en (0, 1): {train_fraction}")

    by_campaign: dict[str, list[Path]] = {}
    for path in canonical_paths:
        by_campaign.setdefault(campaign_of(path), []).append(path)

    undated = by_campaign.pop(UNDATED_CAMPAIGN, [])
    campaigns = sorted(by_campaign)
    warnings: list[str] = []

    if len(campaigns) <= 1:
        train_campaigns, test_campaigns = campaigns, []
        if campaigns:
            warnings.append(
                "Una sola campana: no hay particion train/test; todo se usa como train."
            )
    else:
        n_train = _n_train_campaigns(len(campaigns), train_fraction)
        train_campaigns, test_campaigns = campaigns[:n_train], campaigns[n_train:]

    if undated:
        warnings.append(f"{len(undated)} lance(s) sin fecha utilizable asignados a train.")

    train_paths = [p for c in train_campaigns for p in sorted(by_campaign[c])] + sorted(undated)
    test_paths = [p for c in test_campaigns for p in sorted(by_campaign[c])]

    meta: dict[str, Any] = {
        "train_fraction": float(train_fraction),
        "campaigns": campaigns,
        "train_campaigns": train_campaigns,
        "test_campaigns": test_campaigns,
        "n_train_paths": len(train_paths),
        "n_test_paths": len(test_paths),
        "n_undated": len(undated),
        "warnings": warnings,
    }
    return train_paths, test_paths, meta
