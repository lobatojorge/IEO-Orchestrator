"""Tabla climatológica por profundidad — insumo de la Capa 2."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import polars as pl

from ieo.pipelines.climatology import (
    MIN_SAMPLES_PER_CELL,
    SCOPE_RADIAL_BIN_MONTH,
    SCOPE_STATION_BIN,
    SCOPE_STATION_BIN_MONTH,
    SCOPE_STATION_BIN_QUARTER,
    ClimatologyLookup,
    build_climatology,
    depth_bin,
)


def test_depth_bins_are_finer_near_the_surface() -> None:
    bins = depth_bin(np.array([0.0, 4.9, 5.1, 52.0, 59.0, 210.0]))
    assert bins[0] == bins[1], "0 y 4.9 m caen en el mismo bin de 5 m"
    assert bins[2] > bins[1]
    assert bins[3] == bins[4], "52 y 59 m caen en el mismo bin de 10 m"
    assert bins[5] > bins[4]


def test_unusable_depth_gets_no_bin() -> None:
    assert depth_bin(np.array([np.nan]))[0] == -1


def _profile_parquet(path: Path, *, estacion: str, n: int = 30) -> Path:
    rng = np.random.default_rng(3)
    z = np.linspace(0.0, 60.0, n)
    pl.DataFrame(
        {
            "estacion": [estacion] * n,
            "radial_id": ["gijon"] * n,
            "fecha": [datetime(2020, 6, 15)] * n,
            "profundidad_m": z,
            "temperatura_c": 15.0 - 0.1 * z + rng.normal(0, 0.05, n),
            "salinidad_psu": 35.5 + 0.004 * z + rng.normal(0, 0.01, n),
        }
    ).write_parquet(path)
    return path


def test_build_climatology_covers_the_four_scopes(tmp_path: Path) -> None:
    paths = [
        _profile_parquet(tmp_path / f"p{i}.ctd_canonical.parquet", estacion="2")
        for i in range(3)
    ]
    table = build_climatology(paths)
    assert not table.is_empty()
    assert set(table["scope"].to_list()) == {
        SCOPE_STATION_BIN_MONTH,
        SCOPE_STATION_BIN_QUARTER,
        SCOPE_STATION_BIN,
        SCOPE_RADIAL_BIN_MONTH,
    }
    assert set(table["variable"].to_list()) == {"temperatura_c", "salinidad_psu"}
    assert (table["spread"].drop_nans() >= 0.0).all()


def test_build_climatology_on_nothing_is_empty() -> None:
    assert build_climatology([]).is_empty()


def _table(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(
        rows,
        schema={
            "scope": pl.Utf8,
            "key": pl.Utf8,
            "variable": pl.Utf8,
            "median": pl.Float64,
            "spread": pl.Float64,
            "n": pl.Int64,
        },
    )


def test_lookup_uses_the_most_specific_scope_available() -> None:
    dbin = depth_bin(np.array([7.0]))
    table = _table(
        [
            {
                "scope": SCOPE_STATION_BIN_MONTH,
                "key": f"2|{dbin[0]}|6",
                "variable": "temperatura_c",
                "median": 14.0,
                "spread": 0.5,
                "n": 25,
            },
            {
                "scope": SCOPE_STATION_BIN,
                "key": f"2|{dbin[0]}",
                "variable": "temperatura_c",
                "median": 11.0,
                "spread": 2.0,
                "n": 90,
            },
        ]
    )
    med, spread, scopes = ClimatologyLookup.from_frame(table).resolve(
        variable="temperatura_c",
        estacion=np.array(["2"], dtype=object),
        radial_id=np.array(["gijon"], dtype=object),
        dbin=dbin,
        month=np.array([6]),
        fallback_values=np.array([14.2]),
    )
    assert scopes == [SCOPE_STATION_BIN_MONTH]
    assert med[0] == 14.0 and spread[0] == 0.5


def test_lookup_skips_cells_with_too_few_samples() -> None:
    dbin = depth_bin(np.array([7.0]))
    table = _table(
        [
            {
                "scope": SCOPE_STATION_BIN_MONTH,
                "key": f"2|{dbin[0]}|6",
                "variable": "temperatura_c",
                "median": 14.0,
                "spread": 0.5,
                "n": MIN_SAMPLES_PER_CELL - 1,
            },
            {
                "scope": SCOPE_STATION_BIN,
                "key": f"2|{dbin[0]}",
                "variable": "temperatura_c",
                "median": 11.0,
                "spread": 2.0,
                "n": MIN_SAMPLES_PER_CELL,
            },
        ]
    )
    _med, _spread, scopes = ClimatologyLookup.from_frame(table).resolve(
        variable="temperatura_c",
        estacion=np.array(["2"], dtype=object),
        radial_id=np.array(["gijon"], dtype=object),
        dbin=dbin,
        month=np.array([6]),
        fallback_values=np.array([14.2]),
    )
    assert scopes == [SCOPE_STATION_BIN]


def test_lookup_falls_back_to_the_profile_itself() -> None:
    """Sin historia utilizable se compara el perfil consigo mismo, y se deja constancia."""
    dbin = depth_bin(np.array([7.0, 8.0, 9.0]))
    med, spread, scopes = ClimatologyLookup.from_frame(_table([])).resolve(
        variable="temperatura_c",
        estacion=np.array(["9"] * 3, dtype=object),
        radial_id=np.array(["vigo"] * 3, dtype=object),
        dbin=dbin,
        month=np.array([1, 1, 1]),
        fallback_values=np.array([10.0, 11.0, 12.0]),
    )
    assert scopes == ["profile"] * 3
    assert med[0] == 11.0
    assert np.isfinite(spread).all()


def test_missing_file_gives_an_empty_lookup(tmp_path: Path) -> None:
    lk = ClimatologyLookup.load(tmp_path / "no_existe.parquet")
    assert lk.is_empty()
