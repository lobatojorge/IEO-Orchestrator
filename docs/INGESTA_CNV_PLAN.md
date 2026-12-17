# Plan técnico de ingesta `.cnv` — Radial de Cudillero (Estación 2)

> **Estado (2026-12-17):** ingesta cerrada (suite completa en verde, `ruff` a 0). Eras comprobadas con las cabeceras: SBE 25 a 2 dbar hasta 2012; SBE 9 a 1 dbar desde 2013. `iforest_v2.py` se ejecuta como paso opcional `04_iforest_v2` de `run/main.py`. `data/raw/`, `radial_contract.py` y `vertical_regrid.py` no se han modificado.

Este documento consolida la auditoría del módulo de ingesta de `IEO-Orchestrator`, los resultados del barrido local (`cnv_local.py`) sobre los 676 ficheros reales en `data/raw/` y la hoja de ruta por fases para alimentar `radial_contract.py` e `iforest_v2.py` (`IF.md`) sin corrupción silenciosa de datos.

---

## 1. Alcance del TFM, ruta de datos y estrategia por fases

* **Ámbito:** Radial de Cudillero — Estación 2 ($\approx 43^\circ 42'\,\text{N},\; 6^\circ 09'\,\text{W}$, profundidad típica $\approx 100\text{--}140\text{ dbar}$).
* **Ruta de origen inmutable:** `data/raw/` (alinear `cnv_dir()` / configuración de ingesta para leer desde `data/raw/` sin mover ni renombrar ficheros originales).

### Resumen de la auditoría empírica (`cnv_local.py` sobre `data/raw/`)

* **Total ficheros:** 676 (`.cnv` en minúsculas, 0 vacíos, 0 sin `*END*`).
* **Candidatos Cudillero Estación 2:** 203 lances (`2018+`: 41 | `2004–2017`: 149 | `<2004`: 13 | sin año: 0). *Nota (comprobada con cabeceras y manifiesto): el cambio SBE 25 → SBE 9 y de 2 a 1 dbar ocurre en 2013, no en 2018; 2018 solo cambia el nombre de los ficheros `rcan`.*.
* **Canales homogéneos:** temperatura únicamente `t068c` (101) y `t090c` (102); presión únicamente `prsm` (104) y `prdm` (99); **100 % incluyen salinidad (`sal00`)** (no se requiere derivación desde conductividad).
* **Resolución vertical:** mitad exacta a **2 dbar** (103) y mitad a **1 dbar** (100).
* **Incidencias confirmadas:** 197/203 traen *upcast*, 49/203 contienen `bad_flag` (`-9.990e-29`), 9 meses tienen lances duplicados y 10 lances presentan errores de coordenadas introducidas a mano (`** Latitude/Longitude`).

### Hoja de ruta por fases

1. **Fase 1 (Base estable — Era 2018+, SBE 9):** corregir los bugs críticos del módulo de ingesta, recortar *downcast*, priorizar NMEA en coordenadas y dejar el pipeline extremo a extremo funcionando sobre los `.cnv` modernos (`rcanYYYYMMstC2castXXX.cnv`, 1 dbar, ITS-90).
2. **Fase 2 (Extensión histórica — 2004–2017: SBE 25 hasta 2012 y SBE 9 desde 2013):** incorporar las **Tareas 1 y 2** (parser de nombres por eras incluyendo el año mixto 2018 como `cene218.cnv`, `Cruise: cudi`, conversión ITS-68 $\to$ ITS-90, homogeneización vertical `regrid_to_2dbar` y deduplicación por campaña).
3. **Fase 3 (Opcional — Era pre-2004):** solo si hay margen de tiempo en el TFM (presenta desfases severos de reloj SBE, p. ej. `apr96.cnv` con `year=1986`).
4. **Documentación:** actualizar los `README` del repositorio para documentar el uso de `cnv_local.py` y la ruta `data/raw/`.

---

## 2. Bugs críticos detectados en el código actual (Bloqueantes para Fase 1)

1. **Ignorado de `# bad_flag =` en `cnv_reader.py` (afecta a 49/203 lances):**
   * Los `.cnv` usan `# bad_flag = -9.990e-29`. Actualmente se lee como `float` válido; en temperatura pasa `qf_gross_range` como `0.0 °C` (`PASS = 1`) en lugar de `MISSING = 9`.
   * **Acción:** parsear `# bad_flag =` de la cabecera y reemplazar cualquier coincidencia (con tolerancia relativa) por `NaN`/`None`.
2. **Recorte de *downcast* ausente en `cnv_reader.py` (afecta a 197/203 lances):**
   * Casi todos los perfiles (tanto SBE 25 como SBE 9) contienen bajada y subida en el mismo `.cnv`. Sin recorte, el 50 % de cada lance falla `qf_pressure` ($\Delta p \le 0 \to \text{Flag } 4$).
   * **Acción:** recortar al *downcast* (hasta el índice del primer máximo de `pressure_dbar`) durante la ingesta.
