# Especificación técnica: Módulo de Detección de Anomalías (`Isolation Forest`)

Este documento define el contrato funcional, matemático y de pruebas que debe cumplir el módulo de *Isolation Forest* (`iforest_v2.py`) del repositorio `IEO-Orchestrator`. Sirve como referencia única de verdad entre el código y el apartado 3.3.2 de la memoria del TFM.

---

## 1. Contrato de entrada y salida (Integración con el pipeline)

* **Entrada:** Registros CTD procedentes de perfiles que han superado `ingest_gate.py`, `cnv_reader`, `radial_contract.py` (en resolución nativa) y la armonización vertical `regrid_to_2dbar` (`vertical_regrid.py`) a malla común de 2 dbar (formato Apache Parquet / Polars `DataFrame`).
* **Precondición de columnas mínimas:** `campaign_id` (o identificador único de campaña/fecha), `cast_id` (identificador único de lance), `station` ($e$), `timestamp` (para extraer mes $m$ y trimestre), `pressure` ($p$, en dbar), `temperature` ($T$, en $^\circ\text{C}$) y `salinity` ($S$, en PSU).
* **Correspondencia con el Parquet real (`perfiles_all.ctd_2dbar.parquet`):** `pressure` = `pressure_dbar`, `temperature` = `temperatura_c`, `salinity` = `salinidad_psu`, `timestamp` = `fecha` (idéntica a `start_time_iso` del manifiesto en las 11 462 filas auditadas), `station` = `estacion` (texto en el Parquet; el módulo lo convierte a entero). `start_time_iso` y `year` no están en el Parquet: se obtienen uniendo `cast_id` con `canonical_cast_id` de `ingest_manifest.csv`. `month`, `quarter` y `split` se derivan dentro del módulo.
* **Salida obligatoria (compatibilidad con `main.py` y Streamlit):**
  * Tabla de anomalías / auditoría (`_ctd_anomalies` o equivalente actual) añadiendo las columnas: `score_samples`, `decision_function`, `is_anomaly` (`-1` / `+1`), `split` (`train` / `test`) y las 4 variables derivadas.
  * Resumen estructurado en JSON con: métricas del análisis de sensibilidad, listado de los 10–15 lances prioritarios para revisión experta y muestra aleatoria de control (20–30 lances válidos).
  * *(Nota previa a programar: verificar el esquema exacto de columnas que lee actualmente Streamlit para no romper el visor).*

---

## 2. Preprocesamiento vertical

1. **Solo bajada (*downcast*) y armonización post-contrato a $\Delta p = 2\text{ dbar}$:**
   * El contrato determinista (`radial_contract.py`) evalúa previamente cada perfil en su **resolución vertical nativa** ($2\text{ dbar}$ hasta 2012 con SBE 25 y $1\text{ dbar}$ desde 2013 con SBE 9; ver §10.1: el cambio es de **2013**, no de 2018, que solo cambia el nombre de los ficheros `rcan`) para no suavizar picos puntuales ni enmascarar fallos físicos de sensor.
   * Aguas abajo del contrato y **antes** de `iforest_v2.py`, se aplica la armonización $1\text{ dbar} \to 2\text{ dbar}$ (`regrid_to_2dbar` en `vertical_regrid.py`), operando exclusivamente sobre perfiles en fase de bajada promediados a la malla común regular de presión ($\Delta p = 2\text{ dbar}$: `2, 4, 6... dbar`, nunca interpolando $2\text{ dbar} \to 1\text{ dbar}$), ordenados de forma estrictamente creciente por `pressure` dentro de cada `cast_id`. Esto evita que el paso vertical de 1 dbar frente a 2 dbar sea una diferencia entre épocas: tras armonizar, el ruido entre niveles consecutivos es estable entre épocas (§10.2). **No** elimina el desplazamiento de profundidad ni el de salinidad descritos en §10.2 y §10.4. *Nota:* `regrid_to_2dbar` promedia todas las filas del lance que el contrato conserva; no recorta la bajada. En E2 solo el lance `rcan201206stC2cast001` (fichero crudo sin *binavg*, con *soak* en superficie y 178 rebotes de presión durante la bajada) lo pone de manifiesto, y se excluye (§2.3).
