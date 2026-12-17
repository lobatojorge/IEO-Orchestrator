from __future__ import annotations

from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from ieo.catalog.radials import RADIAL_ID_CUDILLERO, RADIAL_ID_GIJON
from ieo.io_handlers.cnv_header import (
    parse_cnv_filename_meta,
    parse_cnv_start_time_iso_from_path,
    parse_station_from_filename,
    year_from_path_segments,
)
from ieo.io_handlers.cnv_radial import classify_cnv_radial_detailed
from ieo.pipelines.canonical_schema import (
    ITS68_TO_ITS90_DIVISOR,
    CTDCanonicalSchema,
    normalize_ctd_columns,
)
from ieo.pipelines.ingest_manifest import assign_canonical_cast_ids_and_deduplicate
from ieo.pipelines.vertical_regrid import regrid_to_2dbar


def test_era_regex_cascade_and_no_override_of_nmea(tmp_path: Path) -> None:
    """Tarea 1: cascada de 4 regex por eras (cmay2bis14, e2dic09, cdic113rt, rcan) sin pisar NMEA."""
    m_rcan = parse_cnv_filename_meta("rcan202008stc2cast044.cnv")
    assert m_rcan is not None
    assert m_rcan.era == "2018+_rcan"
    assert (m_rcan.radial_code, m_rcan.year, m_rcan.month, m_rcan.station, m_rcan.cast) == ("c", 2020, 8, 2, 44)

    m_bis = parse_cnv_filename_meta("cmay2bis14.cnv")
    assert m_bis is not None
    assert m_bis.era == "2013-2017_prefijo"
    assert (m_bis.radial_code, m_bis.year, m_bis.month, m_bis.station, m_bis.is_bis) == ("c", 2014, 5, 2, True)

    m_rt = parse_cnv_filename_meta("cdic113rt.cnv")
    assert m_rt is not None
    assert m_rt.era == "2013-2017_prefijo"
    assert (m_rt.radial_code, m_rt.year, m_rt.month, m_rt.station) == ("c", 2013, 12, 1)

    m_std = parse_cnv_filename_meta("ago09e2.cnv")
    assert m_std is not None
    assert m_std.era == "2004-2012_std"
    assert (m_std.year, m_std.month, m_std.station) == (2009, 8, 2)

    m_inv = parse_cnv_filename_meta("e2dic09.cnv")
    assert m_inv is not None
    assert m_inv.era == "2004-2012_inv"
    assert (m_inv.year, m_inv.month, m_inv.station) == (2009, 12, 2)
    assert parse_station_from_filename(Path("e2dic09.cnv")) == 2

    # Coordenadas NMEA válidas de Gijón deben prevalecer sobre prefijo 'c' del nombre.
    cnv_nmea = tmp_path / "cmay2bis14.cnv"
    cnv_nmea.write_text(
        "* NMEA Latitude = 43 37.00 N\n"
        "* NMEA Longitude = 005 35.00 W\n"
        "*END*\n",
        encoding="latin-1",
    )
    cls = classify_cnv_radial_detailed(cnv_nmea)
    assert cls.radial_id == RADIAL_ID_GIJON

    # Sin NMEA ni Cruise, la cascada de nombre actúa como respaldo hacia Cudillero.
    cnv_fallback = tmp_path / "e2dic09.cnv"
    cnv_fallback.write_text("*END*\n", encoding="latin-1")
    cls_fb = classify_cnv_radial_detailed(cnv_fallback)
    assert cls_fb.radial_id == RADIAL_ID_CUDILLERO


def test_its68_to_its90_conversion_in_canonical_schema() -> None:
    """Conversión ITS-68 -> ITS-90 (T_90 = T_68 / 1.00024) para t068c / t068, sin tocar t090c."""
    schema = CTDCanonicalSchema()
    t68_val = 15.0036
    lf_68 = pl.DataFrame(
        {
            "prsm": [2.0, 4.0],
            "t068c": [t68_val, 14.0],
            "sal00": [35.5, 35.6],
            "estacion": ["2", "2"],
            "cast": ["c1", "c1"],
            "fecha": [datetime(2010, 5, 10, 10, 0), datetime(2010, 5, 10, 10, 0)],
        }
    ).lazy()
    out_68 = normalize_ctd_columns(lf_68, schema=schema).collect()
    assert out_68["temperatura_c"][0] == pytest.approx(t68_val / ITS68_TO_ITS90_DIVISOR, rel=1e-9)

    lf_90 = pl.DataFrame(
        {
            "prdm": [2.0, 4.0],
            "t090c": [15.0, 14.0],
            "sal00": [35.5, 35.6],
            "estacion": ["2", "2"],
            "cast": ["c2", "c2"],
            "fecha": [datetime(2020, 5, 10, 10, 0), datetime(2020, 5, 10, 10, 0)],
        }
    ).lazy()
    out_90 = normalize_ctd_columns(lf_90, schema=schema).collect()
    assert out_90["temperatura_c"][0] == pytest.approx(15.0, rel=1e-9)


