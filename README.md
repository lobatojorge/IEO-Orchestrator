# IEO-Orchestrator

[![CI](https://github.com/lobatojorge/IEO-Orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/lobatojorge/IEO-Orchestrator/actions/workflows/ci.yml)

**Programa Radiales, IEO-CSIC · Prototipo TRL 4 (Máster en Bioinformática y Bioestadística, UOC-UB)**

Sistema de ingesta, validación física, control de calidad estadístico y visualización de perfiles verticales CTD en formato Sea-Bird (`.cnv`). El pipeline aplica un control previo de ficheros con cuarentena, normaliza los datos a un esquema canónico en Polars, evalúa puertas físicas deterministas (rangos globales, sensor bloqueado, estabilidad hidrostática TEOS-10 y saltos verticales), entrena sin fuga temporal una climatología robusta y un conjunto estratificado de modelos Isolation Forest sobre espacio de residuos, y soporta calibración de umbral con revisión experta (HITL). Produce tablas Apache Parquet etiquetadas bajo la escala primaria IOC/UNESCO, registros de trazabilidad e informes reproducibles consumidos por un módulo de evaluación científica y por un visor en Streamlit.

---

## Arquitectura del sistema

```mermaid
flowchart TD
    CNV["data/raw/**/*.cnv (inmutable, override IEO_CNV_DIR)"] --> GATE["Capa 0: validators/ingest_gate.py (quarantine=True)"]
    GATE -->|"Cabecera invalida"| QUAR["data/quarantine/ + reasons.json"]
    GATE -->|"Aceptado"| READ["CnvReader (bad_flag->NaN, downcast) + canonical_schema (ITS-68->ITS-90)"]
    READ --> DEDUP["ingest_manifest.py: cast_id canonico + deduplicacion + ingest_manifest.csv"]
    DEDUP --> CONTRACT["Capa 1 (resolucion nativa 1/2 dbar): radial_contract.py -> *.ctd_contract_native.parquet"]
    CONTRACT --> AUDIT2["Nivel 2 desacoplado: temporal_audit.json"]
    CONTRACT --> REGRID["vertical_regrid.py: regrid_to_2dbar -> *.ctd_canonical.parquet (malla comun 2 dbar)"]

    REGRID --> SPLIT["pipelines/split.py: particion cronologica 80/20 por campana YYYY-MM (split.json)"]

    SPLIT -->|"80 % campanas antiguas (train_paths)"| CLIM["climatology.py: data/climatology/ctd_clim.parquet"]
    SPLIT -->|"80 % campanas antiguas (sin fallos fisicos)"| FIT["anomaly.py: data/climatology/iforest_bundle.joblib"]
    CLIM --> FIT

    REGRID --> QC["Paso 02 en paralelo: pipelines/qc.py"]
    CLIM --> QC
    FIT --> QC
    THR["data/qc_calibration/threshold.json (opcional, ieo calibrate-qc)"] --> QC

    QC --> OUT["*_ctd_clean.parquet | *_ctd_anomalies.parquet | *_ctd_anomaly_audit.parquet"]
    OUT --> CONS["perfiles_all.ctd_clean.parquet | run_summary.json | RESUMEN_ULTIMA.html"]
    OUT --> CAND["outputs/reports/qc_candidates_*.csv"]
    CAND -.->|"Etiquetado experto (0/1)"| THR

    SPLIT -->|"20 % campanas recientes (test_paths)"| EVAL["monitoring/eval_iforest.py (solo inferencia, sin reentrenar)"]
    CLIM --> EVAL
    FIT --> EVAL
    EVAL --> EVALOUT["outputs/runs/RUN_ID/evaluation/ (sensibilidad + benchmark sintetico + auditoria)"]

    CONS --> APP["Visor Streamlit: run/app.py"]
```

---

## Capas de control de calidad

Las capas están encadenadas en serie: un fallo crítico en las puertas físicas asigna `qc_flag = 4` y excluye el registro tanto del entrenamiento como de la inferencia del modelo estadístico.

| Capa | Módulos principales (`src/ieo/`) | Qué evalúa | Salida / Efecto |
|---|---|---|---|
| **Capa 0 — Ingesta no destructiva, eras y deduplicación** | `validators/ingest_gate.py`, `io_handlers/cnv_reader.py`, `io_handlers/cnv_header.py`, `io_handlers/cnv_radial.py`, `pipelines/canonical_schema.py`, `pipelines/ingest_manifest.py` | Integridad de cabecera Sea-Bird (`quarantine=True` en producción, `quarantine=False` en preflight), reemplazo de `# bad_flag =` por `NaN`, recorte al *downcast* (primer máximo de presión), prioridad GPS `* NMEA Latitude/Longitude`, cascada de nombres por eras (`2004–2012`, `2013–2017`, `2018+`), conversión ITS-68 $\to$ ITS-90 ($T_{90} = T_{68}/1.00024$), `cast_id` canónico (`rcanYYYYMMstC<N>cast<XXX>`) y deduplicación por campaña conservando el lance de mayor `max_pressure_dbar`. | `data/raw/` permanece **inmutable**; rechazados copiados a `data/quarantine/`; trazabilidad en `ingest_manifest.csv`. |
| **Capa 1 — Contrato determinista en resolución nativa + armonización a 2 dbar** | `validators/radial_contract.py`, `validators/physical_gates.py`, `pipelines/vertical_regrid.py` | 5 pruebas QARTOD sobre **resolución vertical nativa** ($2\text{ dbar}$ en 2004–2012 con SBE 25 y $1\text{ dbar}$ desde 2013 con SBE 9): monotonicidad de presión (`qf_pressure`), rango bruto + cautela costera `S < 25` (`qf_gross_range`), *flatline* (`qf_flatline`), inversión de densidad TEOS-10 con `gsw` (`qf_density`) y picos QARTOD (`qf_spike`) $\to$ `qf_contract`. Aguas abajo, `regrid_to_2dbar` agrega a la malla común de **2 dbar** (`2, 4, 6... dbar`) excluyendo `qf_contract ∈ {4, 9}` del promedio y propagando la peor bandera QARTOD. | Parquet nativo auditado (`*.ctd_contract_native.parquet` / `perfiles_all.ctd_contract_native.parquet`), auditoría temporal Nivel 2 (`temporal_audit.json`) y tabla armonizada a 2 dbar (`*.ctd_canonical.parquet` / `perfiles_all.ctd_2dbar.parquet`) para ML y visor. |
| **Capa 2 — Climatología robusta y espacio de residuos** | `pipelines/split.py`, `pipelines/climatology.py`, `pipelines/qc_features.py` | Mediana y dispersión robusta ($1.4826 \cdot \text{MAD}$) calculadas solo sobre `train_paths` con respaldo jerárquico `station_bin_month -> station_bin_quarter -> radial_bin_month -> station_bin -> profile`. Vector de 6 variables: residuos con signo (`feat_t_res`, `feat_s_res`), gradientes verticales (`feat_grad_t`, `feat_grad_s`) e índice de picos QARTOD (`feat_spike_t`, `feat_spike_s`). | Tabla `ctd_clim.parquet` y matriz $X \in \mathbb{R}^{N \times 6}$ invariante a la estructura normal de la termoclina. |
| **Capas 3, 4 y 5 — Isolation Forest histórico, HITL y banderas** (el módulo independiente `monitoring/iforest_v2.py` — E2, partición por campañas, 4D y 6D — se describe en `docs/IF.md` y `docs/IFOREST_V2_EXPLICACION.md`; se ejecuta como paso opcional `04_iforest_v2` de `run/main.py` y el visor muestra sus lances prioritarios) | `monitoring/anomaly.py`, `monitoring/hitl.py`, `monitoring/qc_flags.py` | Un `IsolationForest(contamination="auto", max_samples="auto")` por estrato `radial|banda_profundidad` (con respaldo `radial|merged`) ajustado solo en `train_paths` (`offset_ == -0.5`). Inferencia por perfil mediante $S(x) = -\text{decision\_function}(x)$. Selección de 1 candidato máximo por lance distinto y calibración de umbral por índice $J$ de Youden. | Bundle `iforest_bundle.joblib`, CSV `qc_candidates_*.csv`, umbral `threshold.json` y separación en `ctd_clean`, `ctd_anomalies` y `ctd_anomaly_audit`. |

### Escala de banderas `qc_flag` (IOC/UNESCO 54, Vol. 3 — NERC L34)

Definida en `src/ieo/monitoring/qc_flags.py` con orden estricto de precedencia `9 > 4 > 3 > 2 > 1`. El código `0` no pertenece al vocabulario primario IODE L34; los niveles no evaluados reciben el código `2`.

| `qc_flag` | Etiqueta IODE | Criterio de asignación en el pipeline | Destino Parquet |
|---|---|---|---|
| `1` | `Good` | Supera las puertas físicas y presenta $S(x) < \text{threshold}$ (o régimen sin umbral calibrado y estrato evaluado). | `*.ctd_clean.parquet` |
| `2` | `Not evaluated` | Estrato `radial|banda` y respaldo `radial|merged` con menos de `min_rows_per_stratum` (`10`) muestras en `train`, o perfil sin variables suficientes. | `*.ctd_clean.parquet` (con bandera explícita) |
| `3` | `Questionable / suspect` | Supera pruebas críticas pero incumple una regla no crítica del contrato (salto vertical moderado). | `*.ctd_clean.parquet` (con bandera explícita) |
| `4` | `Bad` | Falla al menos una puerta física crítica de Capa 1 o alcanza $S(x) \ge \text{threshold}$ calibrado en Capa 4. | `*.ctd_anomalies.parquet` |
| `9` | `Missing data` | Fila sin profundidad utilizable o sin medidas simultáneas de temperatura y salinidad. | Excluido de `clean` y `anomalies` (registrado en `audit`) |

---

## Estructura del repositorio

La especificación matemática y funcional detallada de las capas de anomalías se encuentra en [`docs/IF.md`](docs/IF.md). Índices por directorio: [`src/README.md`](src/README.md), [`run/README.md`](run/README.md), [`docs/README.md`](docs/README.md) y [`data/demo_cnv/README.md`](data/demo_cnv/README.md).

```text
IEO-Orchestrator/
├── .github/workflows/ci.yml        # Integracion continua: ruff, pytest, pyright, pip-audit y bandit
├── conftest.py                     # Inserta src/ y run/ en sys.path para ejecucion directa de pytest
├── pyproject.toml                  # Configuracion de ruff y pyright (Python >= 3.11, sin empaquetado wheel)
├── pytest.ini                      # Configuracion de la suite de pruebas
├── requirements-dev.txt            # Dependencias de desarrollo y verificacion (pytest, ruff, pyright, gsw)
├── data/
│   ├── raw/                        # Origen inmutable de ficheros .cnv reales (2004-2025+, ignorado en Git)
│   ├── demo_cnv/                   # 4 ficheros .cnv sinteticos versionados para reproducibilidad
│   ├── cnv/                        # Respaldo legado de entrada .cnv si data/raw/ no existe (ignorado en Git)
│   └── quarantine/                 # Copias de ficheros rechazados por ingest_gate.py + reasons.json (ignorado en Git)
├── docs/
│   ├── CONTRATO.md                 # Especificacion normativa del Contrato de Datos (Nivel 1 y Nivel 2)
│   ├── INGESTA_CNV_PLAN.md         # Plan tecnico de ingesta por eras y armonizacion vertical a 2 dbar
│   ├── IF.md                       # Especificacion tecnica del modulo Isolation Forest y su evaluacion
│   ├── IFOREST_V2_EXPLICACION.md   # Explicacion en lenguaje llano de iforest_v2 y resultados reales (E2)
│   ├── visor_radiales.md           # Arquitectura de carga y visualizacion en Streamlit
│   ├── demo.md                     # Guia operativa de demostracion
│   ├── domain_catalog.md           # Catalogo de dominios y extension a nuevas campanas
│   ├── integracion_web_ieo.md      # Notas de despliegue e integracion institucional
│   └── metodologia_radiales_*.md   # Textos metodologicos por radial cargados dinamicamente por run/app.py
├── run/
│   ├── main.py                     # Punto de entrada de produccion del pipeline CTD
│   ├── app.py                      # Aplicacion interactiva Streamlit
│   ├── pipeline_runs.py            # Resolucion y carga de corridas Parquet para el visor
│   ├── viewer_presentation.py      # Componentes visuales del visor
│   ├── requirements.txt            # Dependencias de produccion (rangos compatibles)
│   └── requirements.lock.txt       # Pines exactos auditados por pip-audit
├── src/ieo/
│   ├── cli.py                      # Orquestador CLI: subcomandos `run` y `calibrate-qc`
│   ├── io_handlers/                # Lector Sea-Bird .cnv, parseo de cabeceras y clasificacion geografica radial
│   ├── validators/                 # Control previo (ingest_gate), contrato radial y puertas fisicas TEOS-10
│   ├── pipelines/                  # Esquema canonico, split 80/20, climatologia, features QC, cache y lote QC
│   ├── monitoring/                 # Bundle Isolation Forest, iforest_v2.py (E2, 4D/6D), flags IOC, calibracion HITL y eval_iforest.py
│   ├── catalog/                    # Catalogo de radiales Cantabrico/Galicia y estaciones canonicas
│   ├── execution/                  # Rutas de corrida, generacion de run_id y provenance SHA-256
│   ├── analysis/                   # Modelo armonico-tendencia (marcos_model) y serie mensual con holdout
│   ├── reports/                    # Informes HTML por paso, bitacora, RESUMEN_ULTIMA.html y figuras Plotly
│   └── visualization/              # Carga auxiliar de perfiles .cnv por radial
└── tests/                          # Suite unitaria e integracion (191 pruebas sobre datos sinteticos)
```

---

## Requisitos e instalación

- **Intérprete:** Python `3.11` o superior (probado en `3.11`, `3.12` y `3.14`).
- **Gestión de rutas (`sys.path`):** el proyecto no define sección `[project]` en `pyproject.toml` ni requiere `pip install -e .`. Tanto `python run/main.py` como `pytest` (vía `conftest.py`) añaden `src/` automáticamente. Para invocar módulos internos con `python -m ieo ...` se debe definir `PYTHONPATH=src`.
- **Requisito obligatorio `gsw` (TEOS-10):** `gsw` está declarado en `run/requirements.txt` y `requirements-dev.txt` y es obligatorio para las conversiones profundidad/presión (`gsw.p_from_z` / `gsw.z_from_p`) y el test de inversión de densidad potencial $\sigma_0$ en `radial_contract.py` (si falta `gsw`, se lanza `ImportError` explícito sin silenciar fallos).
- **Ejecución recomendada en Windows:** invocar directamente el intérprete del entorno virtual `.\.venv\Scripts\python.exe` (evita conflictos de `PATH` o políticas de ejecución de scripts en PowerShell).

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows (PowerShell, invocacion directa recomendada):
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r run/requirements.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

---

## Auditoría en frío e ingesta multi-era (`data/raw/`)

### 1. Ruta de datos crudos y auditoría local (`cnv_local.py`)

El directorio primario de entrada es **`data/raw/`** (completamente **inmutable**: el pipeline nunca mueve, edita ni renombra ficheros dentro de `data/raw/`). Si `data/raw/` no existe, `cnv_dir()` cae automáticamente a `data/cnv/`, o puede redirigirse explícitamente mediante la variable de entorno **`IEO_CNV_DIR`**.

Antes de lanzar el pipeline completo, puede ejecutarse **`cnv_local.py`** como herramienta de auditoría local en frío (solo lectura sobre `data/raw/`, utilizando únicamente la librería estándar de Python sin dependencias externas) para inventariar sensores, pasos verticales, *upcasts*, `bad_flag` y coordenadas:

```powershell
# Windows (PowerShell):
.\.venv\Scripts\python.exe src\cnv_local.py data/raw --csv outputs/cnv_audit_inventory.csv

# Linux / macOS:
python src/cnv_local.py data/raw --csv outputs/cnv_audit_inventory.csv
```

### 2. Cascada de formatos por eras y estrategia de resolución vertical

La ingesta unifica tres eras instrumentales de la serie histórica del Programa Radiales sin tocar los `.cnv` originales:

1. **Era `2018+` (`2018+_rcan`, SBE 9, $\Delta p = 1\text{ dbar}$, ITS-90):** `rcanYYYYMM[DD]st<R><N>cast<XXX>.cnv` (p. ej. `rcan202008stc2cast044.cnv`). El año 2018 cambia solo la **nomenclatura** de los ficheros.
2. **Era `2013–2017` y transición `2018` (`2013-2017_prefijo`, SBE 9, $\Delta p = 1\text{ dbar}$; dos lances de febrero y marzo de 2013 son SBE 25plus):** `<r><mes><st>[bis]<yy>[rt].cnv` (p. ej. `cmay2bis14.cnv`, `cdic113rt.cnv`, `cene218.cnv`).
3. **Era `2004–2012` estándar e invertida (`2004-2012_std` / `2004-2012_inv`, SBE 25, $\Delta p = 2\text{ dbar}$, ITS-68):** `<mes><yy>e<st>.cnv` (`ago09e2.cnv`) y `e<st><mes><yy>.cnv` (`e2dic09.cnv`).

El cambio de instrumento (SBE 25 → SBE 9) y de paso vertical (2 → 1 dbar) ocurre en **2013** (comprobado con las cabeceras y `vertical_step_dbar` de los 185 lances E2 desde 2004; ver `docs/IF.md` §10.1).

**Estrategia desacoplada de resolución vertical (nativa vs. 2 dbar):**
- **Contrato determinista en resolución nativa (`radial_contract.py`):** audita cada perfil tras el recorte de *downcast* en su paso original ($1\text{ dbar}$ o $2\text{ dbar}$) para no suavizar picos puntuales ni ocultar bloqueos de sensor, persistiendo las 6 banderas QARTOD intactas en `perfiles_all.ctd_contract_native.parquet`.
- **Malla común a $2\text{ dbar}$ para ML y visor (`regrid_to_2dbar`):** aguas abajo del contrato, los perfiles de $1\text{ dbar}$ se agregan por promedio a la malla común `2, 4, 6... dbar` (excluyendo del promedio filas con `qf_contract ∈ {4, 9}` y propagando la peor bandera QARTOD). Tanto Isolation Forest como el visor histórico (`run/app.py`) consumen esta malla homogénea de $2\text{ dbar}$, de modo que el ruido entre niveles consecutivos sea comparable entre épocas (`docs/IF.md` §10.2). El desplazamiento entre `train` y `test` medido en E2 es de profundidad máxima alcanzada y, sobre todo, de salinidad, no de ruido instrumental.

---

## Reproducibilidad con datos de demostración

### 1. Preparar datos de entrada y ejecutar el pipeline

Copiar los cuatro archivos sintéticos desde `data/demo_cnv/` hacia `data/raw/` (o apuntar `IEO_CNV_DIR=data/demo_cnv`) y lanzar el orquestador `run/main.py`:

**Windows (PowerShell):**
```powershell
New-Item -ItemType Directory -Force -Path data\raw | Out-Null
Copy-Item data\demo_cnv\*.cnv data\raw\ -Force
.\.venv\Scripts\python.exe run/main.py
```

**Windows (`cmd.exe`):**
```cmd
if not exist data\raw mkdir data\raw
copy /Y data\demo_cnv\*.cnv data\raw\
.venv\Scripts\python.exe run\main.py
```

**Linux / macOS:**
```bash
mkdir -p data/raw && cp data/demo_cnv/*.cnv data/raw/
python run/main.py
```

Al finalizar, la consola informa el identificador de corrida `outputs/runs/<run_id>` (por ejemplo, `outputs/runs/pipeline-20261213T173938Z-f7ba2522`).

**Variables de entorno opcionales vigentes:**
- `IEO_CNV_DIR`: ruta alternativa de lectura de ficheros `.cnv` (por defecto usa `data/raw/` si existe, con respaldo a `data/cnv/`).
- `IEO_PIPELINE_RADIAL`: acota la ejecución a una radial (`cudillero`, `gijon`, `santander`, `coruna`, `vigo`). Por defecto procesa todas.
- `IEO_FULL_REBUILD=1`: ignora la caché incremental (`outputs/artifact_cache/`) y recalcula ingesta y QC completos.
- `IEO_IF_N_ESTIMATORS`: número de árboles del bundle Isolation Forest (por defecto `150`).
- `IEO_IFOREST_V2`: paso `04_iforest_v2` (Cudillero E2, `docs/IF.md`). `4d` (por defecto): línea base 4D, escribe `outputs/runs/<run_id>/iforest_v2/`; `compare`: 4D y 6D más banco sintético y casos reales (más lento); `off`: lo omite. Si el run no tiene lances de E2 desde 2004 se omite con un aviso y no afecta al código de salida.
- `IEO_QC_WORKERS`: número de procesos paralelos en el paso 02.
- `IEO_REUSE_QC=0`: fuerza la reevaluación QC dentro del mismo directorio de corrida.
- `IEO_MAX_CNV`: limita el número de ficheros `.cnv` ingeridos para pruebas rápidas.
- `IEO_SAMPLING_YEAR_MIN` / `IEO_SAMPLING_YEAR_MAX`: acotan el rango de años admitido por el contrato radial.

### 1 bis. `iforest_v2` por separado y verificación del repositorio

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m ieo.monitoring.iforest_v2 --run-dir outputs\runs\<run_id>              # 4D y 6D + banco sintético
.\.venv\Scripts\python.exe -m ieo.monitoring.iforest_v2 --run-dir outputs\runs\<run_id> --variants 4d --no-benchmark
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pytest
```

Entorno reproducible: `python -m venv .venv` con Python 3.12 e `pip install -r run/requirements.lock.txt -r requirements-dev.txt`. Escala de puntuación única en todas las salidas: `decision_function = score_samples + 0,5` (anomalía si `< corte`; el corte teórico `0` equivale a `score_samples < -0,5`).

### 2. Ejecutar la evaluación científica sobre el bloque `test`

Opera únicamente sobre `test_paths` registrados en `<ruta_run>/split.json` empleando `ctd_clim.parquet` e `iforest_bundle.joblib` ajustados en `train_paths`, sin reentrenar:

**Windows (PowerShell):**
```powershell
$env:PYTHONPATH = "src"
python -m ieo.monitoring.eval_iforest --project-root . --run-dir outputs\runs\<run_id>
```

**Windows (`cmd.exe`):**
```cmd
set PYTHONPATH=src
python -m ieo.monitoring.eval_iforest --project-root . --run-dir outputs\runs\<run_id>
```

**Linux / macOS:**
```bash
PYTHONPATH=src python -m ieo.monitoring.eval_iforest --project-root . --run-dir outputs/runs/<run_id>
```

### 3. Calibrar el umbral de decisión con etiquetas de experto (HITL)

Una vez rellenada la columna `etiqueta_experto` (`1` = fallo instrumental, `0` = hidrografía real, con ejemplos de ambas clases) en `outputs/reports/qc_candidates_<run_id>.csv`:

```bash
# Linux / macOS (en Windows fijar antes PYTHONPATH=src como en el punto 2):
PYTHONPATH=src python -m ieo calibrate-qc outputs/reports/qc_candidates_<run_id>.csv --project-root .
```

El comando optimiza el índice $J$ de Youden, escribe `data/qc_calibration/threshold.json` e invalida automáticamente la huella `qc_fingerprint` de la caché incremental para la siguiente corrida.

### 4. Iniciar el visor interactivo

```bash
streamlit run run/app.py
```

### 5. Ejecutar la suite de pruebas automatizadas

```bash
# Windows (PowerShell):
.\.venv\Scripts\python.exe -m pytest tests/test_ingesta_fase1.py tests/test_ingesta_fase2.py -v

# Suite completa del repositorio (sin dependencia de datos reales):
.\.venv\Scripts\python.exe -m pytest
```

---

## Salida y artefactos

Todos los artefactos derivados están excluidos del control de versiones mediante `.gitignore`.

| Ruta | Archivo / Carpeta | Función técnica |
|---|---|---|
| `data/quarantine/` | `<ts>_<nombre>.cnv` + `reasons.json` | Custodia de ficheros que no superan `ingest_gate.py` junto con la causa estructurada del rechazo. |
| `data/climatology/` | `ctd_clim.parquet` | Tabla climatológica larga (mediana, $1.4826 \cdot \text{MAD}$, $n$) en 4 ámbitos calculada solo con `train_paths`. |
| `data/climatology/` | `iforest_bundle.joblib` | `TrainedIsolationForestBundle` serializado: modelos por estrato, medianas de imputación y percentiles de `train`. |
| `data/qc_calibration/` | `threshold.json` | Umbral calibrado de `anomaly_score` y métricas ($J$ de Youden, TPR, FPR) generados por `calibrate-qc`. |
| `outputs/runs/<run_id>/` | `ingest_manifest.csv` | Manifiesto de ingesta y deduplicación: `raw_path`, `canonical_cast_id`, `campaign_id`, `max_pressure_dbar`, `vertical_step_dbar` y `kept_after_dedup`. |
| `outputs/runs/<run_id>/` | `temporal_audit.json` | Alertas metrológicas desacopladas de Nivel 2 (saltos intercampaña y deriva instrumental Theil-Sen). |
| `outputs/runs/<run_id>/` | `provenance.json` | Huellas SHA-256 de ficheros fuente, versiones de librerías, plataforma y parámetros de ejecución. |
| `outputs/runs/<run_id>/` | `split.json` | Registro exacto de campañas `YYYY-MM` asignadas a `train_paths` (80 %) y `test_paths` (20 %). |
| `outputs/runs/<run_id>/` | `run_summary.json` | Estado final (`exit_code`), pasos completados, conteo de errores de contrato, anomalías e inventario por radial. |
| `outputs/runs/<run_id>/` | `logbook_<run_id>.html` | Bitácora HTML autocontenida de auditoría de la ejecución. |
| `outputs/runs/<run_id>/data/` | `perfiles_all.ctd_contract_native.parquet` | Perfiles deduplicados auditados por `radial_contract.py` en su **resolución nativa** (1 dbar / 2 dbar) con las 6 banderas QARTOD intactas. |
| `outputs/runs/<run_id>/data/` | `perfiles_all.ctd_2dbar.parquet` | Tabla consolidada post-contrato armonizada a **2 dbar** (`regrid_to_2dbar`). |
| `outputs/runs/<run_id>/data/` | `perfiles_all.ctd_clean.parquet` | Consolidado a **2 dbar** de niveles con `qc_flag` en `{1, 2, 3}` consumido de forma prioritaria por `run/app.py`. |
| `outputs/runs/<run_id>/data/` | `perfiles_all.ctd_anomalies.parquet` | Consolidado de niveles marcados con `qc_flag = 4` (puertas físicas o Isolation Forest calibrado). |
| `outputs/runs/<run_id>/data/` | `*_ctd_anomaly_audit.parquet` | Trazabilidad fila a fila por perfil: `qc_flag`, `qc_reason`, `anomaly_score`, `climatology_scope`, `stratum` y `top_features`. |
| `outputs/reports/` | `qc_candidates_<run_id>.csv` | Selección estratificada de los niveles con mayor `anomaly_score` (máximo 1 fila por lance distinto) para etiquetado HITL. |
| `outputs/` | `RESUMEN_ULTIMA.html` | Informe HTML de una página correspondiente siempre a la última corrida ejecutada (éxito o fallo). |
| `outputs/runs/<run_id>/evaluation/` | `sensitivity_thresholds.csv`, `synthetic_benchmark.csv`, `synthetic_summary.json`, `audit_top15_casts.csv`, `audit_control_25_clean_casts.csv` | Resultados de `eval_iforest.py` sobre `test_paths`: comparativa de cortes teóricos vs empíricos, inyección reproducible (`seed=42`) de fallos (`spikes`, `drift`, `decoupled_ts` $\times$ 3 severidades) y muestras de auditoría experta y control de falsos negativos. |

---

## Alcance y limitaciones

1. **Confidencialidad de los datos originales:** los perfiles CTD históricos del Programa Radiales pertenecen al IEO-CSIC y están sujetos a restricciones de distribución hasta su publicación oficial, por lo que `data/cnv/` se excluye del repositorio. Se distribuye en su lugar `data/demo_cnv/` con cuatro ficheros `.cnv` sintéticos en formato Sea-Bird (`01_happy_path_Gijon.cnv` [2019-03], `02_happy_path_Santander.cnv` [2019-04], `03_quarantine_broken.cnv` [cabecera inválida enviada a cuarentena] y `04_anomaly_stress_test.cnv` [2019-09, pico de `34.5 °C` a `50 m` marcado con `qc_flag = 4` por `density_inversion`]) exclusivamente para verificar el funcionamiento extremo a extremo.
2. **Evaluación científica sobre el conjunto de demostración:** al ejecutar `eval_iforest` sobre una corrida alimentada únicamente con los 4 ficheros de `data/demo_cnv/`, la partición cronológica asigna las campañas `2019-03` y `2019-04` a `train` y `2019-09` (`04_anomaly_stress_test.cnv`) a `test`. Dado que ese único lance de `test` contiene un fallo físico real en Capa 1, el selector de lances base limpios (`_clean_casts`) contabiliza `n_clean_casts_used = 0`: se generan completos `sensitivity_thresholds.csv` y `audit_top15_casts.csv`, mientras que `synthetic_summary.json` deja constancia explícita de la ausencia de lances limpios para inyección sintética. La evaluación cuantitativa completa (`PR-AUC`, `Precision`, `Recall` y `F1`) requiere una serie multi-campaña con lances limpios en el 20 % reciente (verificada de forma sintética en `tests/test_iforest_methodology.py`).
3. **Limitaciones operativas del prototipo (TRL 4):**
   - La ingesta opera por lotes sobre ficheros `.cnv` depositados localmente en `data/cnv/`, sin conexión directa en tiempo real a servidores de buque ni bases de datos institucionales.
   - En arranque en frío (mientras no exista `data/qc_calibration/threshold.json`), el Isolation Forest puntúa y ordena todos los niveles evaluados pero no asigna `qc_flag = 4` de forma autónoma, evitando imponer tasas arbitrarias de rechazo sin validación oceanográfica previa.
   - La comprobación hidrostática TEOS-10 requiere la librería compilada `gsw`; el visor interactivo `run/app.py` está orientado a la exploración de series mensuales en las radiales del norte peninsular (con vista inicial centrada en Gijón).