2. **Tratamiento de bandera `9` heredada en tramos de 2 dbar con $T$ y $S$ finitos:**
   * Durante `regrid_to_2dbar`, las filas con `qf_contract ∈ {4, 9}` se excluyen del cálculo del promedio del tramo, pero el nivel agregado propaga la peor bandera QARTOD (`4 > 3 > 9 > 2 > 1`). Por ello, si un tramo de $2\text{ dbar}$ combina una celda válida (`Flag 1`, con $T$ y $S$ finitos) y una celda ausente (`Flag 9`), el tramo resultante posee **$T$ y $S$ finitos** pero hereda `qf_contract == 9`.
   * En la tabla armonizada a $2\text{ dbar}$, **`iforest_v2.py` no debe descartar filas que tengan $T$ y $S$ finitos aunque el tramo agregado herede una bandera `9` por combinación de celdas** (únicamente se excluyen del ajuste/inferencia las filas con `qf_contract == 4` o aquellas donde $p$ o $T$ sean realmente `NaN`/`null` tras la agregación).
   * **Dato real (E2, `pipeline-20261216T143522Z-67e2974a`):** este caso no aparece en E2 (0 filas con `qf_contract == 9` y T y S finitos; las 652 filas con `9` tienen T y S nulos y `n_samples_in_bin == 1`). Sí aparece 2 veces en el Parquet completo (otras estaciones), por lo que la regla se mantiene y se cubre con un test sintético. Lo que sí ocurre en E2 es el caso paralelo con `4`: 127 filas con `qf_contract == 4` y T y S finitas (53 del lance excluido de §2.3 y 74 de tramos que mezclan una celda mala y una buena). La especificación las excluye; se descartan 74 filas con dato válido, decisión conservadora y documentada.
   * **Filtro de finitud:** se usa `is_finite()` (con `null` tratado como falso) sobre `pressure`, `temperature` y `salinity`, no solo `is_null()`: el Parquet contiene 2 `NaN` en salinidad con `qf_contract` 1 y 3 que `is_null()` no detecta (§10.3).
3. **Saneamiento de la entrada (orden de aplicación):**
   * Lance excluido a mano con motivo trazado: `rcan201206stC2cast001` (`E2jun2012.cnv`; §10.3).
   * Presión, T o S no finitas.
   * `qf_contract == 4`.
   * Corte batimétrico de estación `MAX_STATION_PRESSURE_DBAR = 160.0` dbar (los lances reales de E2 llegan a ~148 dbar). Descarta la fila aislada a 1386 dbar de `ago09e2.cnv`, que el rango global del contrato no marca (§10.3).
   * Resultado sobre el run auditado: 11 462 filas y 185 lances de entrada; 10 452 filas, 184 lances y 184 campañas usables.
4. **Sin modificación del dato armonizado:** El módulo nunca elimina ni sobrescribe $T$ o $S$; únicamente añade puntuaciones y banderas de auditoría.

---

## 3. Partición temporal anti-leakage

* **División cronológica por campañas completas:** Ordenar las campañas (`campaign_id`) por fecha.
  * **Train (80 %):** El 80 % de las campañas más antiguas.
  * **Test (20 %):** El 20 % de las campañas más recientes.
* **Resultado real:** 184 campañas usables = 147 de train (hasta 2018-04-26) y 37 de test (desde 2018-05-04). Train mezcla, por tanto, SBE 25 (2004–2012), SBE 25plus/SBE 9 (2013) y SBE 9 (2013–2018); test es solo SBE 9.
* **Regla estricta de no fuga (*zero data leakage*):** Tanto la tabla de climatología (medianas y $\text{MAD}$) como el ajuste del modelo (`.fit()`) se calculan **exclusivamente sobre `train`**. El conjunto `test` solo se transforma y evalúa proyectando las estadísticas de `train`.

