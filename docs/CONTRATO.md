# Especificación técnica: Contrato de Datos (`radial_contract.py`)

Este documento define el contrato funcional, físico, de banderas y de pruebas que debe cumplir el módulo determinista de control de calidad (`radial_contract.py` y sus puertas físicas asociadas) del repositorio `IEO-Orchestrator`. Sirve como referencia única de verdad entre el código, el apartado 2.1 de la memoria del TFM y el módulo posterior `iforest_v2.py` (`IF.md`).

---

## 1. Filosofía y contrato de entrada/salida (Integración con el pipeline)

El módulo opera bajo una filosofía **LFPR (*Low False Positive Rate*)**: filtra con máxima certeza únicamente violaciones físicas o estructurales inequívocas, señala las zonas grises sin censurarlas y delega la variabilidad regional, estacional y multivariante a `iforest_v2.py`.

* **Entrada:** Registros CTD validados por `ingest_gate.py` y parseados por `cnv_reader` (formato Apache Parquet / Polars `DataFrame`), en fase de bajada (*downcast*) promediados a $\Delta p = 1\text{ dbar}$.
* **Precondición de columnas mínimas:** `campaign_id`, `cast_id`, `station`, `timestamp`, `pressure` ($p$, en dbar), `temperature` ($T$, en $^\circ\text{C}$), `salinity` ($S$, en PSU) y coordenadas de la estación (`lat`, `lon`, en grados decimales, requeridas por TEOS-10; si no vienen en la tabla, deben resolverse mediante tabla maestra de estaciones).
* **Principio no destructivo:** El contrato **nunca elimina filas ni modifica los valores originales** de $p$, $T$ o $S$; únicamente añade columnas de banderas de calidad (`Int8`) y genera informes de auditoría.
* **Salida obligatoria:**
  * Mismo `DataFrame` / Parquet enriquecido con las columnas:
    * `qf_pressure`
    * `qf_gross_range`
    * `qf_flatline`
    * `qf_density`
    * `qf_spike`
    * `qf_contract` (bandera agregada conservadora)
  * Informe estructurado en JSON con el resumen de conteos por bandera (para `run_summary.json` y `RESUMEN_ULTIMA.html`) y el bloque desacoplado de **alertas metrológicas de Nivel 2** (`temporal_audit`).

---

## 2. Taxonomía de banderas QARTOD y puente con `iforest_v2.py`

Se adopta la escala estándar **QARTOD** (U.S. IOOS, 2020):

| Bandera | Significado | Efecto sobre el dato original | Paso hacia `iforest_v2.py` |
| :---: | :--- | :--- | :--- |
| **`1`** | `PASS` (Válido) | Intacto | **Entra** en climatología (si es `train`), entrenamiento e inferencia. |
| **`2`** | `NOT_EVALUATED` | Intacto | **Entra** (p. ej. bordes de perfil en pruebas de tres puntos). |
| **`3`** | `SUSPECT` (Sospechoso) | Intacto | **Entra** conservando su bandera para evaluación contextual y multivariante. |
| **`4`** | `FAIL` (Fallo duro) | Intacto | **Excluido** del `.fit()` y de las medianas/$\text{MAD}$ de `train` para no contaminar la climatología; retenido en el Parquet para trazabilidad y comparativa de 3 vías. |
| **`9`** | `MISSING` (`NaN`) | Intacto | **Excluido** si T o S no son finitas. Un tramo de 2 dbar con T y S finitas que hereda `9` tras `regrid_to_2dbar` **se conserva** (`docs/IF.md` §2.2). |

### Regla de agregación (`qf_contract`)
Para cada fila, `qf_contract` se calcula como el valor máximo entre las 5 pruebas individuales (`qf_pressure`, `qf_gross_range`, `qf_flatline`, `qf_density`, `qf_spike`) siguiendo la prioridad:
1. Si alguna prueba es `9` (`MISSING`) $\to$ `9`.
2. En caso contrario, el máximo entre las pruebas evaluadas (excluyendo `2` `NOT_EVALUATED`): `4` $>$ `3` $>$ `1`.
3. Si todas las pruebas fuesen `2` $\to$ `2`.

---

## 3. Nivel 1: Validación intra-perfil (*stateless*, cero *data leakage*)

Todas las pruebas de Nivel 1 se evalúan de forma estrictamente independiente dentro de cada `cast_id`, sin consultar otras campañas ni estadísticas globales de la serie. Esto garantiza **cero fuga de datos (*zero data leakage*)** respecto a la partición cronológica 80/20 de `iforest_v2.py`.

### 3.1. Integridad y monotonicidad de presión (`qf_pressure`)
* **Estándar:** Argo Test 8 (Wong et al., 2023).
* **Regla:** Dentro de cada `cast_id` (ordenado por secuencia de adquisición en *downcast*):
  * Si $p$ es `NaN` o nulo $\to$ `9` (`MISSING`).
  * Si $p < 0\text{ dbar}$ $\to$ `4` (`FAIL`).
  * Si $\Delta p_i = p_i - p_{i-1} \le 0$ (retroceso o presión duplicada) $\to$ `4` (`FAIL`).
  * En caso contrario $\to$ `1` (`PASS`).

