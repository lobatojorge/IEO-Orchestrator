from __future__ import annotations

from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from ieo.catalog.radials import RADIAL_ID_CUDILLERO
from ieo.cli import run_pipeline
from ieo.pipelines.canonical_schema import (
    ITS68_TO_ITS90_DIVISOR,
    CTDCanonicalSchema,
    normalize_ctd_columns,
)
from ieo.pipelines.ingest_manifest import assign_canonical_cast_ids_and_deduplicate
from ieo.pipelines.vertical_regrid import regrid_to_2dbar
from ieo.validators.radial_contract import (
    QF_CONTRACT_COL,
    QF_DENSITY_COL,
    QF_FLATLINE_COL,
    QF_GROSS_RANGE_COL,
    QF_PRESSURE_COL,
    QF_SPIKE_COL,
    apply_radial_contract_polars,
)


def test_ingest_chain_1dbar_and_2dbar_profiles(tmp_path: Path) -> None:
    """
    Integración: normalize_ctd_columns -> assign_canonical_cast_ids_and_deduplicate
    -> apply_radial_contract_polars (resolución nativa) -> regrid_to_2dbar.
    """
    schema = CTDCanonicalSchema()

    # Perfil 1: SBE 9 (2018+, paso nativo 1 dbar, ITS-90), con un spike puntual en p=4 dbar.
    raw_1dbar = pl.DataFrame(
        {
            "source_file": ["2020/rcan202008stc2cast044.cnv"] * 6,
            "radial_id": [RADIAL_ID_CUDILLERO] * 6,
            "estacion": ["2"] * 6,
            "cast": ["044"] * 6,
            "fecha": [datetime(2020, 8, 15, 9, 0)] * 6,
            "lat_deg": [43.70] * 6,
            "lon_deg": [-6.15] * 6,
            "prdm": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "t090c": [18.2, 18.0, 17.6, 39.5, 17.2, 17.0],
            "sal00": [35.50, 35.51, 35.52, 35.53, 35.54, 35.55],
        }
    ).lazy()

    # Perfil 2: SBE 25 (2004-2017, paso nativo 2 dbar, ITS-68 t068c).
    raw_2dbar = pl.DataFrame(
        {
            "source_file": ["2014/cmay214.cnv"] * 4,
            "radial_id": [RADIAL_ID_CUDILLERO] * 4,
            "estacion": ["2"] * 4,
            "cast": ["cmay214"] * 4,
            "fecha": [datetime(2014, 5, 12, 10, 0)] * 4,
            "lat_deg": [43.70] * 4,
            "lon_deg": [-6.15] * 4,
            "prsm": [2.0, 4.0, 6.0, 8.0],
            "t068c": [15.0036, 14.8, 14.5, 14.2],
            "sal00": [35.40, 35.42, 35.44, 35.46],
        }
    ).lazy()

    norm_1 = normalize_ctd_columns(raw_1dbar, schema=schema).collect()
    norm_2 = normalize_ctd_columns(raw_2dbar, schema=schema).collect()

    # Conversión ITS-68 -> ITS-90 aplicada solo al perfil t068c
    assert norm_2["temperatura_c"][0] == pytest.approx(15.0036 / ITS68_TO_ITS90_DIVISOR, rel=1e-9)
    assert norm_1["temperatura_c"][0] == pytest.approx(18.2, rel=1e-9)

    combined = pl.concat([norm_1, norm_2], how="diagonal_relaxed")
    manifest_csv = tmp_path / "ingest_manifest.csv"
    dedup_df, manifest_df = assign_canonical_cast_ids_and_deduplicate(
        combined,
        manifest_csv_path=manifest_csv,
    )
    assert manifest_csv.is_file()
    assert manifest_df.height == 2
    assert set(manifest_df["canonical_cast_id"].to_list()) == {
        "rcan201405stC2cast001",
        "rcan202008stC2cast044",
    }
    steps_by_id = dict(
        zip(
            manifest_df["canonical_cast_id"].to_list(),
            manifest_df["vertical_step_dbar"].to_list(),
            strict=True,
        )
    )
    assert steps_by_id["rcan202008stC2cast044"] == pytest.approx(1.0)
    assert steps_by_id["rcan201405stC2cast001"] == pytest.approx(2.0)

    # Contrato Nivel 1 en resolución nativa por perfil
    audited_parts: list[pl.DataFrame] = []
    for cid in ("rcan201405stC2cast001", "rcan202008stC2cast044"):
        part = dedup_df.filter(pl.col("cast_id") == cid)
        audited, _ = apply_radial_contract_polars(part)
        for qcol in (
            QF_PRESSURE_COL,
            QF_GROSS_RANGE_COL,
            QF_FLATLINE_COL,
            QF_DENSITY_COL,
            QF_SPIKE_COL,
            QF_CONTRACT_COL,
        ):
            assert qcol in audited.columns
        audited_parts.append(audited)

    native_all = pl.concat(audited_parts, how="diagonal_relaxed")
    # En resolución nativa, el perfil de 1 dbar conserva sus 6 niveles y detecta Flag 4 en p=4 dbar (T=39.5)
    nat_2020 = native_all.filter(pl.col("cast_id") == "rcan202008stC2cast044")
    assert nat_2020.height == 6
    assert nat_2020.filter(pl.col("pressure_dbar") == 4.0)[QF_CONTRACT_COL][0] == 4

    # Armonización a malla común de 2 dbar
    regridded = regrid_to_2dbar(native_all)
    reg_2020 = regridded.filter(pl.col("cast_id") == "rcan202008stC2cast044")
    reg_2014 = regridded.filter(pl.col("cast_id") == "rcan201405stC2cast001")

    assert reg_2020["pressure_dbar"].to_list() == [2.0, 4.0, 6.0]
    assert reg_2014["pressure_dbar"].to_list() == [2.0, 4.0, 6.0, 8.0]
    # Tramo 4 dbar de 2020: excluye p=4 (Flag 4, T=39.5) del promedio (queda T=17.6 de p=3) y propaga Flag 4
    assert reg_2020.filter(pl.col("pressure_dbar") == 4.0)["temperatura_c"][0] == pytest.approx(17.6)
    assert reg_2020.filter(pl.col("pressure_dbar") == 4.0)[QF_CONTRACT_COL][0] == 4


