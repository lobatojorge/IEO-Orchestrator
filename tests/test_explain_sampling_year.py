"""Explicacion del ano de muestreo en rutas .cnv."""

from pathlib import Path

from ieo.io_handlers.cnv_header import explain_sampling_year, year_from_filename_stem


def test_year_from_filename_apr94() -> None:
    assert year_from_filename_stem("apr94") == 1994


def test_explain_sampling_year_rule_path(tmp_path: Path) -> None:
    # La carpeta de año solo cuenta si cuelga de data/raw (o data/cnv): asi un directorio
    # temporal o un padre con un numero no se confunde con el ano de muestreo.
    p = tmp_path / "data" / "raw" / "2019" / "foo.cnv"
    p.parent.mkdir(parents=True)
    p.write_text("# start_time = Jul 17 2001 11:54:25\n*END*\n", encoding="latin-1")
    info = explain_sampling_year(p)
    assert info["year_from_path"] == 2019
    assert info["rule"] == "path"


def test_explain_sampling_year_cnv_prefixed_folder(tmp_path: Path) -> None:
    p = tmp_path / "data" / "raw" / "cnv_2009" / "ago09e2.cnv"
    p.parent.mkdir(parents=True)
    p.write_text("# start_time = Aug 07 2001 11:54:25\n*END*\n", encoding="latin-1")
    assert explain_sampling_year(p)["year_from_path"] == 2009


def test_year_folder_outside_data_root_is_ignored(tmp_path: Path) -> None:
    p = tmp_path / "2019" / "foo.cnv"
    p.parent.mkdir(parents=True)
    p.write_text("# start_time = Jul 17 2001 11:54:25\n*END*\n", encoding="latin-1")
    info = explain_sampling_year(p)
    assert info["year_from_path"] is None
    assert info["rule"] != "path"