3. **Precedencia y parseo de coordenadas en `cnv_radial.py` (afecta a 9/10 sospechosos geo, incluidos 3 de Fase 1):**
   * Hoy `** Latitude/Longitude` (tecleado a mano) pisa a `* NMEA Latitude/Longitude` (GPS), provocando longitudes positivas (`+6.15°` por olvidar la `W` en `rcan202008stc2cast044.cnv`, `rcan202201stc2cast002.cnv`, etc.) y formatos sin espacio (`4341.96`, `609.0` en `rcan201904stc2cast017.cnv`).
   * **Acción:** invertir precedencia para usar **primero `* NMEA`** (si existe y es válido) y dejar `** Latitude/Longitude` como respaldo; soportar coma decimal, hemisferio `O`, grados negativos y formato `DDMM.MM` sin espacio.
4. **Corrupción de años en `year_from_filename_stem()` (`cnv_header.py`):**
   * El *fallback* `_FILENAME_TAIL_YEAR_RE = r"(\d{2})$"` captura los dos últimos dígitos de `cast018` y cambia el año real si no hay carpeta `AAAA/`.
   * **Acción:** eliminar ese *fallback* ciego, extraer el año solo con patrones explícitos por era y restringir `year_from_path_segments()` a la ruta relativa bajo `data/raw/`.
5. **Efecto secundario de cuarentena en `cnv_preflight.py`:**
   * `evaluate_file()` copia físicamente ficheros a `data/quarantine/` en cada escaneo.
   * **Acción:** añadir `quarantine: bool = False` en `evaluate_file()` para que el preflight sea de solo lectura.

---

## 3. Otros huecos de robustez a corregir

* **Ruta de entrada:** permitir que `cnv_dir()` apunte a `data/raw/` (por defecto o vía configuración/variable de entorno).
* **Sensores y columnas Sea-Bird (`ingest_gate.py` y `canonical_schema.py`):**
  * Unificar listas de candidatos entre `ingest_gate.py`, `canonical_schema.py` y `load_radial_cnv_profiles.py`.
  * Añadir `t190c`, `sal11`, `prm` y `times` (`timeS`).
  * Eliminar `sigma0` / `sigma-theta` / `sigma_theta` de `_PROF_CANDIDATES` en `ingest_gate.py`.
* **Lectura de cabeceras largas y mayúsculas:**
  * Subir `max_header_lines` de `200` a `1000` en `cnv_radial.py` y `parse_cnv_station_number_from_path()`.
  * Hacer el escaneo insensible a mayúsculas (`.cnv` y `.CNV`).
* **Filtro de radial y estación (`cnv_radial.py` y `cnv_header.py`):**
  * Añadir `"cudi"` a `_CRUISE_KEYWORDS` y `"c": RADIAL_ID_CUDILLERO` a `_PREFIX_TO_RADIAL`.
  * **Regla explícita:** nunca usar la carpeta `Gijon` dentro de `* FileName =` para inferir radial (corresponde al Centro Oceanográfico de Gijón).
  * Reportar en `cnv_preflight.py` ficheros sin `station`, sin `start_time` y sin salinidad.
* **Validación cruzada física (detector de errores de etiquetado):**
  * Verificar que todo candidato a **Cudillero Estación 2** caiga en torno a $43.70^\circ\,\text{N},\; -6.15^\circ\,\text{W}$ con presión máxima en $\approx 70\text{--}170\text{ dbar}$.
  * *Casos reales ya localizados para auditar en Fase 2:* `CNV_2009/ago09e2.cnv` (`maxP=1386 dbar` con coords de E2), `Cudillero_2013-23/2013/csep213rt.cnv` (`lon=-7.6342`, posible errata manual) y `Cudillero_2013-23/2014/cmay2bis14.cnv` (`maxP=2.0 dbar`, lance abortado).

---

## 4. Especificación de Tareas 1 y 2 (Fase 2)

### Tarea 1: Parser de nombres por eras + diccionario de excepciones

Implementar una cascada de 4 expresiones regulares en `cnv_header.py` (de más específica a más general), reservando un JSON externo únicamente para nombres corruptos:

1. **Era 2018+:** `^r(?:ad)?can(?P<yyyy>\d{4})(?P<mm>\d{2})(?P<dd>\d{2})?st(?P<rad>[a-z])(?P<st>\d+)cast?(?P<cast>\d+)`
2. **Era 2013–2017 (y principios de 2018):** `^(?P<rad>[cgsv])(?P<mon>ene|feb|mar|abr|apr|may|jun|jul|ago|aug|sep|oct|nov|dic|dec)(?P<st>\d)(?:bis)?(?P<yy>\d{2})`
3. **Era 2004–2012 estándar:** `^(?P<mon>ene|feb|mar|abr|apr|may|jun|jul|ago|aug|sep|oct|nov|dic|dec)(?P<yy>\d{2})e(?P<st>\d+)`
4. **Era 2004–2012 invertido:** `^e(?P<st>\d+)(?P<mon>ene|feb|mar|abr|apr|may|jun|jul|ago|aug|sep|oct|nov|dic|dec)(?P<yy>\d{2})`

