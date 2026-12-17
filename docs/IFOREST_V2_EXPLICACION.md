# Isolation Forest v2: qué hace, por qué y qué se ha medido

Documento de apoyo para la defensa del TFM. Explica `src/ieo/monitoring/iforest_v2.py` en lenguaje llano. La especificación formal está en [`IF.md`](IF.md). Todas las cifras salen del run `pipeline-20261216T143522Z-67e2974a` (Cudillero, estación 2, 2004–2023) y se pueden reproducir con:

```powershell
$env:PYTHONPATH = "src"; .venv\Scripts\python.exe -m ieo.monitoring.iforest_v2 --run-dir outputs\runs\pipeline-20261216T143522Z-67e2974a
```

El módulo escribe en `outputs/runs/<run_id>/iforest_v2/`: `anomalies_4d.parquet`, `anomalies_6d.parquet`, `iforest_v2_summary.json` y los CSV de revisión (`audit_top15_casts_*.csv`, `audit_control_casts_*.csv`, `audit_control_casts_p1_*.csv`). **Integración:** `python run/main.py` lo ejecuta como paso opcional `04_iforest_v2` (variable `IEO_IFOREST_V2`: `4d` por defecto, `compare` para 4D y 6D con banco sintético, `off` para omitirlo). El visor Streamlit muestra en un panel desplegable la escala, los cortes y los 15 lances de test con peor puntuación.

## 1. Idea en una página

Un perfil CTD tiene decenas de niveles con temperatura (T) y salinidad (S). El contrato determinista (`radial_contract.py`) marca lo que viola una regla física fija: un rango global, un valor congelado, una inversión de densidad, un salto brusco. No sabe qué es "normal" para Cudillero en agosto a 30 dbar.

El Isolation Forest (IF) intenta cubrir ese hueco: dado un conjunto de filas, estima qué filas son raras respecto al resto, sin que le digamos qué es un error. Funciona así: parte el espacio de variables con cortes aleatorios; un punto raro queda aislado con pocos cortes, uno corriente necesita muchos. La **puntuación** (`score_samples`) es el equivalente a cuántos cortes hacen falta, normalizado entre −1 y 0: cuanto más negativa, más raro. Equivalente clásico: un percentil muy bajo de una distribución multivariante, sin suponer que sea normal.

Antes de dárselo al IF, cada fila se convierte en variables que miden cuánto se aparta de lo normal para su época y profundidad.

## 2. Las variables

1. **Residuo de T y de S** (`t_res`, `s_res`): $(x - \text{mediana})/(1{,}4826 \cdot \text{MAD})$, con mediana y MAD calculadas por estación, mes y estrato de presión **solo con las campañas de train**. Es una puntuación z robusta: la mediana y el MAD (mediana de las desviaciones absolutas) casi no se mueven por unos pocos valores malos, a diferencia de la media y la desviación típica. El 1,4826 hace que el MAD equivalga a una desviación típica si los datos fueran normales.
2. **Gradiente vertical** (`g_t`, `g_s`): variación por dbar entre niveles vecinos. Detecta saltos y también perfiles que se quedan planos donde no deberían.
3. **Índice de picos** (`spike_t`, `spike_s`): cuánto se separa un nivel de la línea recta entre sus dos vecinos, restando lo que explicaría un gradiente real. Es el *spike test* de QARTOD generalizado para vecinos a distancias distintas.

Dos variantes: **4D** ($T_{\text{res}}$, $S_{\text{res}}$, $G_T$, $\text{Spike}_T$) y **6D** (las anteriores más $G_S$ y $\text{Spike}_S$).

**Dos decisiones que hay que saber defender:**

* **Suelo del MAD = 0,001.** Si en una celda casi todos los valores son iguales, el MAD es casi cero y cualquier diferencia diminuta daría un residuo enorme. Se usa como mínimo la resolución nominal del CTD (0,001 °C y 0,001 PSU). Se activó en 1 de 8 053 filas de train (la única fila cuya celda anual tiene un solo dato) y en ninguna de test.
* **Huecos: no se rellenan con cero.** Si faltan niveles porque se descartaron filas, el gradiente se calcula dividiendo por la distancia real en presión (si el vecino está a 4 dbar o menos). Si no hay ningún vecino a 4 dbar o menos, la fila no se puntúa. Ocurre en 149 filas de 10 452 (1,4 %), en 49 lances. Poner 0 sería afirmar que no hay gradiente en plena termoclina.

## 3. Qué filas se usan y cuáles no