---

## 4. Climatología robusta y respaldo jerárquico (*fallback*)

### 4.1. Estratos de presión ($p_{\text{bin}}$)
Siguiendo el criterio de resolución variable del *World Ocean Atlas 2023*:
* $0 \le p < 100\text{ dbar}$: tramos de **5 dbar**.
* $100 \le p < 500\text{ dbar}$: tramos de **25 dbar**.
* $p \ge 500\text{ dbar}$: tramos de **50 dbar**.

### 4.2. Respaldo jerárquico (calculado solo sobre `train`)
Para cada variable ($T$ y $S$), calcular `mediana` y `MAD` con respaldo en tres niveles:
1. **Nivel 1 (mensual):** Agrupación por `(station, month, p_bin)` si $n \ge 15$.
2. **Nivel 2 (trimestral):** Si $n < 15$, usar `(station, quarter, p_bin)` si $n \ge 6$.
3. **Nivel 3 (anual):** Si aún $n < 6$, usar `(station, p_bin)`.

### 4.3. Suelo del MAD
Si el MAD de una celda es menor que la resolución nominal del CTD (0,001 °C y 0,001 PSU) se usa esa resolución como MAD: sin suelo, una celda con valores casi idénticos convertiría una diferencia de milésimas en un residuo enorme. Resultado real en train: MAD mínimo 0,0 en celdas con pocos datos; el suelo se activa en **1 de 8 053 filas** de train (la única fila que cae en una celda anual con 1 dato), y en ninguna fila de test.

*(Implementación recomendada en Polars: tres `.group_by()` independientes sobre `train` y proyección mediante `join` + `pl.coalesce()`).*

---

## 5. Ingeniería de características

Línea base **4D** (`IF.md` original): $\mathbf{x}_i = (T_{\text{res}}, S_{\text{res}}, G_T, \text{Spike}_T)$. Variante **6D**, seleccionable por parámetro: añade $G_S$ y $\text{Spike}_S$. Ambas se ejecutan y se comparan (§10.5).

1. **Residuo robusto de temperatura:**
   $$T_{\text{res}, i} = \frac{T_i - \text{mediana}(T_{e,m,p})}{1{,}4826 \cdot \max(\text{MAD}(T_{e,m,p}),\, 0{,}001) + \varepsilon}, \quad \varepsilon = 10^{-6}$$
   Se conserva el signo del numerador.
2. **Residuo robusto de salinidad** ($S_{\text{res}}$): igual, con suelo de MAD de 0,001 PSU.
3. **Gradiente vertical** ($G_T$, $G_S$) con la distancia real en presión entre niveles, usando solo vecinos a $\Delta p \le 4\text{ dbar}$:
   * Diferencia hacia atrás $G_i = (x_i - x_{i-1})/(p_i - p_{i-1})$ si el nivel anterior está a $\le 4$ dbar.
   * Si no (primer nivel del lance o hueco previo): diferencia hacia delante $(x_{i+1}-x_i)/(p_{i+1}-p_i)$ si el siguiente está a $\le 4$ dbar.
   * Si ninguno está a $\le 4$ dbar (nivel aislado): **no se calcula** y la fila no se puntúa. Nunca se rellena con 0, porque un 0 en plena termoclina sería un gradiente físico falso.
4. **Índice de picos** ($\text{Spike}_T$, $\text{Spike}_S$): $\text{Spike}_i = |x_i - \hat{x}_i| - |x_{i+1}-x_{i-1}|/2$, con $\hat{x}_i$ la interpolación lineal ponderada por la distancia en presión a los vecinos ($\hat{x}_i = x_{i-1} + (x_{i+1}-x_{i-1})\,\Delta p_{-}/(\Delta p_{-}+\Delta p_{+})$; con vecinos equidistantes es la media, igual que QARTOD).
   * Primer y último nivel del lance: `0.0` (no existen dos vecinos).
   * Nivel interior con un vecino a $> 4$ dbar: no se calcula y la fila no se puntúa.
   * **Cifras reales (E2):** 6 niveles sin gradiente, 146 niveles interiores sin pico, en 49 lances. Son huecos creados al retirar filas `qf == 4` o no finitas; 149 filas (1,4 %) quedan sin puntuar. Otras 80 filas con hueco de 4 dbar sí se calculan con su distancia real.