### 3.2. Rango físico bruto (`qf_gross_range`)
* **Estándar:** QARTOD / Argo Test 6 (U.S. IOOS, 2020; Wong et al., 2023) y cautela costera de SeaDataNet (2010).
* **Regla:**
  * Si $T$ o $S$ es `NaN` $\to$ `9` (`MISSING`).
  * Si $T \notin [-2{,}0,\ 32{,}0]\ ^\circ\text{C}$ o $S \notin [0{,}0,\ 42{,}0]\text{ PSU}$ $\to$ `4` (`FAIL`).
  * Si $0{,}0 \le S < 25{,}0\text{ PSU}$ (posible pluma fluvial en estaciones costeras) $\to$ `3` (`SUSPECT`).
  * En caso contrario $\to$ `1` (`PASS`).

### 3.3. Valores congelados / *Flatline* (`qf_flatline`)
* **Estándar:** QARTOD Flatline Test (U.S. IOOS, 2020).
* **Regla:** Dentro de cada `cast_id` sobre tramos con $\Delta p > 0$, detectar rachas consecutivas de longitud $N$ en las que $|\Delta T_i| \le 10^{-4}\ ^\circ\text{C}$ o $|\Delta S_i| \le 10^{-4}\text{ PSU}$:
  * Si $T$ o $S$ es `NaN` $\to$ `9` (`MISSING`).
  * Racha con $N \ge 5$ niveles consecutivos (o perfil completo constante) $\to$ `4` (`FAIL`) para todos los registros de la racha.
  * Racha con $3 \le N < 5$ niveles consecutivos $\to$ `3` (`SUSPECT`) para todos los registros de la racha.
  * En caso contrario $\to$ `1` (`PASS`).

### 3.4. Inversión de densidad potencial TEOS-10 (`qf_density`)
* **Estándar:** TEOS-10 (IOC, SCOR e IAPSO, 2010) y Argo Test 14 (Wong et al., 2023), con moderación superficial (Barker y McDougall, 2017).
* **Cálculo (librería `gsw`):**
  1. Salinidad absoluta: $S_A = \text{gsw.SA\_from\_SP}(S, p, \text{lon}, \text{lat})$.
  2. Temperatura conservativa: $\Theta = \text{gsw.CT\_from\_t}(S_A, T, p)$.
  3. Anomalía de densidad potencial referida a superficie: $\sigma_0 = \text{gsw.sigma0}(S_A, \Theta)$.
  4. Diferencia vertical: $\Delta \sigma_{0,i} = \sigma_0(p_i) - \sigma_0(p_{i-1})$.
* **Regla:**
  * Si $T$, $S$ o $p$ es `NaN` $\to$ `9` (`MISSING`).
  * Primera fila del lance ($i = 1$) $\to$ `2` (`NOT_EVALUATED`).
  * Si $\Delta \sigma_{0,i} < -0{,}03\text{ kg/m}^3$ y $p_i \le 10\text{ dbar}$ $\to$ `3` (`SUSPECT`).
  * Si $\Delta \sigma_{0,i} < -0{,}03\text{ kg/m}^3$ y $p_i > 10\text{ dbar}$ $\to$ `4` (`FAIL`).
  * En caso contrario $\to$ `1` (`PASS`).

### 3.5. Picos brutos QARTOD (`qf_spike`)
* **Estándar:** QARTOD Spike Test (U.S. IOOS, 2020) con umbrales groseros de SeaDataNet (2010). Sustituye al test clásico de gradientes fijos (declarado obsoleto por Argo en ADMT-20).
* **Cálculo:** Para cada nivel interior ($1 < i < N_{\text{lance}}$):
  $$\text{Spike}_{X,i} = \left| X_i - \frac{X_{i-1} + X_{i+1}}{2} \right| - \left| \frac{X_{i+1} - X_{i-1}}{2} \right|, \quad X \in \{T, S\}$$
* **Regla:**
  * Si $T_i$ o $S_i$ es `NaN` $\to$ `9` (`MISSING`).
  * Bordes del lance ($i = 1$ o $i = N_{\text{lance}}$) o si algún vecino inmediato es `NaN` $\to$ `2` (`NOT_EVALUATED`).
  * Si $\text{Spike}_{T,i} > 6{,}0\ ^\circ\text{C}$ o $\text{Spike}_{S,i} > 0{,}9\text{ PSU}$ $\to$ `4` (`FAIL`).
  * En caso contrario $\to$ `1` (`PASS`).

---

## 4. Nivel 2: Auditoría de coherencia temporal (desacoplado, solo JSON)

El Nivel 2 **nunca modifica `qf_contract` ni filtra filas** antes de la partición temporal de `iforest_v2.py`. Opera como un diagnóstico metrológico independiente que exporta alertas en formato JSON para revisión del IEO y visualización en Streamlit.

