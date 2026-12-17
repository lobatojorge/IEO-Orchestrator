# Directorio `run/`

Puntos de entrada de ejecución del pipeline CTD y del visor interactivo Streamlit.

| Archivo | Función |
|---|---|
| `main.py` | Punto de entrada del pipeline (`python run/main.py`); añade `src/` a `sys.path` e invoca `ieo.cli.run_pipeline`. |
| `app.py` | Aplicación Streamlit (`streamlit run run/app.py`); prioriza Parquet validados de `outputs/runs/`. |
| `pipeline_runs.py` | Localización de la última corrida válida y consolidación de `ctd_clean` y `ctd_anomalies` para el visor. |
| `viewer_presentation.py` | Componentes gráficos y estructura visual del visor. |
| `requirements.txt` | Dependencias de producción con rangos de versión compatibles. |
| `requirements.lock.txt` | Pines exactos de dependencias auditados en integración continua (`pip-audit`). |
| `lanzador.bat` | Script auxiliar en Windows para crear entorno virtual local e iniciar Streamlit. |

## Códigos de salida de `run/main.py`

| Código | Significado |
|---|---|
| `0` | Ejecución completada con al menos un perfil limpio consolidado. |
| `1` | Fallo crítico en ingesta, alcance inválido en `IEO_PIPELINE_RADIAL` o cero perfiles limpios tras QC. |
| `2` | No se encontraron ficheros `.cnv` en `data/raw/` (ni en `data/cnv/` o `IEO_CNV_DIR`). |
| `3` | Todos los ficheros evaluados fueron rechazados por `ingest_gate.py` (enviados a `data/quarantine/`). |