---

## 6. Configuración del modelo y puntuaciones

* **Modelo:** `sklearn.ensemble.IsolationForest` con hiperparámetros fijos:
  * `n_estimators=100`
  * `max_samples=256`
  * `contamination="auto"` (garantiza `offset_ == -0.5`)
  * `random_state=42`
  * `n_jobs=-1`
* **Entrenamiento:** `model.fit(X_train)` exclusivamente sobre las 4 características del bloque `train`.
* **Escala única de puntuación (la usan todas las salidas, tablas y documentos):** `decision_function = score_samples + 0,5` (porque `offset_ = -0,5`). Una fila es anomalía si `decision_function < corte`.
  * **Corte teórico** (Liu et al., `contamination="auto"`): `decision_function < 0`, que equivale a `score_samples < -0,5`. Marca el 7,1 % (4D) y el 7,8 % (6D) de las filas de *train* puntuables: es un corte genérico, no calibrado para esta serie.
  * **Corte calibrado:** percentil 1 de `decision_function` en *train* (−0,169 en 4D y −0,160 en 6D; equivale a `score_samples` −0,668 y −0,660). Por construcción marca el 1,0 % de *train* y, sin reentrenar, el 1,1 % (4D) y 1,2 % (6D) de *test*; no infla las tasas por profundidad (§10.2).
  * Uso operativo: el ranking de lances para revisión experta usa el valor mínimo de `decision_function` por lance y no depende del corte; el corte solo decide cuántas filas se marcan.
* **Inferencia:** Calcular `score_samples(X)` ($\in [-1, 0)$), `decision_function(X)` (`score_samples - offset_`) y etiqueta binaria (`-1` si `decision_function < 0`, `+1` en caso contrario).

---

## 7. Análisis de sensibilidad y priorización experta

1. **Análisis de sensibilidad (sin reentrenar):**
   * Usando el vector `decision_function(X_train)`, calcular los umbrales correspondientes a los percentiles **0,5 %, 1 %, 1,5 % y 5 %** (la salida incluye también su equivalente en `score_samples`).
   * Evaluar sobre `decision_function(X_test)` cuántas filas y qué porcentaje quedan por debajo de cada percentil frente al umbral teórico constante `0` (≡ `score_samples < -0,5`).
2. **Priorización *human-in-the-loop* (sobre `test`):**
   * Agrupar por `cast_id`, tomar el valor mínimo de `decision_function` de cada lance y exportar los **10 a 15 lances distintos** con peor puntuación para revisión visual del IEO.
   * Exportar en paralelo una **muestra aleatoria de control de 20 a 30 lances** clasificados íntegramente como válidos (`+1`) para acotar falsos negativos.
   * *Resultado real:* con el corte teórico (`decision_function < 0`) solo 10 lances de test (4D) y 9 (6D) no tienen ninguna fila marcada, porque ese corte marca el 13,9 % (4D) y el 9,2 % (6D) de las filas de test. La muestra de 25 lances se obtiene con el corte del percentil 1 de train (`audit_control_casts_p1_*.csv`: 25 lances en 4D y 24 en 6D).

---

## 8. Evaluación científica (Banco sintético y comparativa)