Sobre 185 lances y 11 462 filas de E2 desde 2004, se descartan en este orden:

| Regla | Filas | Por qué |
|---|---:|---|
| Lance `rcan201206stC2cast001` (`E2jun2012.cnv`) | 53 | fichero crudo sin *binavg*, con *soak* y 178 rebotes de presión |
| Presión, T o S no finitas (`NaN`, `Inf`, `null`) | 882 | no hay valor que puntuar |
| `qf_contract == 4` | 74 | el contrato ya las marcó como fallo duro |
| Presión > 160 dbar | 1 | límite batimétrico de la estación |

Quedan 10 452 filas de 184 lances (184 campañas). Las filas con `qf_contract == 9` y T y S finitas (mezcla de una celda válida y una ausente en un tramo de 2 dbar) **no** se descartan; en E2 no hay ninguna, y la regla se comprueba con un test sintético.

## 4. Partición y no fuga de información

Las campañas se ordenan por fecha; el 80 % más antiguo (147 campañas, hasta el 2018-04-26) es **train** y el 20 % más reciente (37 campañas, desde el 2018-05-04) es **test**. La climatología y el modelo se calculan solo con train. Esto es evitar la *fuga de datos* (*data leakage*): que el modelo "vea" el periodo que luego se evalúa y parezca mejor de lo que es. Un test automático altera un valor de test y comprueba que ni la climatología ni las puntuaciones de train cambian.

La climatología usa tres niveles de respaldo: mensual si hay al menos 15 datos en la celda, trimestral si hay al menos 6, anual en otro caso. En train, 8 027 filas usan el nivel mensual, 25 el trimestral y 1 el anual.

## 5. Resultados reales

**Escala de puntuación (una sola en todo el documento).** `decision_function = score_samples + 0,5`; una fila es anomalía si `decision_function` es menor que el corte. El corte teórico de Liu et al. es `decision_function < 0`, que equivale a `score_samples < −0,5`. Todas las cifras de abajo están en `decision_function`. El corte calibrado es el percentil 1 de `decision_function` en train (−0,169 en 4D y −0,160 en 6D).

**Test (37 campañas), 4D frente a 6D**

| | 4D | 6D |
|---|---:|---:|
| Filas puntuables en test | 2 348 | 2 348 |
| Marcadas con el corte teórico (`< 0`) | 326 (13,9 %) | 217 (9,2 %) |
| Marcadas bajo el percentil 1 de train | 26 (1,1 %) | 28 (1,2 %) |
| Lances sin fila marcada (corte teórico) | 10 | 9 |

(Filas puntuables: 10 452 menos 149 sin vecinos = 10 303 en total; de ellas 2 348 en test.)

**Banco sintético** (23 lances limpios de test; fallos inyectados de 2, 4 y 7 veces la dispersión local; sin reentrenar). Se calcula con **dos umbrales** y hay que citar siempre cuál:

| Sistema | Umbral | Recall | Precisión | F1 |
|---|---|---:|---:|---:|
| Solo contrato | (no aplica) | 0,112 | 0,283 | 0,161 |
| IF 4D | teórico (`< 0`) | 0,560 | 0,418 | 0,479 |
| IF 6D | teórico (`< 0`) | 0,275 | 0,328 | 0,299 |
| Contrato + IF 4D | teórico | 0,597 | 0,371 | 0,457 |
| Contrato + IF 6D | teórico | 0,358 | 0,302 | 0,328 |
| IF 4D | percentil 1 de train | 0,058 | 0,394 | 0,100 |
| IF 6D | percentil 1 de train | 0,025 | 0,221 | 0,045 |
| Contrato + IF 4D | percentil 1 de train | 0,165 | 0,309 | 0,215 |
| Contrato + IF 6D | percentil 1 de train | 0,135 | 0,268 | 0,180 |

**Qué umbral usar.** El teórico de Liu et al. marca el 7,1 % (4D) y el 7,8 % (6D) de las propias filas de train: es un corte genérico, sensible pero con muchas marcas. El percentil 1 de train está calibrado en esta serie: marca ~1 % de train por construcción y, sin reentrenar, 1,1 % (4D) y 1,2 % (6D) de test, sin inflación por profundidad (§6). El precio es que casi no detecta fallos inyectados de 2–7 dispersiones locales. El banco muestra, por tanto, el límite del método: con el umbral calibrado sirve para ordenar lances y revisar los peores, no para detectar automáticamente un fallo de pocas dispersiones.

