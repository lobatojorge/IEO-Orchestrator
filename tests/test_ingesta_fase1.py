"""Tests unitarios de la Fase 1 del plan de ingesta `.cnv` (`docs/INGESTA_CNV_PLAN.md`)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from ieo.catalog.radials import RADIAL_ID_CUDILLERO
from ieo.execution.data_paths import cnv_dir, raw_dir
from ieo.io_handlers.cnv_header import (
    parse_cnv_station_number_from_path,
    year_from_filename_stem,
    year_from_path_segments,
)
from ieo.io_handlers.cnv_radial import (
    _parse_lat_lon_deg,
    classify_cnv_radial,
    read_cnv_radial_hints,
)
from ieo.io_handlers.cnv_reader import CnvReader
from ieo.pipelines.canonical_schema import CTDCanonicalSchema, normalize_ctd_columns
from ieo.validators.cnv_preflight import run_cnv_preflight
from ieo.validators.ingest_gate import evaluate_file


def test_cnv_reader_parses_bad_flag_to_nan(tmp_path: Path) -> None:
    cnv = tmp_path / "rcan202106stc2cast001.cnv"
    cnv.write_text(
        "\n".join(
            [
                "* Sea-Bird SBE 9 Data File:",
                "** Cruise: RADCAN202106",
                "** Station: C2",
                "* NMEA Latitude = 43 42.00 N",
                "* NMEA Longitude = 006 09.00 W",
                "# name 0 = prDM: Pressure, Digiquartz [db]",
                "# name 1 = t090C: Temperature [ITS-90, deg C]",
                "# name 2 = sal00: Salinity, Practical [PSU]",
                "# bad_flag = -9.990e-29",
                "# start_time = Jun 15 2021 10:00:00",
                "*END*",
                "  2.0  15.500  35.500",
                "  4.0 -9.990e-29  35.510",
                "  6.0  15.100 -9.990e-29",
            ]
        ),
        encoding="latin-1",
    )
    df = CnvReader().read(cnv, staging_dir=tmp_path / "st").lazyframe.collect()
    assert df.height == 3
    assert math.isnan(df["t090c"][1])
    assert math.isnan(df["sal00"][2])
    assert df["t090c"][0] == pytest.approx(15.5)


def test_cnv_reader_trims_upcast_to_first_pressure_max(tmp_path: Path) -> None:
    cnv = tmp_path / "rcan202106stc2cast002.cnv"
    cnv.write_text(
        "\n".join(
            [
                "* Sea-Bird SBE 9 Data File:",
                "** Cruise: RADCAN202106",
                "** Station: C2",
                "* NMEA Latitude = 43 42.00 N",
                "* NMEA Longitude = 006 09.00 W",
                "# name 0 = prDM: Pressure [db]",
                "# name 1 = t090C: Temperature [deg C]",
                "# name 2 = sal00: Salinity [PSU]",
                "# start_time = Jun 15 2021 10:00:00",
                "*END*",
                "  2.0  16.0  35.4",
                "  5.0  15.5  35.5",
                " 10.0  14.0  35.6",
                " 10.0  13.9  35.6",
                "  6.0  15.0  35.5",
                "  2.0  16.1  35.4",
            ]
        ),
        encoding="latin-1",
    )
    df = CnvReader().read(cnv, staging_dir=tmp_path / "st").lazyframe.collect()
    assert df["prdm"].to_list() == [2.0, 5.0, 10.0]


def test_cnv_radial_nmea_priority_and_coord_formats(tmp_path: Path) -> None:
    # 1. NMEA debe ganar sobre ** Longitude sin 'W' y sobre formato DDMM.MM
    cnv = tmp_path / "rcan202008stc2cast044.cnv"
    cnv.write_text(
        "\n".join(
            [
                "* Sea-Bird SBE 9",
                "** Cruise: RADCAN202008",
                "** Station: C2",
                "** Latitude: 4341.96",
                "** Longitude: 006 09.00",
                "* NMEA Latitude = 43 42.00 N",
                "* NMEA Longitude = 006 09.00 W",
                "# name 0 = prDM: Pressure",
                "# name 1 = t090C: Temperature",
                "*END*",
                "2.0 15.0",
            ]
        ),
        encoding="latin-1",
    )
    hints = read_cnv_radial_hints(cnv)
    assert hints.lat_deg == pytest.approx(43.70)
    assert hints.lon_deg == pytest.approx(-6.15)
    assert classify_cnv_radial(cnv) == RADIAL_ID_CUDILLERO

    # 2. _parse_lat_lon_deg: coma decimal, hemisferio O, grados negativos y DDMM.MM sin espacio
    lat1, lon1 = _parse_lat_lon_deg("43 41,96 N", "006 09,00 O")
    assert lat1 == pytest.approx(43.0 + 41.96 / 60.0)
    assert lon1 == pytest.approx(-(6.0 + 9.0 / 60.0))

    lat2, lon2 = _parse_lat_lon_deg("4341.96", "609.0 W")
    assert lat2 == pytest.approx(43.0 + 41.96 / 60.0)
    assert lon2 == pytest.approx(-(6.0 + 9.0 / 60.0))

    lat3, lon3 = _parse_lat_lon_deg("43.70", "-6.15")
    assert lat3 == pytest.approx(43.70)
    assert lon3 == pytest.approx(-6.15)


def test_year_from_filename_no_tail_fallback_and_path_relative_to_raw(tmp_path: Path) -> None:
    # cast018 ya NO debe inferir 2018 por el fallback ciego (\d{2})$
    assert year_from_filename_stem("cast018") is None
    assert year_from_filename_stem("foo99") is None
    # Patrones explícitos siguen funcionando
    assert year_from_filename_stem("rcan202510stc3cast018") == 2025
    assert year_from_filename_stem("cene218") == 2018
    assert year_from_filename_stem("gnov105") == 2005
    assert year_from_filename_stem("apr94") == 1994

    # Un directorio padre con año (2025) FUERA de data/raw/ no debe contaminar el año
    outside = tmp_path / "2025" / "data" / "raw" / "Cudillero_E2" / "rcan201904stc2cast017.cnv"
    assert year_from_path_segments(outside) is None
    inside = tmp_path / "2025" / "data" / "raw" / "2019" / "rcan201904stc2cast017.cnv"
    assert year_from_path_segments(inside) == 2019


def test_evaluate_file_quarantine_false_and_preflight_readonly(tmp_path: Path) -> None:
    raw = tmp_path / "data" / "raw" / "LoteA"
    raw.mkdir(parents=True)
    broken = raw / "ROTO.CNV"
    broken.write_text("* cabecera sin columnas\n*END*\n", encoding="latin-1")

    res = evaluate_file(broken, project_root=tmp_path, quarantine=False)
    assert res.accepted is False
    assert res.quarantine_path is None
    assert not (tmp_path / "data" / "quarantine").exists()

    # Preflight escanea .CNV en mayúsculas y no crea data/quarantine/
    rep = run_cnv_preflight(tmp_path, mode="all")
    assert rep["n_scanned"] == 1
    assert rep["by_folder"]["LoteA"]["n_gate_reject"] == 1
    assert not (tmp_path / "data" / "quarantine").exists()


def test_header_1000_lines_new_sensors_no_sigma0_and_cudi_prefix(tmp_path: Path) -> None:
    # 1. Cabecera larga (> 200 líneas, <= 1000) con t190c, sal11, prM y timeS
    filler = [f"* comentario {i}" for i in range(260)]
    cnv = tmp_path / "cene218.CNV"
    cnv.write_text(
        "\n".join(
            [
                "* Sea-Bird",
                *filler,
                "** Cruise: cudi 2018",
                "** Station: 2",
                "# name 0 = prM: Pressure [db]",
                "# name 1 = t190C: Temperature [ITS-90, deg C]",
                "# name 2 = sal11: Salinity [PSU]",
                "# name 3 = timeS: Elapsed time [s]",
                "*END*",
                "2.0 14.5 35.5 1.0",
                "4.0 14.2 35.6 2.0",
            ]
        ),
        encoding="latin-1",
    )
    assert parse_cnv_station_number_from_path(cnv) == 2
    assert classify_cnv_radial(cnv) == RADIAL_ID_CUDILLERO
    assert evaluate_file(cnv, project_root=tmp_path, quarantine=False).accepted is True

    lf = CnvReader().read(cnv, staging_dir=tmp_path / "st").lazyframe
    df = normalize_ctd_columns(lf, schema=CTDCanonicalSchema()).collect()
    assert df["pressure_dbar"].to_list() == [2.0, 4.0]
    assert df["temperatura_c"].to_list() == [14.5, 14.2]
    assert df["salinidad_psu"].to_list() == [35.5, 35.6]

    # 2. sigma0 ya NO es aceptado como columna de presión/profundidad
    sigma_only = tmp_path / "only_sigma.cnv"
    sigma_only.write_text(
        "\n".join(
            [
                "* Sea-Bird",
                "# name 0 = t090C: Temperature",
                "# name 1 = sigma0: Density",
                "# start_time = Jun 15 2021 10:00:00",
                "*END*",
                "15.0 26.5",
            ]
        ),
        encoding="latin-1",
    )
    gate_sig = evaluate_file(sigma_only, project_root=tmp_path, quarantine=False)
    assert gate_sig.accepted is False

    # 3. data_paths resuelve data/raw cuando existe y data/cnv no
    proj_raw = tmp_path / "proj_raw"
    (proj_raw / "data" / "raw").mkdir(parents=True)
    assert cnv_dir(proj_raw) == raw_dir(proj_raw)