def test_canonical_cast_id_dedup_and_manifest_csv(tmp_path: Path) -> None:
    """Tarea 2: cast_id canónico, deduplicación por campaña y ventana <=7d, y ingest_manifest.csv."""
    df = pl.DataFrame(
        {
            "source_file": [
                # Pre-2018 duplicado dentro de <= 7 días: cmay2bis14 (maxP=2 dbar) vs cmay214 (maxP=120 dbar)
                "data/raw/2014/cmay2bis14.cnv",
                "data/raw/2014/cmay214.cnv",
                "data/raw/2014/cmay214.cnv",
                # 2018+ misma campaña RADCAN202008: cast044 (maxP=110) vs cast045 (maxP=135)
                "data/raw/2020/rcan202008stc2cast044.cnv",
                "data/raw/2020/rcan202008stc2cast044.cnv",
                "data/raw/2020/rcan202008stc2cast045.cnv",
                "data/raw/2020/rcan202008stc2cast045.cnv",
            ],
            "radial_id": [RADIAL_ID_CUDILLERO] * 7,
            "estacion": ["2"] * 7,
            "fecha": [
                datetime(2014, 5, 10, 9, 0),
                datetime(2014, 5, 12, 10, 0),
                datetime(2014, 5, 12, 10, 0),
                datetime(2020, 8, 15, 8, 0),
                datetime(2020, 8, 15, 8, 0),
                datetime(2020, 8, 15, 9, 0),
                datetime(2020, 8, 15, 9, 0),
            ],
            "pressure_dbar": [2.0, 2.0, 120.0, 1.0, 110.0, 1.0, 135.0],
            "temperatura_c": [14.0, 14.1, 12.0, 19.0, 12.1, 19.1, 11.9],
        }
    )

    manifest_csv = tmp_path / "ingest_manifest.csv"
    deduped, manifest = assign_canonical_cast_ids_and_deduplicate(df, manifest_csv_path=manifest_csv)

    assert manifest_csv.exists()
    for col in (
        "raw_path",
        "canonical_cast_id",
        "campaign_id",
        "max_pressure_dbar",
        "vertical_step_dbar",
        "kept_after_dedup",
    ):
        assert col in manifest.columns

    kept_paths = set(deduped["source_file"].to_list())
    assert kept_paths == {
        "data/raw/2014/cmay214.cnv",
        "data/raw/2020/rcan202008stc2cast045.cnv",
    }
    kept_ids = set(deduped["cast_id"].to_list())
    assert "rcan201405stC2cast002" in kept_ids
    assert "rcan202008stC2cast045" in kept_ids


def test_regrid_to_2dbar_excludes_fail_missing_and_propagates_worst_flag() -> None:
    """regrid_to_2dbar: agrega 1 dbar -> 2, 4, 6; excluye qf_contract in {4, 9}; propaga peor flag."""
    df = pl.DataFrame(
        {
            "cast_id": ["rcan202008stC2cast045"] * 6,
            "pressure_dbar": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "temperatura_c": [15.0, 17.0, 14.0, 99.0, 13.0, 12.0],
            "salinidad_psu": [35.4, 35.6, 35.5, 99.0, 35.7, 35.8],
            "qf_contract": [1, 1, 1, 4, 3, 1],
            "qf_spike": [1, 1, 1, 4, 1, 1],
        }
    )

    out = regrid_to_2dbar(df)
    assert out["pressure_dbar"].to_list() == [2.0, 4.0, 6.0]

    # Bin 2 dbar (1, 2): ambos PASS -> media exacta 16.0, qf_contract=1
    assert out["temperatura_c"][0] == pytest.approx(16.0)
    assert out["qf_contract"][0] == 1

    # Bin 4 dbar (3 PASS=14.0, 4 FAIL=99.0): excluye 99.0 del promedio -> 14.0, propaga qf_contract=4
    assert out["temperatura_c"][1] == pytest.approx(14.0)
    assert out["qf_contract"][1] == 4
    assert out["qf_spike"][1] == 4

    # Bin 6 dbar (5 SUSPECT=13.0, 6 PASS=12.0): ambos en promedio -> 12.5, propaga qf_contract=3
    assert out["temperatura_c"][2] == pytest.approx(12.5)
    assert out["qf_contract"][2] == 3


