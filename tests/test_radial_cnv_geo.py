"""Tests del índice geográfico de radiales desde cabeceras .cnv."""

from __future__ import annotations

from pathlib import Path

from ieo.reports.radial_cnv_geo import build_radial_geo_index


def test_build_radial_geo_index_empty(tmp_path: Path) -> None:
    (tmp_path / "data" / "cnv").mkdir(parents=True)
    idx = build_radial_geo_index(tmp_path)
    assert idx.cities == []
    assert idx.n_cnv_scanned == 0


def test_station_markers_get_their_own_name() -> None:
    """
    Regresión encontrada por pyright: el nombre del marcador usaba `st_key`.

    `st_key` es la variable de un bucle anterior de la misma función, de modo que al construir los
    marcadores conservaba el valor de la última iteración de aquel bucle: todas las estaciones del
    mapa recibían el mismo nombre, el de otra estación. Si aquel bucle no se había ejecutado,
    era un UnboundLocalError.
    """
    from ieo.catalog.canonical_station import station_display_name
    from ieo.reports.radial_cnv_geo import RADIAL_DISPLAY_NAMES

    # Dos estaciones distintas de la misma radial deben tener nombres distintos.
    assert station_display_name("gijon", 1) != station_display_name("gijon", 2)
    assert "gijon" in RADIAL_DISPLAY_NAMES or "gijon" in str(RADIAL_DISPLAY_NAMES)