### Tarea 2: Identificador canónico (`cast_id`) y deduplicación por campaña

* **Inmutabilidad:** no renombrar los `.cnv` originales en `data/raw/`. Generar `rcanYYYYMMstC2castNNN` como columna `cast_id` en el Parquet canónico (asignando `cast001`, `cast002`… ordenados por fecha cuando no exista número de lance pre-2018).
* **Manifiesto de auditoría (`ingest_manifest.parquet` / `.csv`):** registrar `raw_path`, `canonical_cast_id`, `campaign_id`, `radial_id`, `station`, `start_time_iso`, `vertical_step_dbar`, `max_pressure_dbar` y `kept_after_dedup`.
* **Deduplicación (perfil más profundo por campaña):** agrupar por `campaign_id` explícito (`RADCANYYYYMM` en 2018+) o, en lances pre-2018 sin código de campaña, por ventana temporal corta ($\le 7\text{ días}$ dentro de la misma estación), conservando el lance con mayor `max_pressure_dbar`.

---

## 5. Decisiones científicas y arquitectura de resolución vertical

1. **Conversión ITS-68 $\to$ ITS-90:** al detectar `t068C` / `t068`, convertir a ITS-90 ($T_{90} = T_{68} / 1.00024$) en `canonical_schema.py` para garantizar homogeneidad física y compatibilidad con `gsw` (TEOS-10).
2. **Arquitectura desacoplada de resolución vertical (1 dbar vs. 2 dbar):**
   * **Capa 1 — Ingesta + *downcast* $\to$ `radial_contract.py` (resolución nativa):** el QC determinista audita cada lance en su paso de presión original (2 dbar en 2004–2012 y 1 dbar desde 2013) para no suavizar picos puntuales ni ocultar fallos de sensor.
   * **Capa 2 — Armonización `regrid_to_2dbar` (post-contrato):** función intermedia independiente que lleva los perfiles de 1 dbar a la malla común de 2 dbar (`2, 4, 6... dbar`) mediante promediado (nunca interpolando 2 dbar $\to$ 1 dbar), excluyendo del promedio los niveles con `qf_contract ∈ {4, 9}` y propagando la peor bandera QARTOD al nivel agregado.
   * **Capa 3 — Consumo aguas abajo (`iforest_v2.py` y visor histórico):**
     * En **Fase 1** (solo 2018+), todos los perfiles están a 1 dbar y `iforest_v2.py` puede operar en 1 dbar nativo.
     * En **Fase 2** (al combinar 2004–2017 y 2018+), tanto `iforest_v2.py` como el visor consumen la tabla armonizada a **2 dbar** para que el ruido entre niveles sea comparable entre épocas (comprobado: `docs/IF.md` §10.2). El desplazamiento medido entre `train` y `test` en E2 es de profundidad y de salinidad, no de ruido instrumental.

---

## 6. Prompt acotado para ejecutar la Fase 1 en Antigravity

> Lee `docs/INGESTA_CNV_PLAN.md` y ejecuta **exclusivamente la Fase 1** (secciones 2 y 3). Restringe tus cambios únicamente a: `ingest_gate.py`, `cnv_preflight.py`, `cnv_header.py`, `cnv_reader.py`, `cnv_radial.py`, `canonical_schema.py`, la resolución de ruta `data/raw` en `data_paths.py` (si aplica) y sus tests unitarios. No modifiques `radial_contract.py`, `iforest_v2.py` ni renombres ficheros en `data/raw/`.
>
> Requisitos obligatorios:
>
> 1. Parsear `# bad_flag =` en `cnv_reader.py` y convertir coincidencias a `NaN`/`None`.
> 2. Recortar al *downcast* (hasta el primer máximo de `pressure_dbar`) en `cnv_reader.py`.
> 3. En `cnv_radial.py`, priorizar `* NMEA Latitude/Longitude` sobre `** Latitude/Longitude` y corregir `_parse_lat_lon_deg()` para coma decimal, hemisferio `O`, grados negativos y formato `DDMM.MM` sin espacio (como `4341.96`).
> 4. Eliminar el fallback `(\d{2})$` en `year_from_filename_stem()` y restringir `year_from_path_segments()` a la ruta relativa bajo `data/raw/`.
> 5. Añadir `quarantine: bool = False` en `evaluate_file()` y usarlo en `cnv_preflight.py`.
> 6. Subir `max_header_lines` a `1000`, añadir `t190c`/`sal11`/`prm`/`times`, eliminar `sigma0` de `_PROF_CANDIDATES`, añadir `"cudi"` y `"c"` a `cnv_radial.py` y soportar `.cnv`/`.CNV`.
> 7. Escribir tests `pytest` que cubran estos 6 puntos (incluyendo un caso `bad_flag`, un caso con *upcast* y un caso `NMEA` vs `** Longitude` sin `W` / `DDMM.MM`) y verificar que pasan en verde.