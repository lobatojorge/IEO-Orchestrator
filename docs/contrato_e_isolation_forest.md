# Contrato físico e Isolation Forest — guía completa

> **Para qué sirve este documento.** Explicar, de arriba abajo y sin dar nada por supuesto, qué
> comprueba el sistema, dónde lo comprueba y con qué umbrales; y dejar en la **Parte G** una
> lista honesta de lo que todavía no está hecho, para que puedas verificar que no quedan cabos
> sueltos. Fecha: 2026-10-18. Fuentes de diseño: `IF_new_methodology.txt` y
> `Contract_new_methodology.txt`.

---

## 1. El mapa general

Hay **tres** cosas distintas que la gente suele llamar "el contrato". Conviene separarlas desde
el principio, porque hacen cosas diferentes y tienen efectos diferentes:

```
 .cnv  →  [puerta de ingesta]  →  Parquet canónico  →  ┌─ PASO 02 ────────────────────┐
          estructura del                               │                              │
          fichero SeaBird                              │  (a) CONTRATO agregado       │
                                                       │      → informa, NO marca     │
                                                       │                              │
                                                       │  (b) PUERTAS FÍSICAS fila a  │
                                                       │      fila → Flag 4           │
                                                       │                              │
                                                       │  (c) FEATURES de residuos    │
                                                       │      → ISOLATION FOREST      │
                                                       │      → puntuación S(x)       │
                                                       │                              │
                                                       │  (d) UMBRAL calibrado        │
                                                       │                              │
                                                       │  (e) FLAGS IOC/UNESCO        │
                                                       └──────────────────────────────┘
                                                                     ↓
                                              ctd_clean / ctd_anomalies / ctd_anomaly_audit
```

Las tres "capas de calidad" y su poder real:

| | Qué es | ¿Puede marcar una fila como mala? | Fichero |
|---|---|---|---|
| **Puerta de ingesta** | ¿El `.cnv` es legible y tiene columnas? | Rechaza el **fichero** entero a cuarentena | `src/ieo/ingest_gate.py` |
| **Contrato agregado** | Reglas físicas y temporales que devuelven *avisos y errores por perfil o por serie* | **No.** Informa; sus reglas de serie temporal no caben en un flag por fila (G2-6) | `src/ieo/validation/radial_contract.py` |
| **Reglas por fila** | Las reglas que **sí** son propiedad de un nivel, con máscara booleana | **Sí.** Flag 4 (críticas) y Flag 3 (no críticas) | `src/ieo/validation/physical_gates.py` |

Esta distinción es la que más confusión causa, así que repito la idea clave: **el contrato
describe el perfil o la serie; las reglas por fila califican el dato.** Comparten umbrales —
`RadialContractThresholds` es la única fuente de verdad — y lo que cambia es la granularidad. Ver
Parte G, punto G2-6, para lo que todavía no encaja en una columna de flags.

---

## Parte A — El contrato agregado

### A.1 Qué es y qué no es

El contrato es un conjunto de reglas **deliberadamente conservador**. Su salida no son filas
marcadas, sino una lista de objetos `Violation`, cada uno con:

- **severidad**: `ERROR` (claramente mal) o `WARNING` (raro, mirar)
- **código**: identificador estable, p. ej. `temp_out_of_absolute_range`
- **mensaje**: frase para humanos
- **detalles**: diccionario con los números concretos

Es decir: *"en este perfil hay 37 filas con temperatura fuera de rango"*, no *"la fila 412 está
mal"*. Por eso no sirve, por sí solo, para decidir el flag de una fila.

### A.2 Hay dos contratos en el repositorio

| Módulo | Para qué | Estado |
|---|---|---|
| `validation/radial_contract.py` | CTD de radiales: perfiles y series mensuales de T y S | En uso |
| `validation/generic_series_contract.py` | Cualquier serie temporal (demostrador de transferibilidad: el test lo ejercita con una serie de temperatura volcánica) | No lo usa el pipeline |

El segundo existe para demostrar que el enfoque es trasladable a otro dominio. No interviene en
el paso 02.

### A.3 Inventario completo de comprobaciones del contrato radial

**Por perfil** — `validate_profile_dataframe(df, col_prof, col_value, col_estacion, …)`

| Código | Severidad | Qué mira |
|---|---|---|
| `missing_column` | ERROR | Falta profundidad, valor o estación |
| `empty_after_coerce` | WARNING | No queda ninguna fila numérica válida |
| `temp_out_of_absolute_range` | ERROR | T fuera de `[-2.5, 40]` °C |
| `salinity_out_of_absolute_range` | ERROR | S fuera de `[2, 42]` PSU |
| `temp_large_vertical_jump` | ERROR | Salto vertical de T por encima del límite de error |
| `temp_moderate_vertical_jump` | WARNING | Salto vertical de T por encima del aviso |
| `sali_large_vertical_jump` | ERROR | Ídem para salinidad |
| `sali_moderate_vertical_jump` | WARNING | Ídem para salinidad |

El salto vertical se mide **por bandas de Δz**, para no comparar peras con manzanas:

| Banda | Δz | Aviso T | Error T | Aviso S | Error S |
|---|---|---|---|---|---|
| B | 2,5–5 m | 8 °C | 23 °C | 3 PSU | 8 PSU |
| C | 5–15 m | 10 °C | 24 °C | 4 PSU | 10 PSU |

Pares con Δz < 2,5 m o > 15 m se ignoran: demasiado cerca (ruido) o demasiado lejos (no es un
gradiente local).

**Por serie mensual** — `validate_monthly_radial_series(monthly, …)`

| Código | Severidad | Qué mira | Umbral |
|---|---|---|---|
| `temp_month_to_month_jump` | WARNING | Salto entre meses consecutivos | ≥ 6 °C |
| `temp_month_to_month_spike` | ERROR | Ídem, extremo | ≥ 12 °C |
| `sal_month_to_month_jump` | WARNING | Ídem salinidad | ≥ 2,5 PSU |
| `sal_month_to_month_spike` | ERROR | Ídem salinidad, extremo | ≥ 5 PSU |
| `series_too_short_for_trend` | WARNING | Menos de 5 años: no se puede medir tendencia | < 5 años |
| `temp_annual_median_trend` | WARNING | Pendiente de la mediana anual | ≥ 0,25 °C/año |
| `temp_annual_median_trend_extreme` | ERROR | Pendiente disparatada (sugiere calibración o mezcla de fuentes) | ≥ 0,6 °C/año |
| `temp_window_median_shift` | WARNING | Mediana de los últimos 3 años vs los 3 anteriores | ≥ 0,8 °C |

Detalle fino que evita falsos positivos: la regla mes-a-mes **solo se aplica entre filas
realmente consecutivas**. Si hay una laguna de más de 3 meses, ese par se omite; si no, saltar de
enero a octubre parecería un salto térmico brutal cuando es simplemente verano.

**Por calendario** — `validate_sampling_dates_pandas(df, …)`

