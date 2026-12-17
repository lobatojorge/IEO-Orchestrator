from __future__ import annotations

"""
run/main.py — Orquestador del pipeline (producción).

Flujo conectado extremo a extremo (vía ``ieo.cli.run_pipeline``):
1. ``evaluate_file(..., quarantine=True)`` → ``CnvReader.read()`` → ``normalize_ctd_columns()``.
2. ``assign_canonical_cast_ids_and_deduplicate()`` → ``cast_id`` canónico y ``ingest_manifest.csv``.
3. ``apply_radial_contract_polars()`` en resolución nativa (1 dbar / 2 dbar) → Parquet auditado con 6 banderas QARTOD.
4. ``regrid_to_2dbar()`` → malla común a 2 dbar para Isolation Forest y visor Streamlit.
5. ``iforest_v2`` (paso opcional ``04_iforest_v2``, Cudillero E2): ``IEO_IFOREST_V2`` = ``4d`` (defecto), ``compare`` u ``off``.

Códigos de salida
-----------------
0 → completado (puede incluir avisos parciales en QC).
1 → error grave en ingesta o sin perfiles limpios.
2 → no se encontraron ficheros .cnv en data/raw/ (o data/cnv/ / IEO_CNV_DIR).
3 → todos los ficheros rechazados en el control previo (cuarentena).
"""

import sys
from pathlib import Path

RUN_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = RUN_DIR.parent


def main() -> None:
    src_dir = PROJECT_ROOT / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    try:
        from ieo.monitoring.session_audit import append_public_run_journal_entry

        append_public_run_journal_entry(
            PROJECT_ROOT,
            kind="pipeline_cli",
            extra={"nota": "python run/main.py"},
        )
    except Exception:
        pass

    from ieo.cli import run_pipeline

    raise SystemExit(int(run_pipeline(project_root=PROJECT_ROOT)))


if __name__ == "__main__":
    main()
