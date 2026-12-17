# Directorio `src/ieo/`

Código fuente del paquete `ieo`. Para invocar subcomandos directamente mediante `python -m ieo ...` desde la raíz del repositorio, definir `PYTHONPATH=src`.

| Subpaquete / Módulo | Responsabilidad técnica |
|---|---|
| `../cnv_local.py` (en `src/`, fuera del paquete) | Auditoría local en frío de `.cnv` (solo lectura, solo librería estándar): `python src/cnv_local.py data/raw --csv outputs/cnv_audit_inventory.csv`. |
| `cli.py` / `__main__.py` | Orquestación extremo a extremo (`run`) y calibración de umbral con etiquetas de experto (`calibrate-qc`). |
| `io_handlers/` | Lectura de ficheros Sea-Bird `.cnv` (`cnv_reader.py`), parseo de cabeceras (`cnv_header.py`), estructura de carpetas (`cnv_layout.py`) y clasificación geográfica por radial (`cnv_radial.py`). |
| `validators/` | Control previo y cuarentena (`ingest_gate.py`), inventario preflight (`cnv_preflight.py`), contrato radial (`radial_contract.py`) y puertas físicas por fila con TEOS-10 (`physical_gates.py`). |
| `pipelines/` | Esquema canónico e ITS-68→ITS-90 (`canonical_schema.py`), `cast_id` canónico, deduplicación y `ingest_manifest.csv` (`ingest_manifest.py`), armonización vertical post-contrato a 2 dbar (`vertical_regrid.py`), transformación a Parquet (`transform.py`), partición cronológica 80/20 (`split.py`), climatología robusta (`climatology.py`), matriz de residuos y QARTOD (`qc_features.py`), caché incremental (`cache.py`), variables de entorno (`env.py`) y ejecución paralela QC (`qc.py`). |
| `monitoring/` | Entrenamiento e inferencia del bundle Isolation Forest (`anomaly.py`), módulo `iforest_v2.py` (E2, partición por campañas, variantes 4D y 6D; paso opcional `04_iforest_v2` de `cli.py`, variable `IEO_IFOREST_V2`), banderas IOC/UNESCO L34 (`qc_flags.py`), extracción y calibración HITL (`hitl.py`), evaluación científica en `test` (`eval_iforest.py`) y registro de sesiones (`session_audit.py`). |
| `catalog/` | Definición de radiales y códigos de estación (`radials.py`), etiquetas (`labels.py`) y resolución de estación canónica (`canonical_station.py`). |
| `execution/` | Rutas de datos (`data_paths.py`), estructura de corrida (`run_paths.py`), identificadores (`run_id.py`) y trazabilidad SHA-256 (`provenance.py`). |
| `analysis/` | Modelo armónico con tendencia y bandas gaussianas iid (`marcos_model.py`) e informe mensual con holdout (`atac_monthly_report.py`). |
| `reports/` | Informes por paso (`html_report.py`), bitácora (`logbook.py`), resumen global (`resumen_ultima.py`), salida en consola (`console_run.py`, `console_progress.py`) y figuras Plotly (`figures_radiales.py`, `monthly_at_depth.py`, `plot_gaps.py`, `radial_cnv_geo.py`). |
| `visualization/` | Carga auxiliar de perfiles `.cnv` filtrados por radial para el visor (`load_radial_cnv_profiles.py`). |
