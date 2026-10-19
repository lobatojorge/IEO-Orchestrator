"""
Capa 5 - Asignacion de flags QC (IF_new_methodology / Contract_new_methodology, Modulo 5).

Escala IODE de nivel primario
-----------------------------
IOC Manuals and Guides 54, Vol. 3 (vocabulario NERC L34). Tiene **exactamente cinco codigos**:

- **1** ``Good``: "Passed documented required QC tests".
- **2** ``Not evaluated, not available or unknown``: "Used for data when no QC test performed or
  the information on quality is not available".
- **3** ``Questionable/suspect``: "Failed non-critical documented metric or subjective test(s)".
- **4** ``Bad``: "Failed critical documented QC test(s) or as assigned by the data provider".
- **9** ``Missing data``: "Used as place holder when data are missing".

**No existe el codigo 0.** El ``0 = no quality control`` pertenece a L20, el esquema de
SeaDataNet, que es un vocabulario distinto. Una version anterior de este modulo usaba 0 para
"sin evaluar"; el codigo correcto en IODE es el **2**, cuya definicion describe ese caso palabra
por palabra. Los Parquet generados antes de este cambio llevan 0 en lugar de 2.

Precedencia
-----------
``9 > 4 > 3 > 2 > 1``

- El **9** va primero: sin dato no hay nada que calificar.
- El **4** antes que el 3: un fallo critico manda sobre un aviso.
- El **3** antes que el 2: una fila que fallo un test no critico **si fue evaluada**, y eso
  informa mas que "no la he mirado".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

FLAG_MISSING = 9
FLAG_BAD = 4
FLAG_SUSPECT = 3
FLAG_NOT_EVALUATED = 2
FLAG_GOOD = 1

#: Orden de precedencia, del que manda mas al que manda menos.
FLAG_PRECEDENCE: tuple[int, ...] = (
    FLAG_MISSING,
    FLAG_BAD,
    FLAG_SUSPECT,
    FLAG_NOT_EVALUATED,
    FLAG_GOOD,
)

REASON_GOOD = "good"
REASON_MISSING = "missing_data"
REASON_NOT_EVALUATED = "stratum_too_small_to_evaluate"
REASON_IF = "isolation_forest"

FLAG_LABELS: dict[int, str] = {
    FLAG_GOOD: "bueno",
    FLAG_NOT_EVALUATED: "sin evaluar (no disponible o desconocido)",
    FLAG_SUSPECT: "dudoso (falla un test no critico)",
    FLAG_BAD: "malo",
    FLAG_MISSING: "sin dato",
}


@dataclass(frozen=True, slots=True)
class QcFlagResult:
    """Flags por fila, motivo legible y recuento por flag."""

    flags: np.ndarray
    reasons: list[str]
    metrics: dict[str, Any]

    @property
    def is_bad(self) -> np.ndarray:
        return self.flags == FLAG_BAD

    @property
    def is_good(self) -> np.ndarray:
        return self.flags == FLAG_GOOD

    @property
    def is_usable(self) -> np.ndarray:
        """Filas que no estan condenadas ni vacias: las que viajan en ``ctd_clean``."""
        return ~np.isin(self.flags, (FLAG_BAD, FLAG_MISSING))


def _as_mask(value: np.ndarray | None, n: int) -> np.ndarray:
    if value is None:
        return np.zeros(n, dtype=bool)
    return np.asarray(value, dtype=bool)


def assign_qc_flags(
    *,
    physical_fail: np.ndarray,
    physical_reasons: list[str],
    scores: np.ndarray,
    threshold: float | None,
    evaluated: np.ndarray,
    missing: np.ndarray | None = None,
    suspect: np.ndarray | None = None,
    suspect_reasons: list[str] | None = None,
) -> QcFlagResult:
    """
    Aplica la escala IODE con precedencia ``9 > 4 > 3 > 2 > 1``.

    - **9** si la fila no trae ninguna medida que calificar.
    - **4** si fallo una puerta fisica critica, o si ``S(x) >= umbral``.
    - **3** si fallo un test no critico del contrato (hoy: salto vertical moderado).
    - **2** si su estrato no se pudo evaluar.
    - **1** en el resto.

    Si no hay umbral calibrado (``threshold is None``) el IF no puede condenar por si solo: solo
    las puertas fisicas producen Flag 4. Asi el sistema arranca en frio sin inventarse una
    frontera de decision.
    """
    n = int(len(physical_fail))
    flags = np.full(n, FLAG_GOOD, dtype=np.int8)
    reasons = [REASON_GOOD] * n

    miss = _as_mask(missing, n)
    susp = _as_mask(suspect, n)
    susp_reasons = suspect_reasons or ["suspect"] * n

    by_if = np.zeros(n, dtype=bool)
    if threshold is not None:
        by_if = np.isfinite(scores) & evaluated & (scores >= float(threshold))

    for i in range(n):
        if bool(miss[i]):
            flags[i] = FLAG_MISSING
            reasons[i] = REASON_MISSING
        elif bool(physical_fail[i]):
            flags[i] = FLAG_BAD
            reasons[i] = physical_reasons[i] or "physical_gate"
        elif bool(by_if[i]):
            flags[i] = FLAG_BAD
            reasons[i] = REASON_IF
        elif bool(susp[i]):
            flags[i] = FLAG_SUSPECT
            reasons[i] = susp_reasons[i] or "suspect"
        elif not bool(evaluated[i]):
            flags[i] = FLAG_NOT_EVALUATED
            reasons[i] = REASON_NOT_EVALUATED

    return QcFlagResult(
        flags=flags,
        reasons=reasons,
        metrics={
            "n_rows": n,
            "n_flag_9": int((flags == FLAG_MISSING).sum()),
            "n_flag_4": int((flags == FLAG_BAD).sum()),
            "n_flag_3": int((flags == FLAG_SUSPECT).sum()),
            "n_flag_2": int((flags == FLAG_NOT_EVALUATED).sum()),
            "n_flag_1": int((flags == FLAG_GOOD).sum()),
            "n_bad_physical": int(np.asarray(physical_fail, dtype=bool).sum()),
            "n_bad_isolation_forest": int(by_if.sum()),
            "threshold": float(threshold) if threshold is not None else None,
        },
    )
