# Conjunto sintético de demostración (`data/demo_cnv/`)

Ficheros `.cnv` sintéticos en formato Sea-Bird SBE 19plus incluidos en el control de versiones para verificar el pipeline sin distribuir datos restringidos del IEO-CSIC.

| Archivo | Campaña (`YYYY-MM`) | Radial / Estación | Contenido y comportamiento esperado |
|---|---|---|---|
| `01_happy_path_Gijon.cnv` | `2019-03` (`train`) | Gijón · Est. 1 (`43°31.80'N, 005°30.00'W`) | 40 niveles (5–200 m), perfil válido de temperatura (15→11 °C) y salinidad (~35.5 PSU); `qc_flag = 1`. |
| `02_happy_path_Santander.cnv` | `2019-04` (`train`) | Santander · Est. 2 (`43°27.00'N, 003°51.00'W`) | 40 niveles (5–200 m), perfil válido multi-radial; `qc_flag = 1`. |
| `03_quarantine_broken.cnv` | Sin cabecera válida | No clasificable | Sin definiciones `# name N = ...` ni `# start_time`; rechazado en Capa 0 y copiado a `data/quarantine/` con `reasons.json`. |
| `04_anomaly_stress_test.cnv` | `2019-09` (`test`) | Gijón · Est. 1 (`43°31.80'N, 005°30.00'W`) | 40 niveles con excursión térmica a `34.5 °C` en `50 m`; marcado con `qc_flag = 4` (`density_inversion` con `gsw`) y aislado en `*.ctd_anomalies.parquet`. |

Para ejecutar una prueba local, copiar únicamente los archivos `*.cnv` a `data/cnv/` y lanzar `python run/main.py` desde la raíz del repositorio.
