# IEO Orchestrator — reglas del proyecto

Pipeline de control de calidad de perfiles CTD de las radiales de Galicia y el Cantábrico.
Mantener este fichero por debajo de 100 líneas: todo lo que entra aquí consume presupuesto de
instrucciones en cada consulta. El detalle va en `docs/`.

## Comandos

```bash
python -m pytest -q                                        # suite (debe estar en verde)
python -m ruff check .                                     # linter (debe estar en cero)
python run/main.py                                         # pipeline sobre data/cnv/
python -m ieo calibrate-qc outputs/reports/qc_candidates_<run_id>.csv   # umbral del QC
pre-commit install                                         # activar barreras (una vez)
```

## Invariantes

1. **`RadialContractThresholds` (`src/ieo/validation/radial_contract.py`) es la única fuente de
   verdad de los umbrales.** El contrato agregado y las reglas por fila leen de ahí. No duplicar
   un umbral en otro sitio.
2. **La escala de flags es IODE de nivel primario: 1, 2, 3, 4 y 9, con precedencia
   `9 > 4 > 3 > 2 > 1`.** No existe el código 0 (ese es de SeaDataNet, otro vocabulario). Antes
   de tocar la escala, consultar el registro NERC L34, no la memoria.
3. **Las capas del QC están encadenadas, no en paralelo.** Capa 1 puertas por fila → Capa 2
   features de residuos → Capa 3 Isolation Forest → Capa 4 umbral → Capa 5 flags. Las filas que
   fallan la Capa 1 **salen del entrenamiento** del IF: dentro de la matriz desplazarían los
   cortes de los árboles.
4. **El IF se alimenta de residuos, nunca de valores crudos.** Darle T y S directamente
   reintroduce el sesgo de termoclina, que es el problema que toda esta arquitectura resuelve.
5. **Sin umbral calibrado, el IF no condena nada.** Solo las puertas físicas producen Flag 4. Es
   deliberado: arrancar en frío es mejor que inventarse una frontera.
6. **No cambiar un umbral oceanográfico sin pedirlo.** Son decisiones de dominio, no de código.

## Convenciones

- **Comentarios y docstrings en español.** Los nombres de test en inglés, con docstring en
  español que explique **qué comportamiento fija**, no qué hace el código.
- Los comentarios explican el **por qué**, no el qué. Si un umbral o una decisión tiene un
  motivo, va escrito donde está la decisión.
- Cada arreglo de un defecto real lleva su test de regresión.
- `python -m ieo` es la entrada del CLI; `run/main.py` es el lanzador del pipeline.

## Entorno: dos trampas conocidas

- **La unidad `H:` tiene granularidad de `mtime` de 2 segundos** (sistema de ficheros tipo FAT).
  Cualquier test que compare frescura de ficheros debe fijar las fechas con `os.utime`, nunca
  con `time.sleep`. Ya hay dos casos resueltos así; no reintroducir el patrón.
- **El paso 02 usa `ProcessPoolExecutor`.** Cualquier script que llame a `run_pipeline` necesita
  `if __name__ == "__main__":`, o cada proceso hijo reimporta el script y relanza el pipeline
  entero.

## Estado de las herramientas

- `ruff`: en cero. Las reglas desactivadas tienen su motivo escrito en `pyproject.toml`.
- `pyright`: **baseline de 111 errores** heredados (fricción con los stubs de pandas y polars).
  Por eso no bloquea el hook ni el CI. No "arreglarlos" aflojando la configuración; el plan para
  bajarlos está en `pyproject.toml`.
- Barreras activas: hook `PostToolUse` con ruff, `pre-commit` con la suite completa, y CI con
  ruff + pytest bloqueantes.

## Dónde está escrito lo demás

| Tema | Fichero |
|---|---|
| Contrato e Isolation Forest, con fórmulas y cabos sueltos | `docs/contrato_e_isolation_forest.md` |
| La misma metodología en inglés sencillo | `docs/metodologia_isolation_forest.md` |
| Auditoría de prácticas y plan de acción | `docs/auditoria_vibecoding.md` |
| Especificación de origen | `Contract_new_methodology.txt`, `IF_new_methodology.txt` |
| Arquitectura de validación | `docs/arquitectura_validacion_datos.md` |