def test_campaign_id_never_null_and_sortable(tmp_path: Path) -> None:
    """
    Regresión 1: campaign_id nunca nulo ni vacío (en manifest ni en out_df), ordenable
    lexicográfica y cronológicamente, y sin colisionar dos campañas del mismo mes separadas > 7 días
    (caso cjun217 el 2 de julio y cjul217 el 15 de julio).
    """
    df = pl.DataFrame(
        {
            "source_file": [
                "data/raw/Cnv_2012/E2jun2012.cnv",
                # Respaldo desde canonical_cast_id cuando falta fecha en datos pero está en el nombre
                "data/raw/2015/cmay215.cnv",
                # Mismo mes calendario (julio 2017), separados 13 días (> 7 días): ambos deben conservarse
                "data/raw/Cudillero_2013-23/2017/cjun217.cnv",
                "data/raw/Cudillero_2013-23/2017/cjul217.cnv",
                # Campaña RADCAN explícita en minúsculas con espacio
                "data/raw/2020/rcan202006stc2cast010.cnv",
            ],
            "radial_id": [RADIAL_ID_CUDILLERO] * 5,
            "estacion": ["2"] * 5,
            "campaign_id": [None, "", None, None, "radcan 202006"],
            "fecha": [
                datetime(2012, 6, 14, 10, 0),
                None,
                datetime(2017, 7, 2, 9, 0),
                datetime(2017, 7, 15, 9, 30),
                datetime(2020, 6, 18, 8, 45),
            ],
            "pressure_dbar": [110.0, 115.0, 120.0, 125.0, 130.0],
            "temperatura_c": [14.2, 14.5, 16.1, 17.3, 16.8],
        }
    )

    manifest_csv = tmp_path / "ingest_manifest.csv"
    deduped, manifest = assign_canonical_cast_ids_and_deduplicate(df, manifest_csv_path=manifest_csv)

    # Invariante: cero nulos y cero cadenas vacías en manifest y en deduped
    for frame in (manifest, deduped):
        cids = frame["campaign_id"].to_list()
        assert all(c is not None and str(c).strip() != "" for c in cids)

    # Todos los 5 lances son campañas independientes -> los 5 se conservan con 5 campaign_id distintos
    assert manifest.filter(pl.col("kept_after_dedup")).height == 5
    assert deduped.height == 5

    by_raw = {
        r["raw_path"]: r["campaign_id"]
        for r in manifest.select(["raw_path", "campaign_id"]).to_dicts()
    }
    assert by_raw["data/raw/Cnv_2012/E2jun2012.cnv"] == "RADCAN201206"
    assert by_raw["data/raw/2015/cmay215.cnv"] == "RADCAN201505"
    assert by_raw["data/raw/2020/rcan202006stc2cast010.cnv"] == "RADCAN202006"

    cid_jun = by_raw["data/raw/Cudillero_2013-23/2017/cjun217.cnv"]
    cid_jul = by_raw["data/raw/Cudillero_2013-23/2017/cjul217.cnv"]
    assert cid_jun != cid_jul
    assert cid_jun.startswith("RADCAN201707")
    assert cid_jul.startswith("RADCAN201707")

    # Orden lexicográfico coincide exactamente con el orden cronológico
    chronological = [
        by_raw["data/raw/Cnv_2012/E2jun2012.cnv"],
        by_raw["data/raw/2015/cmay215.cnv"],
        cid_jun,
        cid_jul,
        by_raw["data/raw/2020/rcan202006stc2cast010.cnv"],
    ]
    assert chronological == sorted(chronological)


def test_year_from_cnv_folder_and_4digit_filename(tmp_path: Path) -> None:
    """
    Regresión 2: carpetas Cnv_YYYY / CNV-YYYY (ignorando rangos Cudillero_2013-23) y nombres
    2004-2012 con año de 4 dígitos (E2jun2012.cnv, agos2011e2.cnv).
    """
    meta_e2 = parse_cnv_filename_meta("E2jun2012.cnv")
    assert meta_e2 is not None
    assert (meta_e2.era, meta_e2.year, meta_e2.month, meta_e2.station) == ("2004-2012_inv", 2012, 6, 2)

    meta_agos = parse_cnv_filename_meta("agos2011e2.cnv")
    assert meta_agos is not None
    assert (meta_agos.era, meta_agos.year, meta_agos.month, meta_agos.station) == ("2004-2012_std", 2011, 8, 2)

    # Caso 1: data/raw/Cnv_2012/E2jun2012.cnv con reloj SBE descalibrado en 2020 -> reconcilia a 2012-06-14
    f_2012 = tmp_path / "data" / "raw" / "Cnv_2012" / "E2jun2012.cnv"
    f_2012.parent.mkdir(parents=True)
    f_2012.write_text(
        "# start_time = Jun 14 2020 10:15:00\n*END*\n",
        encoding="latin-1",
    )
    assert year_from_path_segments(f_2012) == 2012
    assert parse_cnv_start_time_iso_from_path(f_2012) == "2012-06-14T10:15:00"

    # Caso 2: data/raw/Cudillero_2013-23/2017/cjun217.cnv -> ignora 2013-23 y toma 2017
    f_2017 = tmp_path / "data" / "raw" / "Cudillero_2013-23" / "2017" / "cjun217.cnv"
    f_2017.parent.mkdir(parents=True)
    f_2017.write_text(
        "# start_time = Jul 02 2001 09:00:00\n*END*\n",
        encoding="latin-1",
    )
    assert year_from_path_segments(f_2017) == 2017
    assert parse_cnv_start_time_iso_from_path(f_2017) == "2017-07-02T09:00:00"