| Código | Severidad | Qué mira |
|---|---|---|
| `sampling_date_unparseable` | ERROR | Ninguna fecha es interpretable |
| `sampling_date_partially_missing` | WARNING | Algunas fechas no son interpretables |
| `sampling_date_out_of_calendar_range` | ERROR | Año fuera de `[1970, 2035]` |

Hay además `filter_sampling_dates_pandas`, que **sí elimina** filas con año imposible. Es la
única pieza del contrato con poder de borrado, y existe porque el visor dibuja el eje temporal
antes del QC: un año 2080 estiraba el gráfico entero.

### A.4 Dónde se ejecuta cada cosa

| Sitio | Qué ejecuta | Efecto |
|---|---|---|
| `pipeline_qc.py:120` | `validate_canonical_ctd_polars` | Cuenta errores → informe del paso 01b |
| `run/app.py:1127-1163` | Perfil, serie mensual y canónico | Avisos en pantalla antes/después del gráfico |
| `scripts/e2e_smoke.py:98` | Canónico y serie mensual | Comprobación de humo |
| `viz/load_radial_cnv_profiles.py:129`, `reports/monthly_at_depth.py:29`, `run/pipeline_runs.py:110`, `src/atac_monthly_report.py:147` | Solo `filter_sampling_dates_pandas` | Descarta años imposibles |

`validate_canonical_ctd_polars` es el envoltorio que usa el pipeline. Resuelve la clave de
agrupación por lances en este orden: `cast` si existe → si no, el día de `fecha` → si no, solo
`estacion`. Desde este cambio valida **temperatura y salinidad**; antes solo temperatura, de modo
que las reglas de salinidad estaban escritas pero nunca se llegaban a ejecutar sobre el Parquet.

---

## Parte B — Las reglas por fila (Capa 1)

Fichero: `src/ieo/validation/physical_gates.py`. **Una respuesta por fila** y poder de calificar
directo. Los umbrales viven en `RadialContractThresholds`, el mismo dataclass del contrato: no
hay dos fuentes de verdad.

Cinco comprobaciones, de las que las cuatro primeras son **críticas** (Flag 4) y la quinta es
**no crítica** (Flag 3):

| | Comprobación | Severidad |
|---|---|---|
| B.1 | Rango bruto | crítica |
| B.2 | Sensor congelado | crítica |
| B.3 | Inversión de densidad | crítica |
| B.5 | Salto vertical **extremo** | crítica |
| B.5 | Salto vertical **moderado** | no crítica → Flag 3 |

Y aparte, `check_missing()`, que identifica las filas sin nada que calificar (Flag 9).

### B.1 Rango bruto — `check_gross_range`

```
fallo(i) = [ T_i fuera de [-2.5, 40] °C ]  o  [ S_i fuera de [2, 42] PSU ]
```

Un nulo **no** falla: la ausencia de dato no es un dato malo.

> **Cambio respecto a antes:** el rango de T era `[-2.0, 32.0]` y el de S empezaba en `0.0`. Al
> ampliar a `[-2.5, 40]` el sistema es menos agresivo en superficie, y al subir el mínimo de S a
> 2 PSU ya no se acepta agua dulce como salinidad marina válida. Consecuencia práctica
> observada: en `04_anomaly_stress_test.cnv` hay un nivel con 34,5 °C a 50 m que **antes** caía
> por rango bruto y **ahora** cae por inversión de densidad. El dato se sigue detectando, pero
> por la puerta correcta: a 34,5 °C el valor es físicamente posible, lo imposible es la columna
> de agua que genera.

### B.2 Sensor congelado — `check_stuck_values`

```
fallo(i) = para j = i-4 … i:   |v_j - v_{j-1}| < 1e-4   y   z_j - z_{j-1} > 0.1 m
```

Es decir: **cinco niveles seguidos** con el valor clavado mientras la sonda sigue bajando. Se
evalúa por separado para T y para S.

¿Por qué cinco y no uno? Porque un valor repetido una vez es la resolución del sensor, no una
avería. Lo patológico es la repetición sostenida. Hay un test que fija exactamente esto
(`test_single_repeated_value_is_not_stuck`).

### B.3 Inversión de densidad — `check_density_inversion`

Esta es la única que necesita física de verdad, vía TEOS-10 (`gsw`):

```
SA_i     = SA_from_SP(S_i, p_i, lon, lat)      salinidad absoluta
CT_i     = CT_from_t(SA_i, T_i, p_i)           temperatura conservativa
sigma0_i = sigma0(SA_i, CT_i)                  densidad potencial a 0 dbar

condición de estabilidad:  sigma0_{i-1} + DT <= sigma0_i   <=>   delta sigma0 >= -DT

fallo(i) = [ sigma0_i - sigma0_{i-1} < -DT(p_i) ]
```

La idea en una frase: **el agua pesada no puede quedarse encima del agua ligera**, se hundiría de
inmediato. Si los datos dicen que sí, los datos están mal.

**La tolerancia DT no es constante en la columna**, y el motivo es físico:

| Capa | DT | Por qué |
|---|---|---|
| `p ≤ 100 dbar` | **0,08** kg/m³ | La capa de mezcla tiene turbulencia por viento: pequeñas inversiones son **reales** y no deben marcarse |
| `p > 100 dbar` | **0,03** kg/m³ | Agua estratificada y estable: ahí una inversión es sospechosa de entrada |

La tolerancia se elige por la presión del **nivel inferior** del par, que es el que se marca.
Se evalúa sobre la **diferencia** de densidad (kg/m³), no sobre la derivada por metro: es la
forma que fija `Contract_new_methodology.txt` y la habitual en QC oceanográfico (GTSPP, Argo).

Dos tests fijan exactamente la diferencia entre capas: un escalón de −0,05 kg/m³ **se tolera** a
10 m y **se marca** a 300 m. Es el mismo dato; lo que cambia es dónde está.

Se marca el **nivel inferior** del par, que es el sospechoso. Donde falta salinidad o no está
instalado `gsw`, la comprobación devuelve *no evaluada*, nunca *fallida*: "no he podido
comprobarlo" no es lo mismo que "está mal".

Las coordenadas salen del centroide del radial
(`_RADIAL_REFERENCE_COORDS`: Vigo, Coruña, Cudillero, Gijón, Santander), con `43.5 N, 6.0 W` como
respaldo. Solo se usan para la conversión de salinidad práctica a absoluta, que es una corrección
de orden 0,1 % y apenas varía dentro del Cantábrico.

### B.4 Todo se calcula dentro de un tramo monótono

Las tres puertas, y también las features de la Capa 2, usan
`monotonic_depth_segment_bounds(z)`. Si la profundidad **retrocede más de 1,5 m**, se interpreta
que empieza otro lance y no se calcula nada que cruce esa frontera. Sin esto, el fondo de un
lance y la superficie del siguiente producirían un gradiente inventado de decenas de grados por
metro. Es la misma definición que ya usaba el contrato; ahora está extraída a una sola función
pública que comparten los tres módulos.


### B.5 Salto vertical — `check_vertical_jump`

La única regla **no crítica** de la capa, y la única que produce Flag 3. Mide el cambio entre dos
niveles adyacentes con las mismas bandas de Δz que ya usaba el contrato de forma agregada:

