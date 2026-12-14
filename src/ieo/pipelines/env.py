"""
Variables de entorno del alcance del pipeline (misma cadena de validación para todas las radiales).

- Por defecto no se define alcance: entran **todas** las radiales clasificables.
- ``IEO_PIPELINE_RADIAL=<id>`` acota a una radial concreta (mismo control previo, Parquet, contrato e IF).
"""

from __future__ import annotations

import os
from typing import Final

from ieo.catalog.radials import RADIAL_STATION_CODES

PIPELINE_RADIAL_ENV: Final[str] = "IEO_PIPELINE_RADIAL"

ALLOWED_PIPELINE_RADIAL_IDS: Final[frozenset[str]] = frozenset(RADIAL_STATION_CODES.keys())


def allowed_pipeline_radials_csv() -> str:
    return ", ".join(sorted(ALLOWED_PIPELINE_RADIAL_IDS))


def resolve_pipeline_scope() -> tuple[str | None, list[str], str | None]:
    """
    Devuelve ``(radial_id | None, avisos, error)``.

    - ``radial_id`` ``None`` → procesar todas las radiales detectadas.
    - ``error`` no vacío → valor ilegal en ``IEO_PIPELINE_RADIAL``; el caller debe abortar la ejecución.
    """
    raw = os.environ.get(PIPELINE_RADIAL_ENV, "").strip().lower()
    if not raw:
        return None, [], None
    if raw not in ALLOWED_PIPELINE_RADIAL_IDS:
        return (
            None,
            [],
            f"{PIPELINE_RADIAL_ENV}={raw!r} no es un id válido. Use uno de: {allowed_pipeline_radials_csv()}.",
        )
    return raw, [], None


def is_scoped_pipeline(filtro_radial: str) -> bool:
    """True si la corrida no es «todas las radiales»."""
    return filtro_radial != "todas"
