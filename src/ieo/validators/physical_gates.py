"""
Envoltorio fino de compatibilidad sobre el Contrato de Datos Nivel 1 (`radial_contract.py`).

Toda la lógica física y de banderas QARTOD (`qf_pressure`, `qf_gross_range`, `qf_flatline`,
`qf_density`, `qf_spike`, `qf_contract`) vive centralizada en `ieo.validators.radial_contract`
sin duplicar reglas. El antiguo `check_vertical_jump` (8–24 °C) ha sido eliminado y sustituido
por `qf_spike` (QARTOD Spike Test).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ieo.validators.radial_contract import (
    QARTOD_FAIL,
    QARTOD_MISSING,
    QARTOD_PASS,
    QARTOD_SUSPECT,
    REASON_COASTAL_SALINITY,
    REASON_DENSITY,
    REASON_DENSITY_SURFACE,
    REASON_FLATLINE_SUSPECT,
    REASON_PRESSURE,
    REASON_RANGE,
    REASON_SPIKE,
    REASON_STUCK,
    Level1ContractResult,
    RadialContractThresholds,
    default_thresholds_from_env,
    eval_qf_density,
    eval_qf_flatline,
    eval_qf_gross_range,
    eval_qf_pressure,
    eval_qf_spike,
    evaluate_level1_arrays,
    pressure_from_depth_m,
    reference_coords_for_radial,
)


@dataclass(frozen=True, slots=True)
class PhysicalGateResult:
    """Vista booleana/QARTOD por fila proyectada desde `Level1ContractResult`."""

    fail_range: np.ndarray
    fail_stuck: np.ndarray
    fail_density: np.ndarray
    density_evaluated: np.ndarray
    missing: np.ndarray
    suspect: np.ndarray
    suspect_reasons: list[str]
    reasons: list[str]
    metrics: dict[str, Any]
    fail_pressure: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    fail_spike: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    qf_pressure: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))
    qf_gross_range: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))
    qf_flatline: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))
    qf_density: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))
    qf_spike: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))
    qf_contract: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))

    @property
    def failed(self) -> np.ndarray:
        """Filas con fallo duro (`qf_contract == 4`)."""
        if self.qf_contract.size == self.fail_range.size and self.qf_contract.size > 0:
            return self.qf_contract == QARTOD_FAIL
        out = self.fail_range | self.fail_stuck | self.fail_density
        if self.fail_pressure.size == out.size:
            out = out | self.fail_pressure
        if self.fail_spike.size == out.size:
            out = out | self.fail_spike
        return out

    @property
    def excluded_from_training(self) -> np.ndarray:
        """Filas excluidas de climatología e Isolation Forest (`qf_contract ∈ {4, 9}`)."""
        if self.qf_contract.size == self.fail_range.size and self.qf_contract.size > 0:
            return (self.qf_contract == QARTOD_FAIL) | (self.qf_contract == QARTOD_MISSING)
        return self.failed | self.missing

    @classmethod
    def from_level1(cls, res: Level1ContractResult) -> PhysicalGateResult:
        return cls(
            fail_range=res.qf_gross_range == QARTOD_FAIL,
            fail_stuck=res.qf_flatline == QARTOD_FAIL,
            fail_density=res.qf_density == QARTOD_FAIL,
            fail_pressure=res.qf_pressure == QARTOD_FAIL,
            fail_spike=res.qf_spike == QARTOD_FAIL,
            density_evaluated=np.isin(res.qf_density, (QARTOD_PASS, QARTOD_SUSPECT, QARTOD_FAIL)),
            missing=res.qf_contract == QARTOD_MISSING,
            suspect=res.qf_contract == QARTOD_SUSPECT,
            suspect_reasons=res.suspect_reasons,
            reasons=res.reasons,
            metrics=res.metrics,
            qf_pressure=res.qf_pressure,
            qf_gross_range=res.qf_gross_range,
            qf_flatline=res.qf_flatline,
            qf_density=res.qf_density,
            qf_spike=res.qf_spike,
            qf_contract=res.qf_contract,
        )


def check_pressure(pressure: np.ndarray) -> np.ndarray:
    """Envoltorio sobre `eval_qf_pressure`: devuelve la bandera QARTOD `Int8`."""
    return eval_qf_pressure(pressure)


def check_gross_range(
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds,
) -> np.ndarray:
    """Envoltorio booleano (`qf_gross_range == 4`) sobre `eval_qf_gross_range`."""
    return eval_qf_gross_range(temp, sal, thresholds=thresholds) == QARTOD_FAIL


def check_stuck_values(
    pressure_or_depth: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds,
) -> np.ndarray:
    """Envoltorio booleano (`qf_flatline == 4`) sobre `eval_qf_flatline`."""
    return eval_qf_flatline(pressure_or_depth, temp, sal, thresholds=thresholds) == QARTOD_FAIL


def check_density_inversion(
    pressure: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    lat: float | np.ndarray,
    lon: float | np.ndarray,
    thresholds: RadialContractThresholds,
    is_depth_m: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Envoltorio `(fail, evaluated)` sobre `eval_qf_density` (lanza `ImportError` si falta `gsw`)."""
    p = pressure_from_depth_m(pressure, lat) if is_depth_m else np.asarray(pressure, dtype=float)
    qf = eval_qf_density(p, temp, sal, lat=lat, lon=lon, thresholds=thresholds)
    evaluated = np.isin(qf, (QARTOD_PASS, QARTOD_SUSPECT, QARTOD_FAIL))
    return qf == QARTOD_FAIL, evaluated