```
salto(i) = | v_i - v_{i-1} |        evaluado solo si  2,5 m <= z_i - z_{i-1} <= 15 m
```

| Banda | Δz | Aviso T → Flag 3 | Error T → Flag 4 | Aviso S | Error S |
|---|---|---|---|---|---|
| B | 2,5–5 m | ≥ 8 °C | ≥ 23 °C | ≥ 3 PSU | ≥ 8 PSU |
| C | 5–15 m | ≥ 10 °C | ≥ 24 °C | ≥ 4 PSU | ≥ 10 PSU |

Pares con Δz < 2,5 m se ignoran porque a esa distancia la diferencia es ruido del sensor; con
Δz > 15 m se ignoran porque ya no es un gradiente local. Se marca el **nivel inferior** del par, y
un nivel que ya es error no se degrada a aviso.

Lo que cambia respecto al contrato no son los umbrales, que son idénticos, sino que aquí se sabe
**qué nivel** produjo el salto. El contrato solo podía decir "3 perfiles con saltos moderados", y
con eso no se puede marcar una fila.

**No produce falsos positivos en las termoclinas reales:** una caída de 1,2 °C/m sostenida da
saltos de 6 °C en 5 m, por debajo del aviso de 10 °C de la banda C. Lo comprueba
`test_real_thermocline_is_not_suspect`.

### B.6 Filas sin medida — `check_missing`

Flag 9 para la fila que no trae **ninguna** variable medida (ni T ni S), o que no trae
profundidad, porque sin ella la medida no se puede situar en la columna de agua.

Si falta **solo** la salinidad, la fila **no** es Flag 9: la temperatura sigue siendo un dato
calificable, y la salinidad queda sin evaluar en las pruebas que la usan — que es lo que ya hacía
la inversión de densidad.
---

## Parte C — El Isolation Forest

### C.1 Qué hace el algoritmo, en una frase

Construye árboles que parten los datos por cortes al azar y mide **cuántos cortes hace falta
para aislar cada fila**. Lo que se aísla con pocos cortes es raro. No sabe nada de oceanografía:
solo sabe qué es raro en los números que le des. Por eso **lo único que importa de verdad es qué
números le das**.

### C.2 El problema que teníamos: la termoclina

Antes, el IF recibía todas las columnas numéricas: T, S, profundidad y cualquier extra del CTD.
Pero en un perfil la estructura dominante es la termoclina: la temperatura cae varios grados en
pocos metros. Eso es física real, no un error. Un algoritmo al que solo le has mostrado
temperatura y profundidad aísla precisamente esos niveles, y acabábamos marcando como sospechosa
la parte más valiosa del perfil.

**La solución no es cambiar de algoritmo, es cambiar de variables.** En lugar de darle el valor,
se le da la *sorpresa*: cuánto se aparta el valor de lo esperado.

### C.3 Las seis features

Fichero: `src/ieo/transform/qc_features.py`. Matriz `X ∈ R^(N×6)`:

```
X_i = [ T_res(i), S_res(i), |dT/dz|(i), |dS/dz|(i), spike_T(i), spike_S(i) ]
```

**1 y 2 — Residuo climatológico.** Distancia tipificada a lo normal *a esa profundidad*:

```
T_res(i) = | T_i - mediana_clima(bin, mes, estación) | / max(dispersión_clima, 0.01)
```

Se lee así: *"este valor está a 7 desviaciones de lo normal para esta estación, este mes y esta
profundidad"*. Al normalizar por profundidad, la termoclina deja de ser una anomalía: se compara
agua de 50 m con agua de 50 m.

**3 y 4 — Gradiente vertical.** Cuánto cambia por metro, en valor absoluto:

```
|dT/dz|(i) = | (T_i - T_{i-1}) / (z_i - z_{i-1}) |      si z_i - z_{i-1} > 0.1 m
```

Se toma el módulo porque informa la magnitud del cambio, no si el perfil sube o baja. El primer
nivel de cada tramo no tiene predecesor y recibe **la mediana del tramo, no 0**: un nivel sin
derivada no es un nivel tranquilo.

**5 y 6 — Spike.** Distancia a la recta que une a los dos vecinos:

```
spike_T(i) = | T_i - (T_{i-1} + T_{i+1}) / 2 |
```

**Esta es la feature que resuelve el problema de la termoclina.** Una rampa monótona, aunque sea
brutal, da spike ≈ 0, porque el punto está sobre la recta entre sus vecinos. Solo un nivel que
salta y vuelve se separa. Medido en el test de regresión:

| | Gradiente máximo | Spike máximo |
|---|---|---|
| Termoclina real (−12 °C en 10 m) | 1,20 °C/m | **0,60** |
| Pico inyectado de un solo nivel (+6 °C) | — | **6,00** |

Un factor diez de separación con la misma caída térmica. El contrato por bandas de Δz no podía
distinguirlos; esta feature sí.

### C.4 Ninguna columna se escala

El Isolation Forest parte por una variable a la vez, así que es invariante a reescalados
monótonos por columna. Las seis son no negativas, de modo que **"más grande" siempre significa
"más raro"**. Un test lo fija (`test_feature_matrix_shape_and_sign`).

### C.5 La climatología: de dónde sale "lo normal"

Fichero: `src/ieo/transform/climatology.py`. Tabla cacheada en
`data/climatology/ctd_clim.parquet`, con una fila por (ámbito, celda, variable) y columnas
`median`, `spread`, `n`.

**Se usa mediana y MAD escalada (1,4826 × MAD), no media y sigma.** La razón es importante: la
serie histórica contiene todavía los mismos errores que estamos buscando. Un puñado de valores
absurdos mueve una media, pero no una mediana.

**Bins de profundidad:** 5 m hasta 50 m, 10 m de 50 a 200 m, 25 m por debajo. Finos donde la
variabilidad es alta, gruesos donde el agua es homogénea.

**Cadena de respaldo** si una celda tiene menos de 10 muestras históricas:

```
1. estación + bin + mes      (lo más específico)
2. estación + bin            (cualquier mes)
3. radial + bin + mes        (vecinos del mismo radial)
4. mediana/MAD del propio perfil en ese bin      ← ámbito "profile"
```

El ámbito que se acabó usando se guarda **fila a fila** en el audit, columna
`climatology_scope`, para que un revisor sepa con qué se comparó el dato.

**Se construye antes del paso 02**, en `cli.py`, porque `run_qc_batch` reparte los perfiles entre
procesos y ningún trabajador ve el conjunto completo.

### C.6 Qué filas entrenan el modelo

Dos reglas que no son evidentes y que conviene entender juntas.

**Primera: las filas que ya fallaron la física no entrenan.** No es solo que estén mal: mientras
siguen dentro de la matriz, desplazan los cortes aleatorios de los árboles y contaminan la
puntuación de **todas las demás filas del estrato**. No necesitan al modelo —ya tienen Flag 4 por
física— así que salen del entrenamiento y quedan sin puntuar. En el audit se ven con
`stratum = "_not_evaluated"` y `anomaly_score` nulo.