* **Lances base:** lances de `test` sin ninguna fila `qf_contract == 4`, con T y S finitas en todos los niveles y al menos 40 niveles (se admite `qf == 3`). El criterio no depende de lo que opine el modelo. Resultado real: 23 lances base y 13 878 filas inyectadas. Un criterio más estricto (todas las filas con `qf == 1`) deja un solo lance, porque el *flatline* marca como sospechoso (`3`) casi cualquier perfil con capa homogénea.
* **Inyección controlada (3 fallos $\times$ 3 severidades):**
  1. *Spikes* puntuales en $T$ o $S$.
  2. Deriva gradual (*drift*) acumulada.
  3. Anomalías desacopladas de $T$ y $S$ dentro de los rangos globales del contrato.
  * *Severidades:* leve, moderada y severa = 2, 4 y 7 veces la dispersión local $1{,}4826\cdot\text{MAD}$ de la climatología de train. Etiqueta positiva: fila desplazada $\ge 1$ dispersión local. *Spikes*: 4 niveles por lance (2 en T, 2 en S). *Drift*: rampa lineal en T desde un nivel intermedio hasta el fondo. *Desacoplada*: bloque de 4 niveles con T $+k\sigma$ y S $-k\sigma$ a la vez.
  * "Solo `radial_contract.py`" se evalúa llamando a `evaluate_level1_arrays` sobre las series inyectadas (marca = `qf_contract` 3 o 4). "IF" marca con `decision_function < 0`.
* **Métricas:** `PR-AUC`, `Recall` por tipo de fallo y severidad, `Precision` y `F1`.
* **Comparativa en paralelo (3 vías):**
  1. Solo `radial_contract.py`.
  2. Solo `Isolation Forest`.
  3. Sistema híbrido completo (`radial_contract.py` + `Isolation Forest`).

---

## 9. Pruebas unitarias obligatorias (`pytest`)

El archivo `tests/test_iforest_v2.py` supera estas 4 verificaciones sobre un *toy dataset* (y 6 más, abajo) y otros tests de integración (`tests/test_iforest_v2_integration.py`). **Integración:** `run/main.py` ejecuta el módulo como paso opcional `04_iforest_v2` (`IEO_IFOREST_V2` = `4d` por defecto, `compare` o `off`) y el visor (`run/app.py`) lee `iforest_v2/iforest_v2_summary.json` y `audit_top15_casts_<variante>.csv` en un panel de solo lectura; no modifica ninguna columna que ya leía el visor.

1. **`test_no_data_leakage`:** Alterar drásticamente un valor en el bloque `test` y verificar que ni la climatología (`mediana`, `MAD`) ni las puntuaciones de `train` varían.
2. **`test_climatology_fallback`:** Comprobar que una celda con $n = 10$ usa el nivel trimestral y una celda con $n = 4$ usa el nivel anual.
3. **`test_vertical_edges_no_nans`:** Comprobar que la primera y última fila de cada lance no producen `NaN` ni `inf` en $G_T$ ni en $\text{Spike}_T$.
4. **`test_offset_and_ranking_invariance`:** Verificar que `model.offset_ == -0.5` y que el orden relativo de los lances más anómalos permanece idéntico bajo todos los percentiles del análisis de sensibilidad.

Pruebas añadidas: bandera `9` heredada con T y S finitas se conserva, y `NaN`/`null` se descartan (`.is_finite()`); corte de 160 dbar y lance excluido a mano; huecos interiores con distancia real en presión (sin ceros inventados); partición cronológica por campañas completas; suelo del MAD; variantes 4D y 6D con `decision_function == score_samples + 0.5`.

---

## 10. Hallazgos con datos reales (run `pipeline-20261216T143522Z-67e2974a`, E2 desde 2004)

### 10.1 El paso nativo cambia en 2013, no en 2018
Cabeceras de los `.cnv` y `vertical_step_dbar` del manifiesto, 185 lances E2: 2004–2012 SBE 25 a 2 dbar (excepciones: 1 lance de 2010 con paso 1 dbar y `E2jun2012` con 0,476 dbar); 2013 mezcla 2 lances SBE 25plus y 8 SBE 9, todos a 1 dbar; 2014–2023 SBE 9 a 1 dbar. El año 2018 solo cambia la nomenclatura de los ficheros (`rcan...`). Por tanto, SBE 25 → SBE 9 y 2 dbar → 1 dbar ocurren juntos en 2013.