def check_qartod_spike(
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds,
) -> np.ndarray:
    """Envoltorio sobre `eval_qf_spike`: devuelve la bandera QARTOD `Int8`."""
    return eval_qf_spike(temp, sal, thresholds=thresholds)


def check_missing(pressure_or_depth: np.ndarray, temp: np.ndarray, sal: np.ndarray) -> np.ndarray:
    """
    Filas con `Flag 9 (MISSING)` según `CONTRATO.md` + regla `S = NaN`:
    falta presión/profundidad o falta temperatura (`S = NaN` con `p` y `T` válidos NO es `Flag 9`).
    """
    _ = sal
    p = np.asarray(pressure_or_depth, dtype=float)
    t = np.asarray(temp, dtype=float)
    return ~np.isfinite(p) | ~np.isfinite(t)


def run_physical_gates(
    *,
    pressure: np.ndarray | None = None,
    depth: np.ndarray | None = None,
    temp: np.ndarray,
    sal: np.ndarray,
    lat: float | np.ndarray | None = None,
    lon: float | np.ndarray | None = None,
    radial_id: str | None = None,
    cast_ids: np.ndarray | None = None,
    thresholds: RadialContractThresholds | None = None,
) -> PhysicalGateResult:
    """Delega íntegramente en `radial_contract.evaluate_level1_arrays`."""
    th = thresholds or default_thresholds_from_env()
    ref_lat, ref_lon = reference_coords_for_radial(radial_id)
    eff_lat: float | np.ndarray = ref_lat if lat is None else lat
    eff_lon: float | np.ndarray = ref_lon if lon is None else lon

    if pressure is not None:
        p_arr = np.asarray(pressure, dtype=float)
    elif depth is not None:
        p_arr = pressure_from_depth_m(np.asarray(depth, dtype=float), eff_lat)
    else:
        raise ValueError("run_physical_gates requiere `pressure` (dbar) o `depth` (m).")

    res = evaluate_level1_arrays(
        pressure=p_arr,
        temp=temp,
        sal=sal,
        lat=eff_lat,
        lon=eff_lon,
        cast_ids=cast_ids,
        thresholds=th,
    )
    return PhysicalGateResult.from_level1(res)


__all__ = [
    "REASON_COASTAL_SALINITY",
    "REASON_DENSITY",
    "REASON_DENSITY_SURFACE",
    "REASON_FLATLINE_SUSPECT",
    "REASON_PRESSURE",
    "REASON_RANGE",
    "REASON_SPIKE",
    "REASON_STUCK",
    "PhysicalGateResult",
    "check_density_inversion",
    "check_gross_range",
    "check_missing",
    "check_pressure",
    "check_qartod_spike",
    "check_stuck_values",
    "reference_coords_for_radial",
    "run_physical_gates",
]