**Segunda: estratificación con respaldo.** Se entrena **un modelo por estrato**:
`radial_id` × banda de profundidad, con bandas `(0-20]`, `(20-100]`, `(100-∞)`. Lo que es raro a
5 m en Vigo no es lo que es raro a 500 m en Santander.

Si un estrato no reúne **10 filas elegibles**, sus filas no se descartan: se puntúan con un
modelo entrenado sobre **todas** las filas elegibles de ese radial, con la etiqueta
`<radial>|merged`. Esto importa más de lo que parece. Con muestreo cada 5 m, la banda `0-20 m`
solo recoge 3 niveles (5, 10 y 15 m), de modo que **la capa de mezcla se quedaba
sistemáticamente sin evaluar** — justo la parte de la columna con más ruido de sensor. En la
corrida demo el resultado es visible:

| | Sin evaluar |
|---|---|
| Antes del respaldo | 9 de 120 niveles (3 por perfil, los más superficiales) |
| Con el respaldo | **0** |

Solo si ni agrupando por radial se llega al mínimo, las filas quedan **no evaluadas** (Flag 2).

> **Salvedad honesta:** las puntuaciones de estratos distintos vienen de modelos distintos, así
> que no son estrictamente comparables entre sí, y el umbral de la Capa 4 es único para todas.
> Esto ya era cierto antes entre bandas; el estrato `merged` no lo empeora, pero tampoco lo
> resuelve. Si en el futuro hace falta, lo correcto sería un umbral por estrato.

### C.7 La puntuación y su signo

```
S(x) = - decision_function(X)
```

El signo está invertido respecto a sklearn **a propósito**, para que más grande = más anómalo.
Antes era al revés y los números no se podían leer de un vistazo; ahora el umbral se lee
directo.

### C.8 Parámetros

| Parámetro | Antes | Ahora | Por qué |
|---|---|---|---|
| `contamination` | `0.05` fijo | `"auto"` | El 5 % fijo condenaba exactamente el 5 % de cada estrato, pasase lo que pasase |
| `n_estimators` | 200 | 150 | Valor de la metodología; se sigue escalando a la baja en perfiles pequeños (mínimo 48) |
| `random_state` | 42 | 42 | Reproducibilidad |
| `min_rows_per_stratum` | — | 10 | Nuevo: por debajo, se usa el estrato de respaldo del radial |
| Features | todas las numéricas | las 6 de residuos | El cambio de fondo |

---

## Parte D — El umbral (calibración con experto)

Fichero: `src/ieo/observability/hitl.py`.

El IF da una puntuación continua, no un veredicto. Convertirla en veredicto exige trazar una
línea, y **no hay forma puramente estadística de elegir dónde**: solo un oceanógrafo sabe si un
nivel raro es una sonda averiada o una intrusión real de agua distinta.

El flujo previsto:

1. El pipeline escribe `outputs/reports/qc_candidates_<run_id>.csv` con los 50 niveles de mayor
   puntuación y una columna `etiqueta_experto` vacía.
2. Alguien la rellena una vez: `1` = fallo de sensor, `0` = hidrografía real.
3. Se ejecuta el comando, que elige el umbral que maximiza el **índice J de Youden**:
   `J = TPR − FPR`. J pesa igual los dos errores posibles: tirar un dato bueno y dejar pasar uno
   malo.

   ```bash
   python -m ieo calibrate-qc outputs/reports/qc_candidates_<run_id>.csv
   ```

4. El umbral se guarda en `data/qc_calibration/threshold.json` y las ejecuciones siguientes lo
   leen. Cambiar el umbral **invalida la caché del paso 02**, así que la corrida siguiente
   recalcula el QC de todos los perfiles en lugar de reutilizar flags antiguos.

**Mientras ese fichero no exista, el IF no condena a nadie.** Solo las puertas físicas producen
Flag 4. Arrancar en frío sin umbral es mejor que arrancar con un umbral inventado. Verificado en
`test_without_a_calibrated_threshold_only_physics_condemns` y en la corrida demo (1 fila marcada,
y por `density_inversion`).

Si las etiquetas contienen una sola clase (todo bueno o todo malo) no hay nada que separar y no
se produce umbral.

---

## Parte E — Los flags y lo que sale por el otro lado

Fichero: `src/ieo/observability/qc_flags.py`.

