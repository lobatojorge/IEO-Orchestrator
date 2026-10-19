# Reglas de `src/ieo/validation/`

Capa 1 del QC y contrato de datos. Se carga solo al trabajar en esta carpeta.

## Qué hace cada cosa

- `radial_contract.py` — contrato **agregado**: devuelve `Violation` por perfil o por serie
  ("37 filas fuera de rango"). Informa; no marca filas. Aquí viven
  `RadialContractThresholds`, la única fuente de verdad de los umbrales, y
  `monotonic_depth_segment_bounds`, la única definición de "tramo monótono" del proyecto.
- `physical_gates.py` — las mismas reglas **fila a fila**, con máscara booleana. Esto sí
  califica el dato: críticas → Flag 4, no críticas → Flag 3.
- `generic_series_contract.py` — demostrador de transferibilidad a otro dominio. **No lo usa el
  pipeline.** No añadirle reglas específicas de CTD.

## Al añadir una comprobación

1. **El umbral va en `RadialContractThresholds`**, con un comentario que diga de dónde sale el
   valor (metodología, norma QARTOD, criterio propio).
2. **Decidir la severidad explícitamente.** Crítica (Flag 4) solo si el dato es imposible, no
   solo raro. Lo raro es Flag 3.
3. **Todo cálculo vertical va dentro de un tramo monótono**, vía
   `monotonic_depth_segment_bounds`. Sin eso, el fondo de un lance y la superficie del siguiente
   producen un gradiente inventado.
4. **"No se pudo comprobar" nunca es "está mal".** Si falta un dato de entrada (p. ej. salinidad
   para la densidad), devolver `evaluated=False`, no `fail=True`.
5. **Las reglas que son propiedad de una serie temporal, no de un nivel, no caben en un flag por
   fila.** Saltos mes a mes, pendiente de la mediana anual, desplazamiento entre ventanas: eso
   pertenece a un informe por estación. Ver G2-6 en `docs/contrato_e_isolation_forest.md`.
6. Añadir el contador a `metrics` y propagarlo por `pipeline_qc.py` → informe del paso 02 →
   etiquetas de `reports/logbook.py`. Un flag que nadie lee es trabajo perdido.

## Umbrales que no se tocan sin consultar

Rango bruto (T `[-2.5, 40]` °C, S `[2, 42]` PSU), tolerancias de inversión de densidad
(0,08 kg/m³ hasta 100 dbar; 0,03 por debajo) y bandas de salto vertical. Vienen de
`Contract_new_methodology.txt` y son decisiones de dominio.