### 10.2 El desplazamiento entre pasado y futuro: profundidad, y además salinidad
* **Ruido entre niveles estable tras armonizar** (MAD robusto de la diferencia entre niveles consecutivos hasta 100 dbar, 2004–12 / 2013–17 / 2018+): temperatura 0,023 / 0,028 / 0,019 °C; salinidad 0,0021 / 0,0024 / 0,0020. No hay un salto de ruido ligado al instrumento o al promediado de 1 a 2 dbar.
* **Profundidad máxima:** mediana ~104 dbar hasta 2014 y ~138 dbar desde 2015. Solo 6 de 87 lances de 2004–2012 pasan de 110 dbar, frente a 37 de 57 en 2013–2017 y 40 de 41 en 2018+. En train, 869 filas están por encima de 100 dbar (230 por encima de 125) frente a 640 (233) en test.
* **Auditoría de falsos positivos por profundidad (tasa de filas marcadas, test frente a train).** Corte teórico (`decision_function < 0`), 4D: ≤100 dbar 12,4 % frente a 7,4 %; 100–125 dbar 17,7 % frente a 4,2 %; >125 dbar 18,5 % frente a 7,0 %. 6D: 11,9 % frente a 8,6 %; 2,9 % frente a 1,6 %; 0,9 % frente a 0,4 %. Con el corte del percentil 1 de train, en 4D: 1,5 % en ≤100 dbar y 0,0 % en 100–125 y >125 dbar. Con el percentil 5, 4D: 8,7 % (≤100), 12,5 % (100–125), 6,4 % (>125). **Conclusión:** en 4D, con el corte teórico y el percentil 5, el test marca entre 2,5 y 5 veces más filas que train por encima de 100 dbar, pero también 1,7 veces más por debajo de 100 dbar, donde el soporte histórico es abundante; con el percentil 1 no hay inflación en profundidad. En 6D no hay inflación por profundidad.
* **El soporte de la climatología no explica la diferencia:** 100–125 dbar tiene mediana de 73 datos por celda y 100 % de filas en nivel mensual; >125 dbar, mediana 21 y 90 % mensual en train frente a 76 % en test.
* **Lo que sí cambia entre train y test es la salinidad.** Mediana del residuo $S_{\text{res}}$ en test: −1,46 (≤100 dbar) y −2,09 (>100 dbar) dispersiones robustas, frente a 0,0 en train. El 39 % de las filas de test por encima de 100 dbar tiene $|S_{\text{res}}| > 3$ (train: 9 %). En PSU, la mediana anual de $S$ menos la climatología de train es −0,079 (2019), −0,146 (2020), −0,112 (2021), −0,110 (2022) y −0,078 (2023); la tasa de filas marcadas (4D, corte teórico) pasa de 2–6 % en los primeros años a 10–20 % en 2019–2023. Los datos no permiten decidir si es agua más dulce, deriva o recalibración del conductímetro; queda como **pregunta abierta para revisión experta del IEO**. Mientras no se resuelva, una parte de las "anomalías" de test es un desplazamiento sistemático de salinidad.

