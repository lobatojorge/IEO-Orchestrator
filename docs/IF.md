# Especificación técnica: Módulo de Detección de Anomalías (`Isolation Forest`)

Este documento define el contrato funcional, matemático y de pruebas que debe cumplir el módulo de *Isolation Forest* (`iforest_v2.py`) del repositorio `IEO-Orchestrator`. Sirve como referencia única de verdad entre el código y el apartado 3.3.2 de la memoria del TFM.

---

## 1. Contrato de entrada y salida (Integración con el pipeline)

* **Entrada:** Registros CTD procedentes de perfiles que han superado `ingest_gate.py`, `cnv_reader` y `radial_contract.py` (formato Apache Parquet / Polars `DataFrame`).
* **Precondición de columnas mínimas:** `campaign_id` (o identificador único de campaña/fecha), `cast_id` (identificador único de lance), `station` ($e$), `timestamp` (para extraer mes $m$ y trimestre), `pressure` ($p$, en dbar), `temperature` ($T$, en $^\circ\text{C}$) y `salinity` ($S$, en PSU).
* **Salida obligatoria (compatibilidad con `main.py` y Streamlit):**
  * Tabla de anomalías / auditoría (`_ctd_anomalies` o equivalente actual) añadiendo las columnas: `score_samples`, `decision_function`, `is_anomaly` (`-1` / `+1`), `split` (`train` / `test`) y las 4 variables derivadas.
  * Resumen estructurado en JSON con: métricas del análisis de sensibilidad, listado de los 10–15 lances prioritarios para revisión experta y muestra aleatoria de control (20–30 lances válidos).
  * *(Nota previa a programar: verificar el esquema exacto de columnas que lee actualmente Streamlit para no romper el visor).*

---

## 2. Preprocesamiento vertical

1. **Solo bajada (*downcast*) a 1 dbar:** Operar exclusivamente sobre perfiles en fase de bajada promediados a intervalos regulares de presión ($\Delta p = 1\text{ dbar}$), ordenados de forma estrictamente creciente por `pressure` dentro de cada `cast_id`.
2. **Sin modificación del dato original:** El módulo nunca elimina ni sobrescribe $T$ o $S$; únicamente añade puntuaciones y banderas de auditoría.

---

## 3. Partición temporal anti-leakage

* **División cronológica por campañas completas:** Ordenar las campañas (`campaign_id`) por fecha.
  * **Train (80 %):** El 80 % de las campañas más antiguas.
  * **Test (20 %):** El 20 % de las campañas más recientes.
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

*(Implementación recomendada en Polars: tres `.group_by()` independientes sobre `train` y proyección mediante `join` + `pl.coalesce()`).*

---

## 5. Ingeniería de características ($\mathbf{x}_i \in \mathbb{R}^4$)

Para cada observación $i$ dentro de cada lance (`cast_id`):

1. **Residuo robusto de temperatura ($T_{\text{res}, i}$):**
   $$T_{\text{res}, i} = \frac{T_i - \text{mediana}(T_{e,m,p})}{1{,}4826 \cdot \text{MAD}(T_{e,m,p}) + \varepsilon}, \quad \varepsilon = 10^{-6}$$
   *Se conserva explícitamente el signo del numerador.*
2. **Residuo robusto de salinidad ($S_{\text{res}, i}$):**
   $$S_{\text{res}, i} = \frac{S_i - \text{mediana}(S_{e,m,p})}{1{,}4826 \cdot \text{MAD}(S_{e,m,p}) + \varepsilon}, \quad \varepsilon = 10^{-6}$$
   *Se conserva explícitamente el signo del numerador.*
3. **Gradiente vertical de temperatura ($G_{T, i}$):**
   $$G_{T, i} = \frac{T_i - T_{i-1}}{p_i - p_{i-1}}$$
   *Borde superior ($i = 1$):* aplicar diferencia finita hacia delante $G_{T, 1} = (T_2 - T_1) / (p_2 - p_1)$ (en Polars: `.bfill()` agrupado por `cast_id`).