### 4.1. Saltos intercampaña estratificados
* **Ámbito:** Exclusivamente aguas subsuperficiales ($p \ge 100\text{ dbar}$) para evitar falsos positivos por calentamiento estacional o afloramientos en superficie.
* **Agrupación:** Por `(station, p_bin)` utilizando los mismos estratos de presión definidos en el módulo de *Isolation Forest*.
* **Regla:** Comparar la mediana de $T$ entre campañas consecutivas de la misma celda cuando la brecha temporal sea $\Delta t \le 90\text{ días}$:
  * $|\Delta T_{\text{campaña}}| > 6{,}0\ ^\circ\text{C}$ $\to$ alerta `WARNING`.
  * $|\Delta T_{\text{campaña}}| > 12{,}0\ ^\circ\text{C}$ $\to$ alerta `ERROR`.
  * Si $\Delta t > 90\text{ días}$, la comprobación se omite automáticamente.

### 4.2. Alerta de deriva instrumental (estratos profundos de referencia)
* **Ámbito:** Exclusivamente estratos profundos cuasi-estacionarios ($p \ge 200\text{ dbar}$) en estaciones de plataforma externa y talud (Owens y Wong, 2009), y solo cuando la serie supere los **5 años** de cobertura histórica.
* **Regla (doble diagnóstico):**
  1. **Pendiente robusta de Theil-Sen** sobre las medianas anuales de $T$:
     * $|m_{\text{TS}}| > 0{,}25\ ^\circ\text{C/año}$ $\to$ alerta `WARNING` (revisión).
     * $|m_{\text{TS}}| > 0{,}60\ ^\circ\text{C/año}$ $\to$ alerta `CRITICAL` (solicitud de recalibración).
  2. **Desplazamiento entre trienios consecutivos:** comparar la mediana de los últimos 3 años frente al trienio inmediatamente anterior:
     * $|\Delta T_{\text{trienio}}| > 0{,}80\ ^\circ\text{C}$ $\to$ alerta `WARNING` (revisión de fuentes/calibración).

---

## 5. Notas de integración para el repositorio (`IEO-Orchestrator`)

Antes de refactorizar, verificar en el repositorio actual:
1. Si las reglas físicas están repartidas entre `radial_contract.py` y `physical_gates.py`, consolidar la lógica de Nivel 1 bajo una única interfaz limpia (o mantener `physical_gates.py` como submódulo invocado por `radial_contract.py`) sin duplicar reglas.
2. Unificar la definición de estratos de presión (`p_bin`) entre `radial_contract.py`, `iforest_v2.py` y la memoria para que ambos módulos compartan exactamente la misma función de discretización.
3. Verificar que `main.py` y Streamlit siguen leyendo los conteos de resumen sin romper el visor.

---

## 6. Pruebas unitarias obligatorias (`pytest`)

El archivo `tests/test_radial_contract.py` debe superar estas 7 verificaciones sobre un *toy dataset* antes de conectar el módulo a `main.py`:

1. **`test_non_destructive_and_qartod_aggregation`:** Verificar que $p$, $T$ y $S$ permanecen idénticos tras ejecutar el contrato y que `qf_contract` respeta la jerarquía `9 > 4 > 3 > 1` ignorando `2`.
2. **`test_pressure_monotonicity_and_missing`:** Comprobar que $p < 0$ o $\Delta p \le 0$ generan `qf_pressure == 4` y los `NaN` generan `9`.
3. **`test_gross_range_and_coastal_plume`:** Comprobar que $T = 35\ ^\circ\text{C}$ o $S = 45\text{ PSU}$ generan `4`, mientras que $S = 20\text{ PSU}$ genera `3` (`SUSPECT`).
4. **`test_flatline_run_lengths`:** Comprobar que una racha de 2 valores iguales da `1`, una de 3–4 da `3` (`SUSPECT`) y una de $\ge 5$ da `4` (`FAIL`).
5. **`test_density_inversion_surface_vs_deep`:** Inyectar una inversión $\Delta \sigma_0 < -0{,}03\text{ kg/m}^3$ a $p = 5\text{ dbar}$ (debe dar `3`) y otra a $p = 50\text{ dbar}$ (debe dar `4`), verificando que la primera fila del lance da `2`.
6. **`test_spike_thresholds_and_edges`:** Verificar que los bordes del perfil dan `2`, un pico de $+7\ ^\circ\text{C}$ da `4` y un gradiente suave de termoclina no dispara falsa alarma (`1`).
7. **`test_level2_decoupled_no_leakage`:** Alterar campañas futuras en el bloque de serie histórica y verificar que ninguna bandera de Nivel 1 (`qf_contract`) cambia en las campañas anteriores, y que el Nivel 2 ignora profundidades $p < 100\text{ dbar}$ (saltos) y $p < 200\text{ dbar}$ (deriva).