PR-AUC del IF: 0,391 (4D) y 0,320 (6D); del contrato, 0,202. El contrato detecta casi nada de lo inyectado porque los fallos están dentro de rangos globales por diseño. Por fallo (recall del IF, severidad severa): *spikes* 0,78 (4D) y 0,97 (6D); deriva 0,70 y 0,24; desacoplado T–S 1,00 y 0,84. La deriva lenta es difícil para cualquier método local.

**Caso real 2012-05** (S = 12,5 y 19,9 PSU a 4 y 6 dbar, solo `qf == 3`): 4D **no** los marca (`decision_function` +0,002 y −0,001, es decir, ≥ 0 = no anómalo con el corte teórico); 6D sí (−0,106 y −0,236; reajustando sin ese lance, −0,110 y −0,228). Es evidencia directa a favor de añadir $G_S$ y $\text{Spike}_S$.

## 6. El cambio entre pasado y futuro: lo que se ha medido

Tres hechos, por orden de importancia para la defensa.

1. **El paso y el instrumento cambian en 2013, no en 2018.** Según las cabeceras y el manifiesto: 2004–2012 SBE 25 a 2 dbar; 2013 mezcla 2 lances SBE 25plus y 8 SBE 9, todos a 1 dbar; 2014–2023 SBE 9 a 1 dbar. 2018 solo cambia el nombre de los ficheros.
2. **Tras armonizar a 2 dbar, el ruido entre niveles es estable** (MAD de la diferencia entre niveles consecutivos hasta 100 dbar, tres épocas): T 0,023 / 0,028 / 0,019 °C; S 0,0021 / 0,0024 / 0,0020. Esto es lo que justifica armonizar: el promediado no introduce un salto de ruido.
3. **Profundidad:** la profundidad máxima mediana pasa de ~104 dbar hasta 2014 a ~138 dbar desde 2015 (solo 6 de 87 lances de 2004–2012 superan 110 dbar, frente a 37 de 57 en 2013–2017 y 40 de 41 en 2018+). En train hay 869 filas por encima de 100 dbar; en test, 640.

*Covariate shift* (desplazamiento de las variables de entrada) aquí significa: las filas de test no se parecen a las de train en alguna variable, aunque no haya ningún error de medida. Su equivalente clásico es extrapolar un modelo fuera del rango en que se ajustó.

**¿Los perfiles más profundos inflan los falsos positivos?** Tasa de filas marcadas en test frente a train:

| Estrato | 4D, corte teórico | 6D, corte teórico | 4D, percentil 1 train (test) |
|---|---:|---:|---:|
| ≤ 100 dbar | 12,4 % frente a 7,4 % | 11,9 % frente a 8,6 % | 1,5 % |
| 100–125 dbar | 17,7 % frente a 4,2 % | 2,9 % frente a 1,6 % | 0,0 % |
| > 125 dbar | 18,5 % frente a 7,0 % | 0,9 % frente a 0,4 % | 0,0 % |

Respuesta honesta: **en 4D, con el corte teórico, sí hay más filas marcadas por encima de 100 dbar (2,7 a 4,2 veces las de train), pero el efecto no se explica por falta de soporte histórico**: en 100–125 dbar la climatología tiene una mediana de 73 datos por celda y todas las filas usan el nivel mensual. Además, por debajo de 100 dbar el test también marca 1,7 veces más. **Lo que realmente cambia entre train y test es la salinidad**: la mediana de $S_{\text{res}}$ en test es −1,46 dispersiones robustas por debajo de 100 dbar y −2,09 por encima (train: 0), y el 39 % de las filas de test por encima de 100 dbar tiene $|S_{\text{res}}| > 3$ (train: 9 %). En PSU, la mediana anual de $S$ está por debajo de la climatología de train en 0,08–0,15 desde 2019. Con el percentil 1 y con 6D no hay inflación en profundidad.

**¿Es local o general? Diagnóstico en E1 y E3 (solo lectura).** En superficie (≤100 dbar) el descenso respecto a 2004–2017 es parecido en las tres estaciones (2019: −0,080, −0,094 y −0,092 PSU en E1, E2 y E3; 2020: −0,284, −0,181 y −0,171). A 300–500 dbar en E3 es 2–3 veces menor y crece de forma continua (−0,040 en 2018 a −0,094 en 2023). En un mismo año, celdas de conductividad distintas (SN 2688, 4124, 3361 y 2853) dan el mismo descenso. No es, por tanto, un defecto de una celda ni algo local de una estación; tampoco es plano con la profundidad. Encaja con un cambio de masa de agua a gran escala o con un efecto común del procesado, y los datos no permiten elegir. Detalle en `IF.md` §10.5, con las preguntas para el IEO.