### 10.3 Casos reales que justifican el saneamiento y el modelo
1. **`CNV_2009/ago09e2.cnv` (`rcan200908stC2cast001`):** 693 niveles; 73 válidos de 2 a 146 dbar, 617 con `qf_contract == 9` y una única fila finita, a 1386 dbar, con T = 15,65 °C, S = 35,08 y `qf == 1`. Esa temperatura es imposible a esa profundidad en el margen cantábrico: el rango global QARTOD no la ve como error. Justifica el corte explícito de 160 dbar (`MAX_STATION_PRESSURE_DBAR`).
2. **Campaña 2012-05 (`rcan201205stC2cast001`):** a 4, 6 y 8 dbar, S = 12,49, 19,94 y 30,55 PSU; el contrato marca los dos primeros como sospechosos (`qf == 3`) y el tercero como válido (`qf == 1`). Atraviesan el filtro duro. Resultado: con 4D la puntuación de los dos primeros niveles es 0,002 y −0,001 (decision_function; ≥ 0 = no anómalo; percentil ~7 de train): **4D no los detecta como anomalía clara**. Con 6D: −0,106 y −0,236 en el lance dentro de muestra (percentil 2,3 y 0,14 de train), y −0,110 y −0,228 reajustando el modelo sin ese lance (fuera de muestra, ambos marcados). El motivo: en 4D solo $S_{\text{res}}$ ve el exceso, y un valor tan fuera de rango queda fuera de todos los cortes de los árboles; $G_S$ y $\text{Spike}_S$ sí los ven. Este lance está en train (2012), no en test.
3. **Dos `NaN` en salinidad** (uno con `qf == 1`, otro con `qf == 3`): `is_null()` no los detecta; `is_finite()` sí. Los 880 `null` de T y S (652 con `qf == 9` y 228 con `qf == 4`) y los 2 `NaN` suman 882 filas descartadas en este paso.
4. **`Cnv_2012/E2jun2012.cnv` (`rcan201206stC2cast001`):** fichero crudo sin *binavg*; 1 899 filas nativas, 178 rebotes de presión durante la bajada, presión mínima −2,54 dbar y 1 511 filas con `qf_pressure == 4`. Tras `regrid_to_2dbar` las 53 celdas tienen `qf_contract == 4`, con 165 y 667 muestras en las dos primeras (S = 2,5 y 24,9 PSU). Se excluye con motivo trazado; se conserva como caso de prueba del contrato. `vertical_regrid.py` no se modifica.

### 10.4 Resultados de la comparativa 4D frente a 6D (test, sin reentrenar)
| | 4D | 6D |
|---|---|---|
| Filas de test marcadas (`decision_function < 0`) | 326 (13,9 %) | 217 (9,2 %) |
| Filas de test bajo el percentil 1 de train | 26 (1,1 %) | 28 (1,2 %) |
| Lances sin ninguna fila marcada (`decision_function < 0`) | 10 | 9 |
| PR-AUC banco sintético (IF) | 0,391 | 0,320 |
| Banco sintético, umbral teórico (`decision_function < 0`), IF solo: recall / precisión / F1 | 0,560 / 0,418 / 0,479 | 0,275 / 0,328 / 0,299 |
| Banco sintético, umbral teórico, híbrido | 0,597 / 0,371 / 0,457 | 0,358 / 0,302 / 0,328 |
| Banco sintético, umbral percentil 1 de train, IF solo | 0,058 / 0,394 / 0,100 | 0,025 / 0,221 / 0,045 |
| Banco sintético, umbral percentil 1 de train, híbrido | 0,165 / 0,309 / 0,215 | 0,135 / 0,268 / 0,180 |
| Banco sintético, contrato solo | 0,112 / 0,283 / 0,161 | igual |

La mejor variante depende del fallo: *spikes* (recall IF a severidad severa: 0,78 en 4D, 0,97 en 6D) y el caso real de 2012-05 favorecen a 6D; la deriva gradual (recall IF a severidad severa: 0,70 en 4D, 0,24 en 6D) y el global del banco sintético favorecen a 4D. Se mantiene 4D como línea base y 6D como variante complementaria.

**Umbral del banco sintético.** Las métricas se calculan con dos umbrales y hay que citar siempre cuál: el teórico (`decision_function < 0`) y el percentil 1 de train. Con el percentil 1 el recall del IF cae a 0,058 (4D) y 0,025 (6D) porque ese umbral está calibrado para que *test* real marque ~1 % de filas, no para detectar fallos de 2–7 dispersiones locales; la precisión apenas mejora. Quien necesite alta sensibilidad usa el corte teórico y asume más falsos positivos; quien necesite pocas marcas usa el percentil 1.

