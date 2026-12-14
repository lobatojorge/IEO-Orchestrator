"""Tests de paralelización y heurísticas del paso QC."""

from __future__ import annotations

import os
from pathlib import Path

from ieo.pipelines.qc import effective_n_estimators, qc_outputs_up_to_date


def test_effective_n_estimators_scales_down() -> None:
    assert effective_n_estimators(30, cap=200) == 48
    assert effective_n_estimators(500, cap=200) == 200
    assert effective_n_estimators(120, cap=200) == 120


def _set_mtime(path: Path, when: float) -> None:
    """
    Fija la fecha de modificacion de forma explicita.

    Antes estos tests usaban `time.sleep(0.05)` confiando en que el reloj
    avanzara lo suficiente entre dos escrituras. Eso falla en sistemas de
    ficheros con granularidad de mtime gruesa (FAT y exFAT la tienen de 2 s),
    donde las dos escrituras acaban con la misma marca y la comparacion de
    frescura no puede distinguirlas. Poner las fechas a mano hace el test
    deterministico en cualquier sistema de ficheros, y ademas instantaneo.
    """
    os.utime(path, (when, when))


def test_qc_outputs_up_to_date(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    can = data / "foo.ctd_canonical.parquet"
    clean = data / "foo.ctd_clean.parquet"
    anom = data / "foo.ctd_anomalies.parquet"
    audit = data / "foo.ctd_anomaly_audit.parquet"
    outputs = (clean, anom, audit)

    # Sin artefactos no hay nada reutilizable.
    assert not qc_outputs_up_to_date(can, data)

    t0 = 1_700_000_000.0
    can.write_bytes(b"x")
    _set_mtime(can, t0)
    for i, out in enumerate(outputs):
        out.write_bytes(bytes([ord("y") + i]))
        _set_mtime(out, t0 + 10)
    assert qc_outputs_up_to_date(can, data), "salidas mas nuevas que el canonico"

    # El canonico se regenera: lo que habia cacheado queda obsoleto.
    can.write_bytes(b"xx")
    _set_mtime(can, t0 + 20)
    assert not qc_outputs_up_to_date(can, data)

    # Se recalculan las salidas: vuelve a estar al dia.
    for i, out in enumerate(outputs):
        out.write_bytes(bytes([ord("y") + i]) * 2)
        _set_mtime(out, t0 + 30)
    assert qc_outputs_up_to_date(can, data)
