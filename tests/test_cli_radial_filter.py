"""
Rama del filtro de radial sin candidatos (regresión encontrada por ruff).

`cli.py` construía el título del informe con una variable `lab` que no existía, de modo que
cualquier ejecución con `IEO_PIPELINE_RADIAL` puesto a una radial sin ficheros terminaba en
`NameError` en lugar de en el informe "sin fuentes válidas" que corresponde. El fallo estaba en
una rama que ningún test recorría, y `cli.py` sigue siendo el módulo con menos cobertura del
proyecto (16 %).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ieo.cli import run_pipeline

DEMO_GIJON = Path(__file__).resolve().parents[1] / "data" / "demo_cnv" / "01_happy_path_Gijon.cnv"


@pytest.fixture
def proyecto_con_perfil_de_gijon(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    cnv = root / "data" / "cnv"
    cnv.mkdir(parents=True)
    (cnv / DEMO_GIJON.name).write_bytes(DEMO_GIJON.read_bytes())
    return root


def test_radial_filter_without_matches_reports_instead_of_crashing(
    proyecto_con_perfil_de_gijon: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Filtrar por Vigo con un único perfil de Gijón debe informar, no romperse."""
    monkeypatch.setenv("IEO_PIPELINE_RADIAL", "vigo")

    code = run_pipeline(project_root=proyecto_con_perfil_de_gijon)

    assert code == 2, "sin fuentes válidas se espera el código 2, no un fallo"
    report = (
        proyecto_con_perfil_de_gijon
        / "outputs"
        / "runs"
    )
    checkpoints = list(report.glob("*/checkpoints/00_radial_filter.html"))
    assert checkpoints, "debe quedar el informe del filtro radial"
    titulo = checkpoints[0].read_text(encoding="utf-8")
    assert "Vigo" in titulo, "el título debe nombrar la radial filtrada en español"


def test_radial_filter_with_matches_processes_normally(
    proyecto_con_perfil_de_gijon: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control: con la radial correcta el pipeline completa."""
    monkeypatch.setenv("IEO_PIPELINE_RADIAL", "gijon")
    assert run_pipeline(project_root=proyecto_con_perfil_de_gijon) == 0