**Por qué 6D y 4D se comportan distinto** (explicación coherente con los números; no se ha probado con un experimento aparte). Cada árbol elige en cada corte una variable al azar. (a) Un *spike* puntual altera varias variables a la vez; en un *spike* de salinidad, 4D solo tiene `S_res` (1 de 4 variables), mientras que 6D tiene `S_res`, `G_S` y `Spike_S` (3 de 6). Por eso 6D aísla mejor los fallos locales (recall IF con umbral teórico, severidad severa: 0,97 frente a 0,78) y el caso real 2012-05, cuyos saltos de 5–20 PSU entre niveles contiguos disparan `G_S` y `Spike_S`. (b) Una deriva sostenida desplaza todo un tramo de la columna: el gradiente entre niveles apenas cambia y el pico no se activa; solo `T_res` (o `S_res`, según la variable afectada) delata la deriva. En 4D esa variable es 1 de 4 dimensiones (se elige en el 25 % de los cortes); en 6D es 1 de 6 (17 %), así que la señal se diluye entre las dimensiones añadidas (recall 0,70 en 4D y 0,24 en 6D, severidad severa). Cifras completas en `outputs/runs/<run_id>/iforest_v2/iforest_v2_summary.json`.

### 10.5 ¿Es local el descenso de salinidad? Diagnóstico en E1 y E3 (solo lectura)
Residuo de salinidad frente a la mediana 2004–2017 por estación, mes y banda de 20 dbar (mediana anual, PSU), sobre el mismo `perfiles_all.ctd_2dbar.parquet`:

| Año | E1 ≤100 dbar | E2 ≤100 dbar | E3 ≤100 dbar | E3 300–500 dbar |
|---|---:|---:|---:|---:|
| 2018 | −0,065 | −0,072 | −0,073 | −0,040 |
| 2019 | −0,080 | −0,094 | −0,092 | −0,049 |
| 2020 | −0,284 | −0,181 | −0,171 | −0,070 |
| 2021 | −0,202 | −0,129 | −0,160 | −0,084 |
| 2022 | −0,125 | −0,134 | −0,146 | −0,090 |
| 2023 | −0,078 | −0,083 | −0,098 | −0,094 |

* **A lo largo de la radial es uniforme:** en superficie E1, E2 y E3 coinciden dentro de ±0,03 PSU, salvo en 2020 donde existe un gradiente costa-mar abierto en superficie (`E1: −0,284` > `E2: −0,181` > `E3: −0,171 PSU`) frente al descenso suave y monótono en E3 a 300–500 dbar (`−0,040` a `−0,094 PSU`).
* **No es plano con la profundidad:** a 300–500 dbar el descenso es 2–3 veces menor y crece de forma monótona (−0,017 en 2015 a −0,094 en 2023), mientras que en superficie salta de año en año. En superficie, además, la variabilidad interanual de 2015–2017 ya llega a ±0,09 PSU, así que ahí el efecto es difícil de separar de la variabilidad natural; la señal más limpia es la profunda.
* **No depende de una celda de conductividad concreta** (cabeceras de los `.cnv`, E1–E3 juntas, superficie ≤100 dbar; aquí el residuo es frente a 2004–2012 para no mezclar épocas de sensor): en un mismo año, las celdas SN 2688, 4124, 3361 y 2853 dan el mismo descenso (2018 superficie: −0,102 con la 2688 y −0,094 con la 4124; 2020: −0,214 y −0,257). La celda SN 3148 se usa hasta 2017 y la SN 2688 desde 2017, pero el escalón de salinidad no coincide con ese relevo (2017 con la 2688: −0,037).
* **Lectura:** un descenso coherente en toda la radial, independiente de la celda y creciente en profundidad no encaja con un solo sensor mal calibrado ni con dinámica local de una estación; sí encaja con un cambio de masa de agua a gran escala o con un efecto común a todo el procesado (por ejemplo, la referencia de calibración con salinómetro). **No se puede decidir con estos datos.** Preguntas para el IEO: historial de calibraciones y correcciones post-crucero de conductividad 2017–2023, y si la salinidad de 2018–2023 se ha corregido con muestras de botella.