La escala es la **IODE de nivel primario** (IOC Manuals and Guides 54, Vol. 3; registro
[NERC L34](https://vocab.nerc.ac.uk/collection/L34/current/)), que tiene exactamente cinco
códigos. **No existe el 0**: el `0 = no quality control` pertenece a
[L20, el esquema de SeaDataNet](https://vocab.nerc.ac.uk/collection/L20/current/), que es otro
vocabulario.

| Flag | Definición oficial | Cuándo lo asignamos |
|---|---|---|
| **1** | Good — *passed documented required QC tests* | Pasó todo y queda por debajo del umbral |
| **2** | Not evaluated, not available or unknown — *no QC test performed* | Su estrato no se pudo evaluar, ni siquiera con el respaldo del radial |
| **3** | Questionable/suspect — *failed non-critical or subjective test(s)* | Salto vertical **moderado** (severidad WARNING del contrato) |
| **4** | Bad — *failed critical documented QC test(s)* | Falló una regla física crítica (rango, sensor congelado, inversión de densidad, salto vertical extremo) **o** `S(x) ≥ umbral` |
| **9** | Missing data | La fila no trae ninguna medida (ni T ni S), o no trae profundidad |

**Precedencia: `9 > 4 > 3 > 2 > 1`.**

- El **9** manda sobre todo: sin dato no hay nada que calificar, ni para condenarlo.
- El **4** antes que el 3: un fallo crítico manda sobre un aviso.
- El **3** antes que el 2: una fila que falló un test no crítico **sí fue evaluada**, y eso
  informa más que "no la he mirado".
- La física se evalúa **antes** que el estado del modelo. Tras excluir del entrenamiento las
  filas que fallan la Capa 1 (G2-1), esto ya no es una preferencia sino un requisito: esas filas
  llegan a la Capa 5 sin puntuación, y con el otro orden saldrían como Flag 2 en lugar de Flag 4.

Tests: `tests/test_qc_flags.py` cubre los cinco códigos y las cuatro reglas de precedencia.

### Artefactos por perfil

| Fichero | Contenido |
|---|---|
| `*.ctd_clean.parquet` | Filas **utilizables** (Flag 1, 2 y 3), con `qc_flag`, `qc_reason`, `anomaly_score` |
| `*.ctd_anomalies.parquet` | Filas Flag 4 |
| `*.ctd_anomaly_audit.parquet` | **Una fila por nivel**, siempre |

Columnas del audit: `run_id`, `source_file`, `row_id`, `qc_flag`, `qc_reason`, `is_anomaly`,
`anomaly_score`, `threshold`, `reason` (modo de features), `climatology_scope`, `stratum`,
`top_features`.

`stratum` dice con qué modelo se puntuó la fila: `<radial>|<banda>` si su banda tenía datos
suficientes, `<radial>|merged` si se usó el respaldo por radial, y `_not_evaluated` si la fila
salió del entrenamiento (porque falló la física) o no se pudo evaluar.

`clean` y `anomalies` son ahora **dos vistas de la columna de flag**, no dos caminos distintos.
Se mantienen con los mismos nombres para que el visor siga funcionando sin cambios.

Las filas Flag 2 y Flag 3 **viajan dentro de `clean`**: no están condenadas. Las Flag 9 y Flag 4
quedan fuera. Todas llevan su flag, y desde G2-7 los informes, la bitácora, el visor y el smoke
lo leen, así que nadie debería confundir una Flag 2 con un dato verificado.

### `top_features`: por qué se marcó

Solo se calcula para las filas condenadas, por z-score robusto sobre la matriz. Con la matriz
canónica se lee directamente:

- domina `feat_spike_t` → pico de un nivel, ruido de sensor
- domina `feat_t_res` → el perfil entero está desplazado respecto a la climatología, lo que
  apunta más a calibración que a ruido
- domina `feat_grad_t` → escalón brusco, posible mezcla de lances

---

## Parte F — El recorrido de una fila, paso a paso

Tomemos un nivel real de `04_anomaly_stress_test.cnv`: 50 m, 34,5 °C, 35,505 PSU.

| Paso | Qué ocurre | Resultado |
|---|---|---|
| Puerta de ingesta | El `.cnv` tiene cabecera y columnas | Pasa |
| Canónico | `profundidad_m=50.0`, `temperatura_c=34.5`, `salinidad_psu=35.505` | Fila creada |
| Contrato agregado | 34,5 °C está dentro de `[-2.5, 40]` | Sin violación de rango |
| Puerta 1 · rango | Dentro de rango | Pasa |
| Puerta 2 · congelado | El valor cambia con la profundidad | Pasa |
| Puerta 3 · densidad | 34,5 °C a 50 m con 35,5 PSU genera agua mucho más ligera que la de encima. A 50 dbar la tolerancia es la laxa (0,08 kg/m³) y aun así la supera con holgura | **Falla** |
| Capa 2 · features | Se calculan igualmente | 6 valores |
| Capa 3 · IF | **Sale del entrenamiento**: ya está condenada y dentro de la matriz distorsionaría a sus vecinas | Sin puntuación, `stratum="_not_evaluated"` |
| Capa 4 · umbral | No hay `threshold.json` | Sin umbral |
| Capa 5 · flag | Trae medida (no es 9) y falló una regla crítica | **Flag 4**, `qc_reason="density_inversion"` |

Efecto medible de esa exclusión: el estrato `gijon|20-100` de ese perfil entrena con **15** filas
en lugar de 16. La fila mala ya no vota.

Resultado de la corrida demo completa (3 perfiles, 120 niveles):

| Perfil | Filas | Flag 1 | Flag 2 | Flag 3 | Flag 4 | Flag 9 |
|---|---|---|---|---|---|---|
| `01_happy_path_Gijon` | 40 | 40 | 0 | 0 | 0 | 0 |
| `02_happy_path_Santander` | 40 | 40 | 0 | 0 | 0 | 0 |
| `04_anomaly_stress_test` | 40 | 38 | 0 | **1** | **1** | 0 |

Las dos filas marcadas del perfil de estrés, con su motivo:

| z | T | S | Flag | Motivo |
|---|---|---|---|---|
| 50,0 m | 34,50 °C | 35,505 | **4** | `density_inversion` |
| 55,0 m | 13,97 °C | 35,506 | **3** | `vertical_jump_moderate` |

La segunda es la *recuperación* de la primera: 20,5 °C de caída en 5 m, que cae en la banda C
(aviso ≥ 10 °C, error ≥ 24 °C). Que el vecino de un dato imposible salga como dudoso y no como
condenado es exactamente el comportamiento buscado.

Dos lecturas importantes de esta tabla:

- **Las termoclinas de los dos perfiles limpios no se tocan**, ni por el IF ni por la regla
  nueva de salto vertical: los 80 niveles salen en Flag 1. Antes, con `contamination=0.05`, se
  habría condenado en torno a un 5 % de cada estrato sin que hubiera nada mal en esas filas.
- **Ya no queda ningún Flag 2.** Los tres niveles más superficiales de cada perfil (5, 10 y 15 m)
  se evalúan ahora con el estrato `<radial>|merged`. Antes del respaldo quedaban sin evaluar,
  porque la banda `0-20 m` con muestreo cada 5 m solo reúne tres niveles.
- **El Flag 3 saca a la luz algo que ya estaba ahí.** El salto de 55 m existía desde el principio
  y el contrato lo contaba de forma agregada ("1 perfil con saltos moderados"); ahora se sabe
  **qué nivel** es.

---

## Parte G — Cabos sueltos

Esto es lo que **no** está hecho. Dividido en tres grupos según lo que significa cada cosa.

### G1 · Diferencias deliberadas con la metodología

Decisiones tomadas a conciencia; están aquí para que las confirmes o las revoques, no porque sean
errores.

| # | Metodología | Implementado | Motivo |
|---|---|---|---|
| G1-1 | "No evaluado" va primero | La física gana | Una inversión de densidad es un hecho; no depende de que el modelo entrenara. Tras G2-1 esto es además necesario: las filas que fallan la física salen del entrenamiento, así que llegan a la Capa 5 *sin* evaluar, y con el otro orden acabarían en Flag 2 en lugar de Flag 4 |
| G1-2 | `Contract_new_methodology` pide rango de **presión** (−5 a 12000 dbar) y **conductividad** (≥ 0) | No implementado | Acordaste limitar todo el procesado a temperatura y salinidad |
| G1-3 | Spike en forma QARTOD estricta (resta la variación local permitida) | Forma simple | Es la forma que indica `IF_new_methodology`; la variante estricta queda pendiente de un flag de configuración |

### G2 · Huecos reales, por orden de importancia

> **Resueltos:** G2-1, G2-2, G2-7, G2-8, G2-9, G2-10 y G3-11 el 2026-10-18; G2-3, G2-4 y G2-5 el
> 2026-10-19. Se dejan descritos, con su arreglo y su verificación, porque explican por qué el
> sistema se comporta como se comporta. **G2-6 queda parcialmente resuelto** y es el único hueco
> que sigue abierto en este bloque.

**~~G2-1~~ · RESUELTO — El IF se entrenaba con las filas que ya habían fallado la física.**

`Contract_new_methodology.txt` §3 es explícito: *"Records flagged with QC Flag = 4 by Layer 1 are
quarantined immediately and excluded from the Isolation Forest feature matrix"*, y da el motivo
en su apartado de propósito: *"Protecting State-Space Integrity: prevents extreme outliers from
distorting the random splits of Isolation Forest trees"*.

El resultado final ya era correcto (esas filas acababan en Flag 4 igual), pero un valor salvaje
como 95 °C seguía dentro de la matriz mientras se construían los árboles, y desplazaba los cortes
para todas las demás filas del estrato.

- **Arreglo:** `compute_anomaly_scores` recibe ahora una máscara `eligible` y entrena solo con
  `~gates.failed`. Las filas condenadas quedan sin puntuación y con `stratum="_not_evaluated"`.
- **Verificación:** `test_rows_failing_physics_are_excluded_from_training`, y en la corrida demo
  el estrato `gijon|20-100` del perfil de estrés entrena con 15 filas en vez de 16.
- **Efecto colateral previsto y confirmado:** excluir filas reduce el tamaño de los estratos. Eso
  habría dejado más filas sin evaluar, y es parte de la razón por la que G3-11 se arregló a la
  vez.

**~~G2-2~~ · RESUELTO — La tolerancia de inversión de densidad no distinguía capas.**

Había un único umbral de 0,03 en toda la columna, de modo que se habría sobre-marcado la capa de
mezcla superficial, que es donde hay más datos. No se vio en la demo porque los perfiles
sintéticos no tienen turbulencia realista en superficie.

- **Arreglo:** dos tolerancias (`density_dt_upper_kg_m3= 0.08` para `p ≤ 100 dbar`,
  `density_dt_deep_kg_m3 = 0.03` por debajo), elegidas por la presión del nivel marcado. El test
  pasó además de la derivada por metro a la **diferencia** de densidad, que es la forma que fija
  la metodología.
- **Verificación:** `test_small_inversion_is_tolerated_in_the_mixed_layer` y
  `test_same_small_inversion_is_flagged_in_deep_water`: el mismo escalón de −0,05 kg/m³ se tolera
  a 10 m y se marca a 300 m.
- **Comprobado que no abre la mano de más:** la inversión real de
  `04_anomaly_stress_test.cnv` está a 50 m, donde ahora rige la tolerancia laxa, y se sigue
  detectando.

**~~G2-3~~ · RESUELTO — Flag 0 frente a Flag 2. La versión anterior de este documento se
equivocaba al plantearlo.**

Decía que eran "dos lecturas defendibles: 0 dice *no lo he mirado*, 2 dice *no lo he mirado y
probablemente esté bien*". **Eso es falso.** Al comprobar el vocabulario autoritativo (registro
NERC L34, que publica la escala de IOC Manuals and Guides 54, Vol. 3) resulta que:

- La escala IODE de nivel primario tiene **exactamente cinco códigos: 1, 2, 3, 4 y 9.**
  **No existe el 0.**
- El **2** se define literalmente como *"Not evaluated, not available or unknown — used for data
  when **no QC test performed** or the information on quality is not available"*. Es nuestro caso
  palabra por palabra.
- El `0 = no quality control` que estaba implementado pertenece a **L20, el esquema de
  SeaDataNet**, que es un vocabulario distinto (13 códigos, con letras `A`, `B`, `Q`). Mezclarlos
  era un error de procedencia, no una elección.

- **Arreglo:** adoptada la escala IODE completa. `FLAG_NOT_EVALUATED` vale ahora **2**.
- **Migración:** los Parquet generados antes de este cambio llevan 0. El visor y el smoke
  aceptan `{0, 2}` como "sin evaluar" para no romper la lectura de corridas antiguas; los
  informes nuevos solo emiten 2.

**~~G2-4~~ · RESUELTO — Flag 3 para los avisos del contrato.**

La definición oficial del 3 es *"Failed **non-critical** documented metric or **subjective**
test(s)"*, que describe exactamente lo que son los `WARNING` del contrato: umbrales no críticos y
en parte subjetivos.

- **Arreglo:** `check_vertical_jump()` evalúa el salto vertical **por fila**, con las mismas
  bandas de Δz y los mismos umbrales que ya usaba el contrato de forma agregada. La severidad
  WARNING produce **Flag 3** y la severidad ERROR produce **Flag 4**.
- **Verificación:** `tests/test_physical_gates.py` — un salto de 10 °C en 4 m es Flag 3, uno de
  30 °C en 4 m es Flag 4, y un Δz fuera de `[2,5; 15]` m no se evalúa. Las termoclinas de los dos
  perfiles limpios de la demo siguen enteramente en Flag 1: la regla nueva no introduce falsos
  positivos.
- **En la corrida demo apareció un Flag 3 que antes era invisible:** el nivel de 55 m del perfil
  de estrés, donde la temperatura cae de 34,50 a 13,97 °C en 5 m. Es la *recuperación* del valor
  imposible de 50 m que ya está en Flag 4. Que el vecino de un dato malo salga como dudoso y no
  como condenado es precisamente el comportamiento que se busca.

> **Decisión confirmada (2026-10-19):** el salto vertical de severidad ERROR va a **Flag 4** y el
> de severidad WARNING a **Flag 3**. El motivo de no dejar el ERROR solo en Flag 3 era evitar una
> incoherencia visible: un salto de 25 °C habría salido como Flag 1 mientras uno de 9 °C salía
> como Flag 3. Queda así de forma estable; revertirlo sería quitar `fail_jump` de la propiedad
> `failed` de `PhysicalGateResult`.

**~~G2-5~~ · RESUELTO — Flag 9 para los nulos.**

- **Arreglo:** `check_missing()` marca Flag 9 la fila que no trae **ninguna** variable medida
  (ni T ni S) o que no trae profundidad, porque sin ella la medida no se puede situar en la
  columna de agua.
- **Criterio explícito:** si falta **solo** la salinidad, la fila **no** es Flag 9. La
  temperatura sigue siendo un dato calificable, y la salinidad queda sin evaluar en las pruebas
  que la usan (la inversión de densidad ya lo hacía así).
- **Verificación:** `test_rows_without_any_measurement_are_missing` y
  `test_missing_salinity_alone_does_not_void_the_row`.

**G2-6 · PARCIAL — El contrato agregado y la columna de flags.**

En `pipeline_qc.py` se sigue llamando a `validate_canonical_ctd_polars`, se cuentan los `ERROR`
en `n_contract_errors` y se reportan sin que ningún flag cambie por ello. Pero el solapamiento se
ha reducido mucho: la Capa 1 cubre ya **fila a fila** el rango bruto y, desde G2-4, también el
**salto vertical por bandas de Δz**, que era la mitad de lo que faltaba.

Lo que queda fuera son las reglas de **serie mensual y tendencia interanual**
(`temp_month_to_month_jump`, `temp_annual_median_trend`, `temp_window_median_shift`,
`series_too_short_for_trend`), y **no por falta de trabajo sino por una razón conceptual**: son
propiedades de la serie temporal de una estación a lo largo de años, no de un nivel de un perfil.
Marcar con Flag 3 las 40 filas de un perfil porque la mediana anual de esa estación tiene una
pendiente sospechosa sería meter en el flag del dato una afirmación que es cierta sobre la serie.

Esos avisos pertenecen a un informe por estación, no a la columna de flag. **Decisión pendiente:**
si se quiere que consten en los datos, el sitio natural no es `qc_flag` sino una tabla aparte de
calidad por estación y año.

**~~G2-7~~ · RESUELTO — Nada aguas abajo leía `qc_flag`.**

La Capa 5 escribía flags que ningún consumidor consultaba: el trabajo estaba en el Parquet pero
era invisible para quien usa el sistema.

| Fichero | Qué lee ahora |
|---|---|
| `src/ieo/observability/quality_summary.py` | `summarize_qc_flags()`: recuento por flag, proporciones, motivos de Flag 4 ordenados por frecuencia, y umbral con su origen |
| `src/ieo/cli.py` (informe del paso 02) | Titula "flags IOC/UNESCO" y publica `n_flag_4_bad`, `n_flag_4_physical`, `n_flag_0_not_evaluated`, `threshold` y `threshold_source` |
| `src/ieo/reports/logbook.py` | Etiquetas legibles para todas esas métricas en la bitácora HTML |
| `run/app.py` | La tarjeta de la estación distingue `N Flag 4` de `N sin evaluar`, en lugar de contar solo anomalías |
| `scripts/e2e_smoke.py` | Falla si falta `qc_flag`/`qc_reason`/`anomaly_score`, si `ctd_clean` contiene alguna Flag 4 o si `ctd_anomalies` contiene algo que no sea Flag 4 |

- **Verificación:** `tests/test_quality_summary_flags.py` (6 tests) y la comprobación de las
  aserciones del smoke contra la corrida demo. En el informe del paso 02 se lee ya
  `threshold_source: uncalibrated` antes de calibrar y `expert_labels` después.

**~~G2-8~~ · RESUELTO — `run/app.py` mostraba información falsa.** La ficha del visor anunciaba
`contamination 0.05 (5 % por estrato)` y `hasta 200 árboles`. Ahora dice
`auto (sin tasa fija de datos malos)`, `hasta 150 árboles`, y añade una fila que nombra las seis
features de residuos.

**~~G2-9~~ · RESUELTO — La calibración no tenía puerta de entrada.**

`calibrate_from_csv()` existía y estaba probada, pero ningún comando la invocaba: solo se
mencionaba en un docstring. En la práctica eso significaba que el umbral no llegaba a existir y
la Capa 3 solo servía para ordenar sospechosos.

```bash
python -m ieo calibrate-qc outputs/reports/qc_candidates_<run_id>.csv
```

Imprime el umbral elegido, cuántas etiquetas se usaron, TPR, FPR y el índice J, y escribe
`data/qc_calibration/threshold.json`. Si el CSV no existe, o si el experto marcó una sola clase,
devuelve código 1 con un mensaje que explica qué falta.

- **Verificación:** `tests/test_calibrate_qc_cmd.py` (4 tests) y la prueba de extremo a extremo:
  con 20 etiquetas sintéticas el comando fijó el umbral en `S(x) >= 0.165128` (TPR 100 %,
  FPR 0 %, J = 1,000) y la ejecución siguiente pasó de 1 fila Flag 4 a 10 (1 por física, 9 por el
  IF). *Las etiquetas de esa prueba son inventadas, así que el umbral es artificialmente bajo; lo
  que demuestra es que el circuito funciona, no cuál es el umbral correcto.*

**~~G2-10~~ · RESUELTO — La caché del paso 02 no conocía el umbral ni la climatología.**

`pipeline_cache.py` identificaba un artefacto por el `sha256` **del `.cnv` de origen** y nada
más. Si se calibraba el umbral o cambiaba la climatología, el `.cnv` no había cambiado, así que
`try_copy_cached_qc_triplet` devolvía artefactos QC viejos calculados con otra frontera de
decisión. **Era el único cabo suelto que podía dar un resultado silenciosamente incorrecto.**

- **Arreglo:** `qc_config_fingerprint()` resume el `sha256` de `ctd_clim.parquet` y de
  `threshold.json` (un fichero ausente cuenta como `none`, de modo que *empezar* a tener umbral
  también cambia la huella). Se guarda en el manifiesto como `qc_fingerprint` y se exige que
  coincida antes de reutilizar nada. Los artefactos cacheados antes de este cambio no llevan
  huella y se rechazan.
- **Verificación:** `tests/test_qc_cache_fingerprint.py` (7 tests) y, en la prueba de extremo a
  extremo, la huella del manifiesto pasó de `16226a00c4e7fff0` a `37a347b3caae9baf` al calibrar,
  de modo que la corrida siguiente recalculó el QC en lugar de reutilizar los flags sin umbral.

### G3 · Detalles menores y riesgos no verificados

**G3-1 · `profundidad_m` puede contener decibares, no metros.** En `canonical_schema.py` la lista
`_DEPTH_SOURCE_CANDIDATES` prioriza columnas de profundidad (`deps`, `depsm`, `depth`) pero cae a
columnas de **presión** (`prdm`, `prsm`, `press`, `pr`, `prse`) cuando no hay profundidad. Si eso
ocurre, `check_density_inversion` pasa decibares a `gsw.p_from_z` como si fueran metros. El error
en σ₀ es de orden 1 % y no cambia el signo de la inversión, así que la comprobación sigue siendo
válida, pero no se registra por fichero de qué columna vino la profundidad.

**G3-2 · Paso mínimo del test de sensor congelado.** La metodología habla de `ΔP > 1.0 dbar`;
implementado `0.1 m`. Más sensible, es decir detecta más. Con una sonda de alta frecuencia podría
dar falsos positivos en tramos donde la sonda baja muy despacio.

**G3-3 · Coordenadas aproximadas.** Se usa el centroide del radial, no la posición real del cast,
que **sí está** en la cabecera del `.cnv` (`cnv_radial.py` la parsea) pero no llega al Parquet
canónico. Irrelevante para σ₀; relevante si algún día se añade la validación geográfica.

**G3-4 · No hay validación geográfica (QARTOD Test 3).** `Contract_new_methodology.txt` §1.D pide
comprobar `lat ∈ [-90, 90]`, `lon ∈ [-180, 180]` y una máscara de tierra. No existe nada de esto.
Requiere primero resolver G3-3.

**G3-5 · No hay comprobación de monotonía de presión (§1.E).** Se **segmenta** el perfil cuando la
profundidad retrocede más de 1,5 m, pero no se marcan ni los niveles duplicados ni los pasos
negativos pequeños, y no se trunca la cola no monótona.

**G3-6 · No se calcula la métrica de referencia de fallo de hardware.** La metodología dice que la
tasa de fallo catastrófico típica es del **0,1 % al 0,3 %** de las medidas brutas. Sería el
control de cordura más barato que tenemos — si la tasa de Flag 4 por física se va al 5 %, algo va
mal en el pipeline, no en el mar — y no se calcula en ningún sitio.

**G3-7 · La climatología no se ha probado con historia real.** En la demo (3 perfiles) **todas**
las celdas tienen `n` entre 1 y 4, por debajo del mínimo de 10, así que los residuos caen siempre
al respaldo `profile`. La lógica de la cadena de respaldo y del emparejamiento de claves está
cubierta por tests unitarios con tablas sintéticas (`tests/test_climatology.py`), pero el
comportamiento con décadas de radiales está sin observar. Hasta entonces, las features 1 y 2
aportan menos de lo que aportarán.

**G3-8 · La climatología se reconstruye en cada ejecución.** No hay invalidación por cambio del
conjunto de canónicos: se recalcula siempre y se sobrescribe. Con pocos perfiles es instantáneo;
con el archivo histórico completo habrá que cachearla de verdad.

**G3-9 · `sali_large_vertical_jump` y `sali_moderate_vertical_jump` no están en el diccionario
`_MAP`** de `format_contract_warning_postchart`, así que en el visor salen con título genérico en
lugar de uno legible. Los códigos se generan como `f"{kind[:4]}_…"`, y para salinidad eso da
`sali_`, no `sal_`.

**~~G3-11~~ · RESUELTO — La banda de superficie casi nunca se evaluaba.** Consecuencia directa
de combinar la banda `0-20 m` con un muestreo cada 5 m: solo caían 3 ó 4 niveles en el estrato
más somero, por debajo del mínimo de 10, de modo que **la capa de mezcla quedaba
sistemáticamente sin evaluar** — justo la parte de la columna con más ruido de sensor y más
variabilidad, la que más interesa vigilar.

- **Arreglo:** estrato de respaldo `<radial>|merged`. Una banda que no reúne el mínimo se puntúa
  con un modelo entrenado sobre todas las filas elegibles de su radial, en lugar de quedarse sin
  evaluar. Se descartó ensanchar la primera banda: eso habría mezclado superficie y termoclina en
  un mismo modelo para todos los perfiles, no solo para los que lo necesitan.
- **Verificación:** `test_surface_band_is_evaluated_via_the_merged_stratum` y
  `test_merged_stratum_only_absorbs_the_short_bands`. En la corrida demo las filas sin evaluar pasaron de
  9 de 120 niveles a **0**, y los niveles de 5, 10 y 15 m aparecen con `stratum="<radial>|merged"`.
- **Lo que sigue abierto:** la salvedad del apartado C.6 — un único umbral para puntuaciones que
  vienen de modelos distintos.

**G3-10 · Cuatro tests fallan, ninguno por este trabajo.**

| Test | Causa |
|---|---|
| `test_pipeline_qc.py::test_qc_outputs_up_to_date` | La unidad `H:` tiene granularidad de `mtime` de 2 s (sistema de ficheros tipo FAT). Comprobado: dos escrituras separadas 0,4 s dan la misma marca de tiempo. El test usa `sleep(0.05)` |
| `test_pipeline_runs.py::test_clean_parquet_cache_token_changes` | Misma causa |
| `test_contract.py::test_monthly_ok_returns_empty` | Preexistente. Espera lista vacía con 12 meses de datos, pero `series_too_short_for_trend` se emite siempre con menos de 5 años. Código no tocado en este trabajo |

Los dos primeros deberían pasar en un disco NTFS; son intermitentes, porque dependen de si la
escritura cae o no en el mismo tic de 2 s (`test_latest_and_resolve_ui` falla unas veces y otras
no por eso mismo). El tercero es un test mal planteado o una regla demasiado ruidosa: hay que
decidir cuál de las dos cosas.

Estado de la suite: **174 pasan**, 3 fallan por las causas de arriba.

---

## Cómo comprobarlo tú mismo

```bash
python -m pytest -q
```

```bash
python -m pytest tests/test_physical_gates.py tests/test_qc_features.py tests/test_qc_flags.py tests/test_hitl.py tests/test_climatology.py tests/test_anomaly_readonly.py -v
```

Para una corrida completa hacen falta `.cnv` en `data/cnv/`. Los de demostración están en
`data/demo_cnv/`:

```bash
python run/main.py
```

Para calibrar el umbral, una vez etiquetado el CSV de candidatos:

```bash
python -m ieo calibrate-qc outputs/reports/qc_candidates_<run_id>.csv
```

Después, los sitios donde mirar:

| Qué quieres ver | Dónde |
|---|---|
| Flags por nivel | `outputs/runs/<run_id>/data/*.ctd_anomaly_audit.parquet` |
| Qué puerta falló | Columna `qc_reason` del audit |
| Con qué se comparó cada fila | Columna `climatology_scope` del audit |
| Con qué modelo se puntuó | Columna `stratum` del audit (`<radial>\|<banda>`, `<radial>\|merged` o `_not_evaluated`) |
| Reparto por flag de una corrida | `n_flag_1_good` … `n_flag_9_missing` en `checkpoints/02_anomalies.metrics.json` |
| La tabla climatológica | `data/climatology/ctd_clim.parquet` |
| Candidatos para etiquetar | `outputs/reports/qc_candidates_<run_id>.csv` |
| El umbral vigente | `data/qc_calibration/threshold.json` (no existirá hasta que calibres) |
| Si el umbral está calibrado | `threshold_source` en `checkpoints/02_anomalies.metrics.json`: `uncalibrated` o `expert_labels` |
| Qué configuración produjo la caché | `qc_fingerprint` de cada entrada en `outputs/pipeline_manifest.json` |

---

## Resumen del estado

| Módulo de la metodología | Estado |
|---|---|
| 1 · Contrato físico — rango bruto | Hecho (T y S) |
| 1 · Contrato físico — sensor congelado | Hecho |
| 1 · Contrato físico — inversión de densidad | Hecho, con tolerancia por capas (0,08 / 0,03 kg/m³) |
| 1 · Contrato físico — geografía y monotonía de presión | **No hecho** (G3-4, G3-5) |
| 2 · Features de residuos | Hecho; climatología sin probar con historia real (G3-7) |
| 3 · Isolation Forest sobre la matriz | Hecho, excluyendo del entrenamiento las filas ya condenadas |
| 4 · Calibración con experto | Hecho, con comando `ieo calibrate-qc`; **pendiente de etiquetas reales** |
| 5 · Flags IOC/UNESCO | Escala IODE completa (1/2/3/4/9), leída por informes, bitácora, visor y smoke |

### Lo que queda

La escala de flags está completa y conforme al estándar. Lo que queda:

1. **G3-4 y G3-5** — validación geográfica (QARTOD Test 3) y monotonía de presión. Requieren
   antes **G3-3**: que la posición real del cast, que ya está en la cabecera del `.cnv`, llegue al
   Parquet canónico. Es el bloque de trabajo más sustancial que sigue abierto.
2. **G3-6** — la métrica de referencia del 0,1–0,3 % de fallo catastrófico. Es el control de
   cordura más barato que tenemos y no cuesta casi nada.
3. **G2-6** — decidir dónde constan los avisos de serie mensual y tendencia, que no caben en un
   flag por fila. Es una decisión de diseño antes que trabajo.

El mapeo del salto vertical (ERROR → Flag 4, WARNING → Flag 3) quedó confirmado el 2026-10-19;
el razonamiento está en G2-4.

**Y una advertencia que no es un cabo suelto sino una condición de uso:** hasta que alguien
etiquete candidatos reales y ejecute `ieo calibrate-qc`, el Isolation Forest **no condena nada**.
Es deliberado, pero significa que hoy la detección efectiva es solo la de las puertas físicas.
Ver G3-7: la climatología tampoco rinde todavía, por falta de historia.

Documento hermano, en inglés sencillo y con el apéndice de fórmulas:
`docs/metodologia_isolation_forest.md`.