def test_run_pipeline_end_to_end_quarantine_dedup_regrid_and_viewer(tmp_path: Path) -> None:
    """Verifica run_pipeline sobre data/raw/: cuarentena, deduplicación, nativo vs 2 dbar y visor Streamlit."""
    from pipeline_runs import load_pipeline_viewer_data

    raw_dir = tmp_path / "data" / "raw"
    (raw_dir / "2014").mkdir(parents=True)
    (raw_dir / "2020").mkdir(parents=True)

    # 1) Fichero inválido -> debe aislarse en data/quarantine/ manteniendo data/raw/ intacto
    broken_cnv = raw_dir / "2014" / "broken.cnv"
    broken_cnv.write_text("* Sea-Bird SBE 25\n*END*\n", encoding="latin-1")

    # 2) Duplicado superficial pre-2018 (maxP = 4 dbar) vs lance completo (maxP = 12 dbar, paso 2 dbar)
    shallow_dup = raw_dir / "2014" / "cmay2bis14.cnv"
    shallow_dup.write_text(
        "* Sea-Bird SBE 25 Data File:\n"
        "* NMEA Latitude = 43 42.00 N\n"
        "* NMEA Longitude = 006 09.00 W\n"
        "** Cruise: Radial Cudillero\n"
        "** Station: 2\n"
        "# name 0 = prSM: Pressure, Strain Gauge [db]\n"
        "# name 1 = t068C: Temperature [ITS-68, deg C]\n"
        "# name 2 = sal00: Salinity, Practical [PSU]\n"
        "# start_time = May 10 2014 09:00:00\n"
        "*END*\n"
        "2.0 15.0 35.40\n"
        "4.0 14.8 35.42\n",
        encoding="latin-1",
    )

    deep_2014 = raw_dir / "2014" / "cmay214.cnv"
    deep_2014.write_text(
        "* Sea-Bird SBE 25 Data File:\n"
        "* NMEA Latitude = 43 42.00 N\n"
        "* NMEA Longitude = 006 09.00 W\n"
        "** Cruise: Radial Cudillero\n"
        "** Station: 2\n"
        "# name 0 = prSM: Pressure, Strain Gauge [db]\n"
        "# name 1 = t068C: Temperature [ITS-68, deg C]\n"
        "# name 2 = sal00: Salinity, Practical [PSU]\n"
        "# start_time = May 12 2014 10:00:00\n"
        "*END*\n"
        "2.0 15.0 35.40\n"
        "4.0 14.8 35.42\n"
        "6.0 14.5 35.44\n"
        "8.0 14.2 35.46\n"
        "10.0 14.0 35.48\n"
        "12.0 13.8 35.50\n",
        encoding="latin-1",
    )

    # 3) Lance moderno 2020 a 1 dbar
    modern_2020 = raw_dir / "2020" / "rcan202008stc2cast044.cnv"
    modern_2020.write_text(
        "* Sea-Bird SBE 9 Data File:\n"
        "* NMEA Latitude = 43 42.00 N\n"
        "* NMEA Longitude = 006 09.00 W\n"
        "** Cruise: RADCAN 202008\n"
        "** Station: C2\n"
        "# name 0 = prDM: Pressure, Digiquartz [db]\n"
        "# name 1 = t090C: Temperature [ITS-90, deg C]\n"
        "# name 2 = sal00: Salinity, Practical [PSU]\n"
        "# start_time = Aug 15 2020 08:30:00\n"
        "*END*\n"
        "1.0 18.4 35.50\n"
        "2.0 18.2 35.51\n"
        "3.0 18.0 35.52\n"
        "4.0 17.8 35.53\n"
        "5.0 17.6 35.54\n"
        "6.0 17.4 35.55\n"
        "7.0 17.2 35.56\n"
        "8.0 17.0 35.57\n"
        "9.0 16.8 35.58\n"
        "10.0 16.6 35.59\n"
        "11.0 16.4 35.60\n"
        "12.0 16.2 35.61\n",
        encoding="latin-1",
    )

    exit_code = run_pipeline(project_root=tmp_path)
    assert exit_code == 0

    # data/raw/ sigue inmutable y broken.cnv fue copiado a data/quarantine/
    assert broken_cnv.is_file()
    quar_files = list((tmp_path / "data" / "quarantine").glob("*broken.cnv"))
    assert len(quar_files) == 1

    runs = list((tmp_path / "outputs" / "runs").iterdir())
    assert len(runs) == 1
    run_root = runs[0]

    manifest_df = pl.read_csv(run_root / "ingest_manifest.csv")
    assert manifest_df.height == 3
    assert manifest_df.filter(pl.col("kept_after_dedup")).height == 2

    native_df = pl.read_parquet(run_root / "data" / "perfiles_all.ctd_contract_native.parquet")
    clean_df = pl.read_parquet(run_root / "data" / "perfiles_all.ctd_clean.parquet")
    # Nativo: 6 filas (2014 a 2 dbar) + 12 filas (2020 a 1 dbar) = 18 filas
    assert native_df.height == 18
    # Armonizado 2 dbar: 6 filas (2014) + 6 filas (2020 regridded a 2..12 dbar) = 12 filas
    assert clean_df.height == 12
    assert sorted(clean_df["pressure_dbar"].unique().to_list()) == [2.0, 4.0, 6.0, 8.0, 10.0, 12.0]

    # Compatibilidad exacta con el cargador del visor Streamlit
    viewer_data = load_pipeline_viewer_data(run_root)
    assert viewer_data is not None
    assert len(viewer_data.df_clean) == 12