**Lo que no sabemos:** si ese desplazamiento de salinidad es agua más dulce, deriva del conductímetro o recalibración. Los datos no lo deciden. Hace falta una revisión experta del IEO antes de presentarlo como anomalía del océano.

## 7. Preguntas difíciles del tribunal

**¿Por qué un Isolation Forest y no un umbral de z-score por celda?**
El z-score por celda ya existe: es $T_{\text{res}}$ y $S_{\text{res}}$. El IF añade combinaciones: un par T–S o una pendiente rara pueden ser anómalos aunque cada variable por separado sea normal. Banco sintético, desacoplado T–S severo: recall 1,00 (4D) y 0,84 (6D) frente a 0,12 del contrato.

**¿El modelo ha visto los datos con los que lo evaluáis?**
No. Climatología y modelo usan solo las 147 campañas más antiguas; las 37 de test solo se transforman con esas estadísticas. Hay un test automático que lo comprueba.

**¿Por qué el 80/20 es cronológico y no aleatorio?**
Porque el uso real es detectar anomalías en datos nuevos. Una partición aleatoria mezclaría años y daría una evaluación optimista. El coste es que test difiere de train (§6).

**El test marca el 13,9 % de las filas. ¿No son demasiadas anomalías?**
El corte teórico (`decision_function < 0`, es decir `score_samples < −0,5`) no está calibrado para esta serie: en train marca el 7,1 % (4D) y el 7,8 % (6D) de las filas. Por eso se publica también el corte del percentil 1 de train (1,1 % en test). Para la revisión experta se usan los 15 lances con peor puntuación, no el corte.

**¿El desplazamiento de test es instrumental?**
El ruido entre niveles es estable entre épocas (§6), y el cambio de 2 a 1 dbar y de SBE 25 a SBE 9 ocurre en 2013, dentro de train, no entre train y test. Lo que se observa en test es un descenso de salinidad de 0,08–0,15 PSU respecto a la climatología de train. No podemos atribuirlo a un instrumento ni al océano con estos datos.

**¿Por qué el contrato no detectó la fila a 1386 dbar con 15,65 °C?**
Porque el rango global de temperatura admite ese valor en algún punto del océano. Por eso la estación lleva su propio corte batimétrico de 160 dbar: los lances reales llegan a ~148 dbar.

**¿Por qué 6D detecta mejor el caso 2012-05 y 4D mejor las derivas?**
Cada árbol elige en cada corte una variable al azar. Un salto puntual de salinidad toca `S_res`, `G_S` y `Spike_S`: 3 de las 6 variables de 6D, pero solo `S_res` (1 de 4) en 4D. Una deriva lenta de todo un tramo cambia el valor sin cambiar apenas el gradiente entre niveles; solo `T_res` (o `S_res`, según la variable afectada) la delata, y esa variable se elige en el 25 % de los cortes en 4D y en el 17 % en 6D: la señal se diluye. Es una explicación coherente con los recalls medidos (*spikes* 0,97 frente a 0,78; deriva 0,24 frente a 0,70), no un experimento aparte.

**¿4D o 6D?**
La línea base es 4D (la especificación). 6D detecta el caso real de 2012-05 y mejora los *spikes* (recall 0,97 frente a 0,78), pero pierde mucha deriva gradual (0,24 frente a 0,70) y tiene menos recall global en el banco (0,275 frente a 0,560). Se reportan ambas y no se escoge una por una sola métrica.

**¿Hay algo del IF que dependa del azar?**
El modelo usa `random_state=42`; con los mismos datos da exactamente las mismas puntuaciones. Son 100 árboles, cada uno con una submuestra de 256 filas.

## 8. Límites que hay que declarar

* El banco sintético usa fallos artificiales; sus cifras dicen cuánto detecta el método de lo que se inyecta, no de los errores reales.
* Solo 10 lances de test (4D) y 9 (6D) quedan sin ninguna fila marcada con el corte teórico; la muestra de control de 25 lances se obtiene con el corte del percentil 1.
* 4D no detecta salinidades absurdas aisladas en la capa superficial (caso 2012-05).
* `regrid_to_2dbar` no recorta la bajada; solo el lance excluido de E2 lo hace visible. Si se amplía a otras estaciones hay que revisarlo.