4. **Índice de picos de temperatura ($\text{Spike}_{T, i}$, QARTOD):**
   $$\text{Spike}_{T, i} = \left| T_i - \frac{T_{i-1} + T_{i+1}}{2} \right| - \left| \frac{T_{i+1} - T_{i-1}}{2} \right|$$
   *Bordes ($i = 1$ e $i = N_{\text{lance}}$):* asignar valor neutro `0.0`.

---

## 6. Configuración del modelo y puntuaciones

* **Modelo:** `sklearn.ensemble.IsolationForest` con hiperparámetros fijos:
  * `n_estimators=100`
  * `max_samples=256`
  * `contamination="auto"` (garantiza `offset_ == -0.5`)
  * `random_state=42`
  * `n_jobs=-1`
* **Entrenamiento:** `model.fit(X_train)` exclusivamente sobre las 4 características del bloque `train`.
* **Inferencia:** Calcular `score_samples(X)` ($\in [-1, 0)$), `decision_function(X)` (`score_samples - offset_`) y etiqueta binaria (`-1` si `decision_function < 0`, `+1` en caso contrario).

---

## 7. Análisis de sensibilidad y priorización experta

1. **Análisis de sensibilidad (sin reentrenar):**
   * Usando el vector `score_samples(X_train)`, calcular los umbrales correspondientes a los percentiles **0,5 %, 1 %, 1,5 % y 5 %**.
   * Evaluar sobre `score_samples(X_test)` cuántas filas y qué porcentaje quedan por debajo de cada percentil frente al umbral teórico constante `-0.5`.
2. **Priorización *human-in-the-loop* (sobre `test`):**
   * Agrupar por `cast_id`, tomar el valor mínimo de `decision_function` de cada lance y exportar los **10 a 15 lances distintos** con peor puntuación para revisión visual del IEO.
   * Exportar en paralelo una **muestra aleatoria de control de 20 a 30 lances** clasificados íntegramente como válidos (`+1`) para acotar falsos negativos.

---

## 8. Evaluación científica (Banco sintético y comparativa)

* **Lances base:** Seleccionar un subconjunto de lances limpios verificados del bloque `test`.
* **Inyección controlada (3 fallos $\times$ 3 severidades):**
  1. *Spikes* puntuales en $T$ o $S$.
  2. Deriva gradual (*drift*) acumulada.
  3. Anomalías desacopladas de $T$ y $S$ dentro de los rangos globales del contrato.
  * *Severidades:* leve, moderada y severa (escaladas en múltiplos de la $\text{MAD}$ local).
* **Métricas:** `PR-AUC`, `Recall` por tipo de fallo y severidad, `Precision` y `F1`.
* **Comparativa en paralelo (3 vías):**
  1. Solo `radial_contract.py`.
  2. Solo `Isolation Forest`.
  3. Sistema híbrido completo (`radial_contract.py` + `Isolation Forest`).

---

## 9. Pruebas unitarias obligatorias (`pytest`)

El archivo `tests/test_iforest_v2.py` debe superar estas 4 verificaciones sobre un *toy dataset* antes de conectar el módulo a `main.py`:

1. **`test_no_data_leakage`:** Alterar drásticamente un valor en el bloque `test` y verificar que ni la climatología (`mediana`, `MAD`) ni las puntuaciones de `train` varían.
2. **`test_climatology_fallback`:** Comprobar que una celda con $n = 10$ usa el nivel trimestral y una celda con $n = 4$ usa el nivel anual.
3. **`test_vertical_edges_no_nans`:** Comprobar que la primera y última fila de cada lance no producen `NaN` ni `inf` en $G_T$ ni en $\text{Spike}_T$.
4. **`test_offset_and_ranking_invariance`:** Verificar que `model.offset_ == -0.5` y que el orden relativo de los lances más anómalos permanece idéntico bajo todos los percentiles del análisis de sensibilidad.