# Documentación técnica (`docs/`)

Índice de documentos activos del repositorio.

| Archivo | Propósito | Consumidor en código |
|---|---|---|
| [`CONTRATO.md`](CONTRATO.md) | Especificación normativa del Contrato de Datos CTD (Nivel 1 QARTOD en resolución nativa y Nivel 2 temporal desacoplado). | `src/ieo/validators/radial_contract.py` |
| [`INGESTA_CNV_PLAN.md`](INGESTA_CNV_PLAN.md) | Plan técnico de ingesta `.cnv` multi-era (`data/raw/`), deduplicación por campaña y armonización vertical a 2 dbar. | `io_handlers/` y `pipelines/` |
| [`IFOREST_V2_EXPLICACION.md`](IFOREST_V2_EXPLICACION.md) | Explicación en lenguaje llano de `iforest_v2.py`, resultados reales (E2) y preguntas difíciles del tribunal. | Apoyo a la defensa |
| [`IF.md`](IF.md) | Especificación matemática, funcional y de evaluación del módulo de anomalías (Isolation Forest sobre malla común de 2 dbar). | Referencia metodológica del TFM |
| [`visor_radiales.md`](visor_radiales.md) | Arquitectura del visor Streamlit, prioridad de carga Parquet frente a `.cnv` y mapas de transecto. | Documentación de `run/app.py` |
| [`demo.md`](demo.md) | Guion técnico de ejecución y verificación del prototipo TRL 4. | Documentación operativa |
| [`domain_catalog.md`](domain_catalog.md) | Criterios para incorporar nuevas campañas o variables al esquema canónico. | Documentación de arquitectura |
| [`integracion_web_ieo.md`](integracion_web_ieo.md) | Requisitos de despliegue e integración con infraestructura web institucional. | Documentación de despliegue |
| [`data_dictionary.yaml`](data_dictionary.yaml) | Diccionario semántico de variables oceanográficas y unidades. | Referencia de esquema |
| [`metodologia_radiales_coruna.md`](metodologia_radiales_coruna.md) | Ficha metodológica de la radial de A Coruña. | Cargado por `run/app.py` |
| [`metodologia_radiales_cudillero.md`](metodologia_radiales_cudillero.md) | Ficha metodológica de la radial de Cudillero. | Cargado por `run/app.py` |
| [`metodologia_radiales_gijon.md`](metodologia_radiales_gijon.md) | Ficha metodológica de la radial de Gijón. | Cargado por `run/app.py` |
| [`metodologia_radiales_santander.md`](metodologia_radiales_santander.md) | Ficha metodológica de la radial de Santander. | Cargado por `run/app.py` |
| [`metodologia_radiales_vigo.md`](metodologia_radiales_vigo.md) | Ficha metodológica de la radial de Vigo. | Cargado por `run/app.py` |
