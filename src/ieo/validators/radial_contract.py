"""
Contrato de datos determinista (`radial_contract.py`) — Especificación `CONTRATO.md`.

Estructura
----------
- **Nivel 1 (intra-perfil, stateless, cero data leakage):**
  Evalúa de forma independiente cada lance (`cast`) sin eliminar filas ni alterar `p`, `T` o `S`,
  escribiendo las 6 banderas QARTOD `Int8` (`1=PASS`, `2=NOT_EVALUATED`, `3=SUSPECT`, `4=FAIL`,
  `9=MISSING`):
    1. `qf_pressure`: integridad y monotonicidad estricta de presión (`p < 0` o `Δp <= 0 -> 4`).
    2. `qf_gross_range`: rango físico bruto (`T ∈ [-2, 32] °C`, `S ∈ [0, 42] PSU`) y cautela
       costera (`0 <= S < 25 PSU -> 3`).
    3. `qf_flatline`: valores congelados sobre `Δp > 0` (`3 <= N < 5 -> 3`, `N >= 5 -> 4`).
    4. `qf_density`: inversión hidrostática TEOS-10 con `gsw` (`Δσ0 < -0.03 kg/m³`: `p <= 10 -> 3`,
       `p > 10 -> 4`; `i = 1` o `S = NaN -> 2`).
    5. `qf_spike`: picos brutos QARTOD (`Spike_T > 6.0 °C` o `Spike_S > 0.9 PSU -> 4`;
       bordes o vecino `NaN -> 2`).
    6. `qf_contract`: agregación conservadora `9 > 4 > 3 > 1` ignorando `2` (`2` si todas son `2`).
- **Nivel 2 (coherencia temporal desacoplada, solo JSON `temporal_audit.json`):**
  Opera sin modificar `qf_contract` ni filtrar filas antes del split 80/20:
    1. Saltos intercampaña estratificados (`p >= 100 dbar`, `Δt <= 90 días`: `> 6 °C WARNING`,
       `> 12 °C ERROR`).
    2. Deriva instrumental profunda (`p >= 200 dbar`, cobertura `> 5 años`: pendiente Theil-Sen
       `> 0.25 °C/año WARNING`, `> 0.60 °C/año CRITICAL`, y cambio entre trienios `> 0.80 °C WARNING`).
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ieo.catalog.radials import (
    DEFAULT_REFERENCE_COORDS,
    RADIAL_REFERENCE_COORDS,
    reference_coords_for_radial,
)

try:
    import polars as pl
except ImportError:  # pragma: no cover
    pl = None  # type: ignore[misc, assignment]

# Escala estándar QARTOD (U.S. IOOS, 2020)
QARTOD_PASS: int = 1
QARTOD_NOT_EVALUATED: int = 2
QARTOD_SUSPECT: int = 3
QARTOD_FAIL: int = 4
QARTOD_MISSING: int = 9

# Columnas obligatorias de salida de Nivel 1 (Int8)
QF_PRESSURE_COL: str = "qf_pressure"
QF_GROSS_RANGE_COL: str = "qf_gross_range"
QF_FLATLINE_COL: str = "qf_flatline"
QF_DENSITY_COL: str = "qf_density"
QF_SPIKE_COL: str = "qf_spike"
QF_CONTRACT_COL: str = "qf_contract"
QF_COLUMNS: tuple[str, ...] = (
    QF_PRESSURE_COL,
    QF_GROSS_RANGE_COL,
    QF_FLATLINE_COL,
    QF_DENSITY_COL,
    QF_SPIKE_COL,
    QF_CONTRACT_COL,
)

REASON_PRESSURE: str = "pressure_monotonicity"
REASON_RANGE: str = "gross_range"
REASON_STUCK: str = "stuck_sensor"
REASON_DENSITY: str = "density_inversion"
REASON_SPIKE: str = "qartod_spike"

REASON_COASTAL_SALINITY: str = "coastal_salinity"
REASON_FLATLINE_SUSPECT: str = "flatline_suspect"
REASON_DENSITY_SURFACE: str = "density_inversion_surface"


class ViolationSeverity(str, Enum):
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class Violation:
    severity: ViolationSeverity
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RadialContractThresholds:
    """Umbrales canónicos del Contrato de Datos (`CONTRATO.md`)."""

    # 3.2 Rango físico bruto + cautela costera (SeaDataNet / QARTOD)
    temp_abs_min: float = -2.0
    temp_abs_max: float = 32.0
    sal_abs_min: float = 0.0
    sal_abs_max: float = 42.0
    sal_coastal_suspect_min: float = 25.0

    # 3.3 Flatline (QARTOD Flatline Test)
    stuck_eps_temp_c: float = 1e-4
    stuck_eps_sal_psu: float = 1e-4
    stuck_suspect_run_length: int = 3
    stuck_run_length: int = 5

    # 3.4 Inversión de densidad potencial TEOS-10 (Argo Test 14 + moderación superficial)
    density_inversion_threshold_kg_m3: float = 0.03
    density_surface_boundary_dbar: float = 10.0

    # 3.5 Picos brutos QARTOD (sustituye test obsoleto de gradientes 8–24 °C)
    spike_temp_fail_c: float = 6.0
    spike_sal_fail_psu: float = 0.9

    # Muestreo / calendario operativo
    sampling_year_min: int = 1970
    sampling_year_max: int = 2035

    # 4.1 Nivel 2 — Saltos intercampaña estratificados
    intercampaign_min_pressure_dbar: float = 100.0
    intercampaign_max_gap_days: float = 90.0
    temp_month_delta_warn_c: float = 6.0
    temp_month_delta_error_c: float = 12.0
    sal_month_delta_warn_psu: float = 2.5
    sal_month_delta_error_psu: float = 5.0
    month_gap_max_for_consecutive_rule: int = 3

    # 4.2 Nivel 2 — Deriva instrumental profunda (Theil-Sen + trienios)
    drift_min_pressure_dbar: float = 200.0
    min_years_for_trend: int = 5
    temp_annual_median_slope_warn_per_year: float = 0.25
    temp_annual_median_slope_critical_per_year: float = 0.60
    temp_annual_median_slope_error_per_year: float = 0.60
    drift_window_years: int = 3
    temp_window_mean_diff_warn_c: float = 0.80


DEFAULT_THRESHOLDS = RadialContractThresholds()


def default_thresholds_from_env() -> RadialContractThresholds:
    """Umbrales por defecto con posibles overrides ``IEO_SAMPLING_YEAR_MIN`` / ``IEO_SAMPLING_YEAR_MAX``."""
    base = RadialContractThresholds()
    raw_min = os.environ.get("IEO_SAMPLING_YEAR_MIN", "").strip()
    raw_max = os.environ.get("IEO_SAMPLING_YEAR_MAX", "").strip()
    kwargs: dict[str, int] = {}
    if raw_min:
        with contextlib.suppress(ValueError):
            kwargs["sampling_year_min"] = int(raw_min)
    if raw_max:
        with contextlib.suppress(ValueError):
            kwargs["sampling_year_max"] = int(raw_max)
    y0 = kwargs.get("sampling_year_min", base.sampling_year_min)
    y1 = kwargs.get("sampling_year_max", base.sampling_year_max)
    if y0 > y1:
        return base
    return replace(base, **kwargs) if kwargs else base


def _require_gsw() -> Any:
    try:
        import gsw  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(
            "La librería 'gsw' (TEOS-10) es obligatoria para el Contrato de Datos (qf_density / conversión p_from_z)."
        ) from exc
    return gsw


def pressure_from_depth_m(depth_m: np.ndarray, lat_deg: float | np.ndarray) -> np.ndarray:
    """Convierte profundidad (m, positiva hacia abajo) a presión (dbar) vía TEOS-10 ``gsw.p_from_z``."""
    gsw = _require_gsw()
    z = np.asarray(depth_m, dtype=float)
    n = z.shape[0]
    lat_arr = np.broadcast_to(np.asarray(lat_deg, dtype=float), (n,))
    out = np.full(n, np.nan, dtype=float)
    ok = np.isfinite(z) & np.isfinite(lat_arr)
    if bool(ok.any()):
        out[ok] = gsw.p_from_z(-z[ok], lat_arr[ok])
    return out


# ---------------------------------------------------------------------------
# Nivel 1 — Pruebas intra-perfil (stateless, por cast_id)
# ---------------------------------------------------------------------------


def eval_qf_pressure(pressure: np.ndarray) -> np.ndarray:
    """
    3.1 Integridad y monotonicidad estricta de presión (`qf_pressure`, Argo Test 8).

    - `p` es `NaN` -> `9` (`MISSING`).
    - `p < 0` dbar -> `4` (`FAIL`).
    - `Δp_i = p_i - p_{i-1} <= 0` (retroceso o presión duplicada) -> `4` (`FAIL`).
    - Resto -> `1` (`PASS`).
    """
    p = np.asarray(pressure, dtype=float)
    n = p.shape[0]
    out = np.full(n, QARTOD_PASS, dtype=np.int8)
    last_valid_p: float | None = None
    for i in range(n):
        pi = float(p[i])
        if not np.isfinite(pi):
            out[i] = QARTOD_MISSING
            continue
        if pi < 0.0:
            out[i] = QARTOD_FAIL
        if last_valid_p is not None and (pi - last_valid_p) <= 0.0:
            out[i] = QARTOD_FAIL
        last_valid_p = pi
    return out


def eval_qf_gross_range(
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds = DEFAULT_THRESHOLDS,
) -> np.ndarray:
    """
    3.2 Rango físico bruto y cautela costera (`qf_gross_range`, QARTOD / Argo Test 6 / SeaDataNet).

    - `T` es `NaN` -> `9` (`MISSING`). (Si `T` es válido y `S` es `NaN`, se evalúa solo la rama de `T`).
    - `T ∉ [-2.0, 32.0] °C` o `S ∉ [0.0, 42.0] PSU` -> `4` (`FAIL`).
    - `0.0 <= S < 25.0 PSU` -> `3` (`SUSPECT`).
    - Resto -> `1` (`PASS`).
    """
    t = np.asarray(temp, dtype=float)
    s = np.asarray(sal, dtype=float)
    n = t.shape[0]
    out = np.full(n, QARTOD_PASS, dtype=np.int8)

    t_ok = np.isfinite(t)
    s_ok = np.isfinite(s)

    coastal_suspect = t_ok & s_ok & (s >= thresholds.sal_abs_min) & (s < thresholds.sal_coastal_suspect_min)
    out[coastal_suspect] = QARTOD_SUSPECT

    t_fail = t_ok & ((t < thresholds.temp_abs_min) | (t > thresholds.temp_abs_max))
    s_fail = s_ok & ((s < thresholds.sal_abs_min) | (s > thresholds.sal_abs_max))
    out[t_fail | s_fail] = QARTOD_FAIL

    out[~t_ok] = QARTOD_MISSING
    return out


def _flatline_one_variable(
    pressure: np.ndarray,
    values: np.ndarray,
    *,
    eps: float,
    suspect_run_length: int,
    fail_run_length: int,
) -> np.ndarray:
    """Rachas de niveles consecutivos con `Δp > 0` y `|ΔX| <= eps` dentro de un lance."""
    n = values.shape[0]
    out = np.full(n, QARTOD_PASS, dtype=np.int8)
    if n < 2:
        return out

    dp = np.diff(pressure)
    dv = np.diff(values)
    frozen = np.isfinite(dp) & (dp > 0.0) & np.isfinite(dv) & (np.abs(dv) <= float(eps))
    if not bool(frozen.any()):
        return out

    # Escanear tramos contiguos de diferencias congeladas: `k` diferencias abarcan `N = k + 1` niveles.
    i = 0
    m = frozen.shape[0]
    while i < m:
        if not bool(frozen[i]):
            i += 1
            continue
        j = i
        while j < m and bool(frozen[j]):
            j += 1
        n_levels = (j - i) + 1
        if n_levels >= int(fail_run_length):
            out[i : j + 1] = np.maximum(out[i : j + 1], np.int8(QARTOD_FAIL))
        elif n_levels >= int(suspect_run_length):
            out[i : j + 1] = np.maximum(out[i : j + 1], np.int8(QARTOD_SUSPECT))
        i = j
    return out


def eval_qf_flatline(
    pressure: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds = DEFAULT_THRESHOLDS,
) -> np.ndarray:
    """
    3.3 Valores congelados / Flatline (`qf_flatline`, QARTOD Flatline Test).

    - `T` es `NaN` -> `9` (`MISSING`). (Si `S` es `NaN` con `T` válido, evalúa solo `T`).
    - Racha `N >= 5` niveles con `Δp > 0` y (`|ΔT| <= 1e-4` o `|ΔS| <= 1e-4`) -> `4` (`FAIL`).
    - Racha `3 <= N < 5` niveles -> `3` (`SUSPECT`).
    - Resto -> `1` (`PASS`).
    """
    p = np.asarray(pressure, dtype=float)
    t = np.asarray(temp, dtype=float)
    s = np.asarray(sal, dtype=float)

    flag_t = _flatline_one_variable(
        p,
        t,
        eps=thresholds.stuck_eps_temp_c,
        suspect_run_length=thresholds.stuck_suspect_run_length,
        fail_run_length=thresholds.stuck_run_length,
    )
    if bool(np.isfinite(s).any()):
        flag_s = _flatline_one_variable(
            p,
            s,
            eps=thresholds.stuck_eps_sal_psu,
            suspect_run_length=thresholds.stuck_suspect_run_length,
            fail_run_length=thresholds.stuck_run_length,
        )
        out = np.maximum(flag_t, flag_s).astype(np.int8)
    else:
        out = flag_t

    out[~np.isfinite(t)] = QARTOD_MISSING
    return out


def eval_qf_density(
    pressure: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    lat: float | np.ndarray,
    lon: float | np.ndarray,
    thresholds: RadialContractThresholds = DEFAULT_THRESHOLDS,
) -> np.ndarray:
    """
    3.4 Inversión de densidad potencial TEOS-10 (`qf_density`, Argo Test 14 + moderación superficial).

    Requiere `gsw` instalado (lanza `ImportError` explícito si falta).
    - `p` o `T` es `NaN` -> `9` (`MISSING`).
    - `i = 1` (primera fila del lance) o `S` es `NaN` (o vecino anterior sin `σ0`) -> `2` (`NOT_EVALUATED`).
    - `Δσ0 < -0.03 kg/m³` y `p_i <= 10 dbar` -> `3` (`SUSPECT`).
    - `Δσ0 < -0.03 kg/m³` y `p_i > 10 dbar` -> `4` (`FAIL`).
    - Resto -> `1` (`PASS`).
    """
    gsw = _require_gsw()
    p = np.asarray(pressure, dtype=float)
    t = np.asarray(temp, dtype=float)
    s = np.asarray(sal, dtype=float)
    n = p.shape[0]
    if n == 0:
        return np.empty(0, dtype=np.int8)

    lat_arr = np.broadcast_to(np.asarray(lat, dtype=float), (n,))
    lon_arr = np.broadcast_to(np.asarray(lon, dtype=float), (n,))

    p_ok = np.isfinite(p)
    t_ok = np.isfinite(t)
    s_ok = np.isfinite(s)
    coord_ok = np.isfinite(lat_arr) & np.isfinite(lon_arr)
    usable = p_ok & t_ok & s_ok & coord_ok

    sigma0 = np.full(n, np.nan, dtype=float)
    if bool(usable.any()):
        with np.errstate(invalid="ignore"):
            sa = gsw.SA_from_SP(s[usable], p[usable], lon_arr[usable], lat_arr[usable])
            ct = gsw.CT_from_t(sa, t[usable], p[usable])
            sigma0[usable] = gsw.sigma0(sa, ct)

    out = np.full(n, QARTOD_NOT_EVALUATED, dtype=np.int8)
    if n >= 2:
        pair_ok = p_ok[1:] & t_ok[1:] & s_ok[1:] & np.isfinite(sigma0[1:]) & np.isfinite(sigma0[:-1])
        dsig = sigma0[1:] - sigma0[:-1]
        p_curr = p[1:]
        tol = float(thresholds.density_inversion_threshold_kg_m3)
        p_bound = float(thresholds.density_surface_boundary_dbar)

        sub = out[1:]
        sub[pair_ok] = QARTOD_PASS
        inv = pair_ok & (dsig < -tol)
        sub[inv & (p_curr <= p_bound)] = QARTOD_SUSPECT
        sub[inv & (p_curr > p_bound)] = QARTOD_FAIL
        out[1:] = sub

    out[~p_ok | ~t_ok] = QARTOD_MISSING
    return out


def eval_qf_spike(
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds = DEFAULT_THRESHOLDS,
) -> np.ndarray:
    """
    3.5 Picos brutos QARTOD (`qf_spike`, QARTOD Spike Test).

    - `T_i` es `NaN` -> `9` (`MISSING`).
    - Bordes (`i = 1` o `i = N_lance`) o vecino inmediato `NaN` -> `2` (`NOT_EVALUATED`).
      (Si `S_i` es `NaN` con `T` válido, evalúa únicamente la rama de `T`).
    - `Spike_T > 6.0 °C` o `Spike_S > 0.9 PSU` -> `4` (`FAIL`).
    - Resto -> `1` (`PASS`).
    """
    t = np.asarray(temp, dtype=float)
    s = np.asarray(sal, dtype=float)
    n = t.shape[0]
    if n == 0:
        return np.empty(0, dtype=np.int8)

    t_ok = np.isfinite(t)
    s_ok = np.isfinite(s)
    out = np.full(n, QARTOD_NOT_EVALUATED, dtype=np.int8)

    if n >= 3:
        t_triad = t_ok[:-2] & t_ok[1:-1] & t_ok[2:]
        s_triad = s_ok[:-2] & s_ok[1:-1] & s_ok[2:]

        spike_t = np.full(n - 2, np.nan, dtype=float)
        spike_s = np.full(n - 2, np.nan, dtype=float)

        if bool(t_triad.any()):
            spike_t[t_triad] = np.abs(
                t[1:-1][t_triad] - 0.5 * (t[:-2][t_triad] + t[2:][t_triad])
            ) - np.abs(0.5 * (t[2:][t_triad] - t[:-2][t_triad]))
        if bool(s_triad.any()):
            spike_s[s_triad] = np.abs(
                s[1:-1][s_triad] - 0.5 * (s[:-2][s_triad] + s[2:][s_triad])
            ) - np.abs(0.5 * (s[2:][s_triad] - s[:-2][s_triad]))

        fail_t = t_triad & (spike_t > float(thresholds.spike_temp_fail_c))
        fail_s = s_triad & (spike_s > float(thresholds.spike_sal_fail_psu))

        # Evaluable como PASS cuando la tríada de T es finita y:
        # - o bien S_i es NaN (regla S = NaN: solo se evalúa rama T),
        # - o bien S_i es finita y su tríada de S también es finita.
        pass_ready = t_triad & (~s_ok[1:-1] | s_triad)

        interior = np.full(n - 2, QARTOD_NOT_EVALUATED, dtype=np.int8)
        interior[pass_ready] = QARTOD_PASS
        interior[fail_t | fail_s] = QARTOD_FAIL
        out[1:-1] = interior

    out[~t_ok] = QARTOD_MISSING
    return out


def aggregate_qf_contract(
    qf_pressure: np.ndarray,
    qf_gross_range: np.ndarray,
    qf_flatline: np.ndarray,
    qf_density: np.ndarray,
    qf_spike: np.ndarray,
) -> np.ndarray:
    """
    Regla de agregación `qf_contract` (`CONTRATO.md` §2):
      1. Si alguna prueba es `9` (`MISSING`) -> `9`.
      2. Máximo entre pruebas evaluadas excluyendo `2` (`NOT_EVALUATED`): `4 > 3 > 1`.
      3. Si todas las pruebas fuesen `2` -> `2`.
    """
    if qf_pressure.shape[0] == 0:
        return np.empty(0, dtype=np.int8)
    mat = np.column_stack(
        [qf_pressure, qf_gross_range, qf_flatline, qf_density, qf_spike]
    ).astype(np.int8)
    has_missing = (mat == QARTOD_MISSING).any(axis=1)
    without_not_eval = np.where(mat == QARTOD_NOT_EVALUATED, np.int8(0), mat)
    max_eval = without_not_eval.max(axis=1)
    agg = np.where(max_eval == 0, np.int8(QARTOD_NOT_EVALUATED), max_eval).astype(np.int8)
    return np.where(has_missing, np.int8(QARTOD_MISSING), agg).astype(np.int8)


@dataclass(frozen=True, slots=True)
class Level1ContractResult:
    """Resultado completo por fila de las 5 pruebas de Nivel 1 + bandera agregada."""

    qf_pressure: np.ndarray
    qf_gross_range: np.ndarray
    qf_flatline: np.ndarray
    qf_density: np.ndarray
    qf_spike: np.ndarray
    qf_contract: np.ndarray
    reasons: list[str]
    suspect_reasons: list[str]
    metrics: dict[str, Any]


def _cast_group_indices(cast_ids: np.ndarray | None, n: int) -> list[np.ndarray]:
    """Índices por `cast_id` preservando el orden original de adquisición dentro de cada lance."""
    if cast_ids is None or n == 0:
        return [np.arange(n, dtype=int)] if n > 0 else []
    buckets: dict[object, list[int]] = {}
    for idx, cid in enumerate(cast_ids.tolist()):
        key = "__null__" if cid is None or (isinstance(cid, float) and np.isnan(cid)) else cid
        buckets.setdefault(key, []).append(idx)
    return [np.asarray(idxs, dtype=int) for idxs in buckets.values()]


def _flag_counts(arr: np.ndarray) -> dict[str, int]:
    return {
        "1": int((arr == QARTOD_PASS).sum()),
        "2": int((arr == QARTOD_NOT_EVALUATED).sum()),
        "3": int((arr == QARTOD_SUSPECT).sum()),
        "4": int((arr == QARTOD_FAIL).sum()),
        "9": int((arr == QARTOD_MISSING).sum()),
    }


def evaluate_level1_arrays(
    *,
    pressure: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    lat: float | np.ndarray = DEFAULT_REFERENCE_COORDS[0],
    lon: float | np.ndarray = DEFAULT_REFERENCE_COORDS[1],
    cast_ids: np.ndarray | None = None,
    thresholds: RadialContractThresholds | None = None,
) -> Level1ContractResult:
    """Evalúa las 5 pruebas de Nivel 1 de forma independiente por `cast_id`."""
    th = thresholds or default_thresholds_from_env()
    # Verificar disponibilidad de gsw desde la entrada (incluso en tablas vacías).
    _require_gsw()

    p = np.asarray(pressure, dtype=float)
    t = np.asarray(temp, dtype=float)
    s = np.asarray(sal, dtype=float)
    n = p.shape[0]

    lat_arr = np.broadcast_to(np.asarray(lat, dtype=float), (n,)) if n else np.empty(0, dtype=float)
    lon_arr = np.broadcast_to(np.asarray(lon, dtype=float), (n,)) if n else np.empty(0, dtype=float)

    qf_p = np.empty(n, dtype=np.int8)
    qf_r = np.empty(n, dtype=np.int8)
    qf_f = np.empty(n, dtype=np.int8)
    qf_d = np.empty(n, dtype=np.int8)
    qf_s = np.empty(n, dtype=np.int8)

    for idxs in _cast_group_indices(cast_ids, n):
        qf_p[idxs] = eval_qf_pressure(p[idxs])
        qf_r[idxs] = eval_qf_gross_range(t[idxs], s[idxs], thresholds=th)
        qf_f[idxs] = eval_qf_flatline(p[idxs], t[idxs], s[idxs], thresholds=th)
        qf_d[idxs] = eval_qf_density(
            p[idxs], t[idxs], s[idxs], lat=lat_arr[idxs], lon=lon_arr[idxs], thresholds=th
        )
        qf_s[idxs] = eval_qf_spike(t[idxs], s[idxs], thresholds=th)

    qf_c = aggregate_qf_contract(qf_p, qf_r, qf_f, qf_d, qf_s)

    reasons: list[str] = []
    suspect_reasons: list[str] = []
    for i in range(n):
        fail_parts: list[str] = []
        if qf_p[i] == QARTOD_FAIL:
            fail_parts.append(REASON_PRESSURE)
        if qf_r[i] == QARTOD_FAIL:
            fail_parts.append(REASON_RANGE)
        if qf_f[i] == QARTOD_FAIL:
            fail_parts.append(REASON_STUCK)
        if qf_d[i] == QARTOD_FAIL:
            fail_parts.append(REASON_DENSITY)
        if qf_s[i] == QARTOD_FAIL:
            fail_parts.append(REASON_SPIKE)
        reasons.append("+".join(fail_parts))

        susp_parts: list[str] = []
        if qf_c[i] == QARTOD_SUSPECT:
            if qf_r[i] == QARTOD_SUSPECT:
                susp_parts.append(REASON_COASTAL_SALINITY)
            if qf_f[i] == QARTOD_SUSPECT:
                susp_parts.append(REASON_FLATLINE_SUSPECT)
            if qf_d[i] == QARTOD_SUSPECT:
                susp_parts.append(REASON_DENSITY_SURFACE)
        suspect_reasons.append("+".join(susp_parts))

    metrics: dict[str, Any] = {
        "n_rows": int(n),
        "n_missing": int((qf_c == QARTOD_MISSING).sum()),
        "n_fail": int((qf_c == QARTOD_FAIL).sum()),
        "n_suspect": int((qf_c == QARTOD_SUSPECT).sum()),
        "n_not_evaluated": int((qf_c == QARTOD_NOT_EVALUATED).sum()),
        "n_pass": int((qf_c == QARTOD_PASS).sum()),
        "n_fail_pressure": int((qf_p == QARTOD_FAIL).sum()),
        "n_fail_gross_range": int((qf_r == QARTOD_FAIL).sum()),
        "n_fail_stuck": int((qf_f == QARTOD_FAIL).sum()),
        "n_fail_density_inversion": int((qf_d == QARTOD_FAIL).sum()),
        "n_fail_spike": int((qf_s == QARTOD_FAIL).sum()),
        "n_suspect_coastal_salinity": int((qf_r == QARTOD_SUSPECT).sum()),
        "n_suspect_flatline": int((qf_f == QARTOD_SUSPECT).sum()),
        "n_suspect_density_surface": int((qf_d == QARTOD_SUSPECT).sum()),
        "n_density_evaluated": int(np.isin(qf_d, (QARTOD_PASS, QARTOD_SUSPECT, QARTOD_FAIL)).sum()),
        "counts_by_flag": {
            QF_PRESSURE_COL: _flag_counts(qf_p),
            QF_GROSS_RANGE_COL: _flag_counts(qf_r),
            QF_FLATLINE_COL: _flag_counts(qf_f),
            QF_DENSITY_COL: _flag_counts(qf_d),
            QF_SPIKE_COL: _flag_counts(qf_s),
            QF_CONTRACT_COL: _flag_counts(qf_c),
        },
        "temp_bounds": [th.temp_abs_min, th.temp_abs_max],
        "sal_bounds": [th.sal_abs_min, th.sal_abs_max],
        "sal_coastal_suspect_min": th.sal_coastal_suspect_min,
        "density_inversion_threshold_kg_m3": th.density_inversion_threshold_kg_m3,
        "density_surface_boundary_dbar": th.density_surface_boundary_dbar,
        "spike_bounds": [th.spike_temp_fail_c, th.spike_sal_fail_psu],
    }

    return Level1ContractResult(
        qf_pressure=qf_p,
        qf_gross_range=qf_r,
        qf_flatline=qf_f,
        qf_density=qf_d,
        qf_spike=qf_s,
        qf_contract=qf_c,
        reasons=reasons,
        suspect_reasons=suspect_reasons,
        metrics=metrics,
    )


def _extract_float_col(df: pl.DataFrame, candidates: tuple[str, ...]) -> tuple[np.ndarray | None, str | None]:
    cols_lower = {c.lower(): c for c in df.columns}
    for cand in candidates:
        real = cols_lower.get(cand.lower())
        if real is not None:
            return df[real].cast(pl.Float64, strict=False).to_numpy().astype(float), real
    return None, None


def _resolve_lat_lon_polars(df: pl.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    n = df.height
    radial: str | None = None
    if "radial_id" in df.columns:
        vals = [v for v in df["radial_id"].to_list() if v]
        radial = str(vals[0]) if vals else None
    ref_lat, ref_lon = reference_coords_for_radial(radial)

    lat_arr, _ = _extract_float_col(df, ("lat_deg", "lat", "latitude"))
    lon_arr, _ = _extract_float_col(df, ("lon_deg", "lon", "longitude"))

    if lat_arr is None:
        lat_out = np.full(n, ref_lat, dtype=float)
    else:
        lat_out = np.where(np.isfinite(lat_arr), lat_arr, ref_lat)

    if lon_arr is None:
        lon_out = np.full(n, ref_lon, dtype=float)
    else:
        lon_out = np.where(np.isfinite(lon_arr), lon_arr, ref_lon)

    if "radial_id" in df.columns and (lat_arr is None or lon_arr is None):
        rids = df["radial_id"].cast(pl.Utf8, strict=False).to_list()
        for i, rid in enumerate(rids):
            if rid:
                rlat, rlon = reference_coords_for_radial(str(rid))
                if lat_arr is None or not np.isfinite(lat_arr[i]):
                    lat_out[i] = rlat
                if lon_arr is None or not np.isfinite(lon_arr[i]):
                    lon_out[i] = rlon

    return lat_out, lon_out


def _resolve_cast_ids_polars(df: pl.DataFrame) -> np.ndarray | None:
    for col in ("cast_id", "cast", "acronimo", "source_file"):
        if col in df.columns:
            if "estacion" in df.columns and col != "source_file":
                c_vals = df[col].cast(pl.Utf8, strict=False).fill_null("?").to_list()
                e_vals = df["estacion"].cast(pl.Utf8, strict=False).fill_null("?").to_list()
                return np.asarray([f"{c}|{e}" for c, e in zip(c_vals, e_vals, strict=True)], dtype=object)
            return np.asarray(df[col].cast(pl.Utf8, strict=False).fill_null("?").to_list(), dtype=object)
    return None


def apply_radial_contract_polars(
    df: pl.DataFrame,
    *,
    thresholds: RadialContractThresholds | None = None,
) -> tuple[pl.DataFrame, Level1ContractResult]:
    """
    Aplica el Contrato de Nivel 1 sobre un `polars.DataFrame` de forma **no destructiva**:
    conserva intactas todas las filas y valores originales de `p`, `T` y `S`, y añade/actualiza
    las 6 columnas `Int8`: `qf_pressure`, `qf_gross_range`, `qf_flatline`, `qf_density`,
    `qf_spike`, `qf_contract`.
    """
    if pl is None:  # pragma: no cover
        raise ImportError("Polars es obligatorio para apply_radial_contract_polars.")
    if not isinstance(df, pl.DataFrame):
        raise TypeError(f"Se esperaba polars.DataFrame, recibido {type(df).__name__}")

    n = df.height
    lat_arr, lon_arr = _resolve_lat_lon_polars(df)

    p_arr, _ = _extract_float_col(df, ("pressure_dbar", "pressure", "presion_dbar", "prsm", "prdm", "pr"))
    if p_arr is None:
        z_arr, _ = _extract_float_col(df, ("profundidad_m", "depth", "depsm", "deps"))
        if z_arr is not None:
            p_arr = pressure_from_depth_m(z_arr, lat_arr)
        else:
            p_arr = np.full(n, np.nan, dtype=float)

    t_arr, _ = _extract_float_col(df, ("temperatura_c", "temperature", "temperatura", "temp"))
    if t_arr is None:
        t_arr = np.full(n, np.nan, dtype=float)

    s_arr, _ = _extract_float_col(df, ("salinidad_psu", "salinity", "salinidad", "sal"))
    if s_arr is None:
        s_arr = np.full(n, np.nan, dtype=float)

    cast_ids = _resolve_cast_ids_polars(df)
    res = evaluate_level1_arrays(
        pressure=p_arr,
        temp=t_arr,
        sal=s_arr,
        lat=lat_arr,
        lon=lon_arr,
        cast_ids=cast_ids,
        thresholds=thresholds,
    )

    enriched = df.with_columns(
        pl.Series(QF_PRESSURE_COL, res.qf_pressure.tolist(), dtype=pl.Int8),
        pl.Series(QF_GROSS_RANGE_COL, res.qf_gross_range.tolist(), dtype=pl.Int8),
        pl.Series(QF_FLATLINE_COL, res.qf_flatline.tolist(), dtype=pl.Int8),
        pl.Series(QF_DENSITY_COL, res.qf_density.tolist(), dtype=pl.Int8),
        pl.Series(QF_SPIKE_COL, res.qf_spike.tolist(), dtype=pl.Int8),
        pl.Series(QF_CONTRACT_COL, res.qf_contract.tolist(), dtype=pl.Int8),
    )
    return enriched, res


# ---------------------------------------------------------------------------
# Nivel 2 — Auditoría de coherencia temporal (desacoplada, solo JSON)
# ---------------------------------------------------------------------------


def _collect_temporal_frame(
    source: list[Path] | Any,
) -> pl.DataFrame:
    """Reúne en un `pl.DataFrame` los registros válidos (`qf_contract` no en `{4, 9}`) para Nivel 2."""
    if pl is None:  # pragma: no cover
        raise ImportError("Polars es obligatorio para evaluate_temporal_audit.")

    if isinstance(source, pl.DataFrame):
        frames = [source]
    else:
        frames = []
        for path in source:
            try:
                frames.append(pl.read_parquet(path))
            except Exception:
                continue

    norm_frames: list[pl.DataFrame] = []
    for raw in frames:
        if raw.is_empty():
            continue
        df_c = raw
        if QF_CONTRACT_COL not in df_c.columns:
            df_c, _ = apply_radial_contract_polars(df_c)

        p_arr, _ = _extract_float_col(
            df_c, ("pressure_dbar", "pressure", "presion_dbar", "prsm", "prdm", "pr")
        )
        if p_arr is None:
            lat_arr, _ = _resolve_lat_lon_polars(df_c)
            z_arr, _ = _extract_float_col(df_c, ("profundidad_m", "depth", "depsm", "deps"))
            p_arr = (
                pressure_from_depth_m(z_arr, lat_arr)
                if z_arr is not None
                else np.full(df_c.height, np.nan, dtype=float)
            )
        t_arr, _ = _extract_float_col(df_c, ("temperatura_c", "temperature", "temperatura", "temp"))
        if t_arr is None:
            continue

        fecha_col = next((c for c in ("fecha", "timestamp", "datetime", "date") if c in df_c.columns), None)
        if fecha_col is None:
            continue
        est_col = next((c for c in ("estacion", "station") if c in df_c.columns), None)
        if est_col is None:
            continue

        fechas = df_c[fecha_col]
        if fechas.dtype == pl.Utf8:
            fechas = fechas.str.to_datetime(strict=False)
        elif fechas.dtype == pl.Date:
            fechas = fechas.cast(pl.Datetime)
        if fechas.dtype != pl.Datetime:
            continue

        radial_s = (
            df_c["radial_id"].cast(pl.Utf8, strict=False).fill_null("unknown")
            if "radial_id" in df_c.columns
            else pl.Series("radial_id", ["unknown"] * df_c.height, dtype=pl.Utf8)
        )
        canon_est = (
            df_c["estacion_canonica"].cast(pl.Int32, strict=False)
            if "estacion_canonica" in df_c.columns
            else pl.Series("estacion_canonica", [None] * df_c.height, dtype=pl.Int32)
        )
        camp_s = (
            df_c["campaign_id"].cast(pl.Utf8, strict=False)
            if "campaign_id" in df_c.columns
            else fechas.dt.strftime("%Y-%m")
        )

        sub = pl.DataFrame(
            {
                "radial_id": radial_s,
                "station": df_c[est_col].cast(pl.Utf8, strict=False).fill_null("?"),
                "estacion_canonica": canon_est,
                "fecha": fechas,
                "campaign_id": camp_s,
                "pressure_dbar": p_arr,
                "temperatura_c": t_arr,
                QF_CONTRACT_COL: df_c[QF_CONTRACT_COL].cast(pl.Int8, strict=False),
            }
        ).filter(
            pl.col("fecha").is_not_null()
            & pl.col("pressure_dbar").is_not_null()
            & ~pl.col("pressure_dbar").is_nan()
            & pl.col("temperatura_c").is_not_null()
            & ~pl.col("temperatura_c").is_nan()
            & ~pl.col(QF_CONTRACT_COL).is_in([QARTOD_FAIL, QARTOD_MISSING])
        )
        if not sub.is_empty():
            norm_frames.append(sub)

    if not norm_frames:
        return pl.DataFrame()
    return pl.concat(norm_frames, how="vertical_relaxed")


def evaluate_temporal_audit(
    source: list[Path] | Any,
    *,
    run_id: str | None = None,
    thresholds: RadialContractThresholds | None = None,
) -> dict[str, Any]:
    """
    Nivel 2 (`CONTRATO.md` §4): Auditoría de coherencia temporal desacoplada (solo JSON).

    - Nunca modifica `qf_contract` ni filtra filas del pipeline.
    - Reutiliza `depth_bin` (`5/10/25`) de `ieo.pipelines.climatology`.
    - 4.1 Saltos intercampaña: `p >= 100 dbar`, `Δt <= 90 días` (`> 6 °C WARNING`, `> 12 °C ERROR`).
    - 4.2 Deriva instrumental: `p >= 200 dbar`, `> 5 años` de cobertura; pendiente robusta
      `scipy.stats.theilslopes` (`> 0.25 WARNING`, `> 0.60 CRITICAL`) + desplazamiento entre
      trienios consecutivos (`> 0.80 °C WARNING`).
    """
    from scipy.stats import theilslopes  # type: ignore[import-untyped]

    from ieo.pipelines.climatology import DEPTH_BIN_EDGES, depth_bin

    th = thresholds or default_thresholds_from_env()
    df = _collect_temporal_frame(source)

    jumps: list[dict[str, Any]] = []
    drifts: list[dict[str, Any]] = []

    if not df.is_empty():
        p_np = df["pressure_dbar"].to_numpy().astype(float)
        bins = depth_bin(p_np)
        df = df.with_columns(
            pl.Series("p_bin", bins, dtype=pl.Int32),
            pl.col("fecha").dt.year().cast(pl.Int32).alias("year"),
        ).filter(pl.col("p_bin") >= 0)

        edges = list(DEPTH_BIN_EDGES)

        def _bin_label(b: int) -> str:
            if 0 <= b < len(edges) - 1:
                return f"{edges[b]:g}-{edges[b + 1]:g} dbar"
            if b == len(edges) - 1:
                return f">={edges[-1]:g} dbar"
            return str(b)

        # --- 4.1 Saltos intercampaña estratificados (p >= 100 dbar, Δt <= 90 días) ---
        df_sub = df.filter(pl.col("pressure_dbar") >= float(th.intercampaign_min_pressure_dbar))
        if not df_sub.is_empty():
            camp_cells = (
                df_sub.group_by(["radial_id", "station", "p_bin", "campaign_id"])
                .agg(
                    pl.col("fecha").median().alias("campaign_date"),
                    pl.col("temperatura_c").median().alias("median_temp_c"),
                    pl.col("estacion_canonica").drop_nulls().first().alias("estacion_canonica"),
                    pl.len().alias("n_obs"),
                )
                .sort(["radial_id", "station", "p_bin", "campaign_date"])
            )
            for group_key, sub in camp_cells.group_by(
                ["radial_id", "station", "p_bin"], maintain_order=True
            ):
                if sub.height < 2:
                    continue
                radial_val, st_val, pbin_val = group_key
                sub_s = sub.sort("campaign_date")
                dates = sub_s["campaign_date"].to_list()
                camps = sub_s["campaign_id"].to_list()
                meds = sub_s["median_temp_c"].to_list()
                canon_st = sub_s["estacion_canonica"].drop_nulls().to_list()
                canon_int = int(canon_st[0]) if canon_st else None

                for k in range(1, len(dates)):
                    d0, d1 = dates[k - 1], dates[k]
                    if d0 is None or d1 is None:
                        continue
                    gap_days = (d1 - d0).total_seconds() / 86400.0
                    if gap_days <= 0.0 or gap_days > float(th.intercampaign_max_gap_days):
                        continue
                    delta_c = float(meds[k]) - float(meds[k - 1])
                    abs_d = abs(delta_c)
                    if abs_d > float(th.temp_month_delta_error_c):
                        sev = "ERROR"
                        code = "intercampaign_temp_jump_error"
                    elif abs_d > float(th.temp_month_delta_warn_c):
                        sev = "WARNING"
                        code = "intercampaign_temp_jump_warning"
                    else:
                        continue
                    b_lbl = _bin_label(int(pbin_val))
                    jumps.append(
                        {
                            "category": "intercampaign_jump",
                            "severity": sev,
                            "code": code,
                            "radial_id": str(radial_val),
                            "station": str(st_val),
                            "estacion_canonica": canon_int,
                            "p_bin": int(pbin_val),
                            "p_bin_label": b_lbl,
                            "campaign_prev": str(camps[k - 1]),
                            "campaign_curr": str(camps[k]),
                            "gap_days": round(float(gap_days), 2),
                            "delta_temp_c": round(delta_c, 4),
                            "message": (
                                f"Estación {st_val} ({b_lbl}): salto intercampaña "
                                f"{camps[k - 1]} -> {camps[k]} ({gap_days:.0f} días) de {delta_c:+.2f} °C."
                            ),
                        }
                    )

        # --- 4.2 Deriva instrumental profunda (p >= 200 dbar, > 5 años) ---
        df_deep = df.filter(pl.col("pressure_dbar") >= float(th.drift_min_pressure_dbar))
        if not df_deep.is_empty():
            yearly_cells = (
                df_deep.group_by(["radial_id", "station", "p_bin", "year"])
                .agg(
                    pl.col("temperatura_c").median().alias("annual_median_temp_c"),
                    pl.col("estacion_canonica").drop_nulls().first().alias("estacion_canonica"),
                    pl.len().alias("n_obs"),
                )
                .sort(["radial_id", "station", "p_bin", "year"])
            )
            for group_key, sub in yearly_cells.group_by(
                ["radial_id", "station", "p_bin"], maintain_order=True
            ):
                radial_val, st_val, pbin_val = group_key
                sub_s = sub.sort("year")
                years_arr = sub_s["year"].to_numpy().astype(int)
                meds_arr = sub_s["annual_median_temp_c"].to_numpy().astype(float)
                # Serie debe superar los 5 años de cobertura histórica (> 5 años).
                if years_arr.size <= int(th.min_years_for_trend):
                    continue
                if int(years_arr[-1] - years_arr[0]) <= int(th.min_years_for_trend) - 1:
                    continue

                canon_st = sub_s["estacion_canonica"].drop_nulls().to_list()
                canon_int = int(canon_st[0]) if canon_st else None
                b_lbl = _bin_label(int(pbin_val))

                ts_res = theilslopes(meds_arr, years_arr.astype(float))
                slope_f = float(ts_res[0])
                abs_slope = abs(slope_f)
                if abs_slope > float(th.temp_annual_median_slope_critical_per_year):
                    drifts.append(
                        {
                            "category": "instrumental_drift",
                            "severity": "CRITICAL",
                            "code": "instrumental_drift_theil_sen_critical",
                            "radial_id": str(radial_val),
                            "station": str(st_val),
                            "estacion_canonica": canon_int,
                            "p_bin": int(pbin_val),
                            "p_bin_label": b_lbl,
                            "n_years": int(years_arr.size),
                            "year_start": int(years_arr[0]),
                            "year_end": int(years_arr[-1]),
                            "slope_c_per_year": round(slope_f, 5),
                            "message": (
                                f"Estación {st_val} ({b_lbl}): pendiente Theil-Sen crítica "
                                f"{slope_f:+.3f} °C/año ({years_arr[0]}–{years_arr[-1]}); solicitar recalibración."
                            ),
                        }
                    )
                elif abs_slope > float(th.temp_annual_median_slope_warn_per_year):
                    drifts.append(
                        {
                            "category": "instrumental_drift",
                            "severity": "WARNING",
                            "code": "instrumental_drift_theil_sen_warning",
                            "radial_id": str(radial_val),
                            "station": str(st_val),
                            "estacion_canonica": canon_int,
                            "p_bin": int(pbin_val),
                            "p_bin_label": b_lbl,
                            "n_years": int(years_arr.size),
                            "year_start": int(years_arr[0]),
                            "year_end": int(years_arr[-1]),
                            "slope_c_per_year": round(slope_f, 5),
                            "message": (
                                f"Estación {st_val} ({b_lbl}): pendiente Theil-Sen elevada "
                                f"{slope_f:+.3f} °C/año ({years_arr[0]}–{years_arr[-1]}); revisar calibración."
                            ),
                        }
                    )

                w = int(th.drift_window_years)
                if years_arr.size >= 2 * w:
                    last_y = years_arr[-w:]
                    prev_y = years_arr[-2 * w : -w]
                    diff = float(np.nanmedian(meds_arr[-w:]) - np.nanmedian(meds_arr[-2 * w : -w]))
                    if abs(diff) > float(th.temp_window_mean_diff_warn_c):
                        drifts.append(
                            {
                                "category": "instrumental_drift",
                                "severity": "WARNING",
                                "code": "instrumental_drift_triennium_shift",
                                "radial_id": str(radial_val),
                                "station": str(st_val),
                                "estacion_canonica": canon_int,
                                "p_bin": int(pbin_val),
                                "p_bin_label": b_lbl,
                                "years_prev": [int(y) for y in prev_y.tolist()],
                                "years_last": [int(y) for y in last_y.tolist()],
                                "delta_temp_c": round(diff, 4),
                                "message": (
                                    f"Estación {st_val} ({b_lbl}): desplazamiento entre trienios "
                                    f"{prev_y[0]}–{prev_y[-1]} vs {last_y[0]}–{last_y[-1]} de {diff:+.2f} °C."
                                ),
                            }
                        )

    all_alerts = [*jumps, *drifts]
    by_sev = {
        "WARNING": sum(1 for a in all_alerts if a["severity"] == "WARNING"),
        "ERROR": sum(1 for a in all_alerts if a["severity"] == "ERROR"),
        "CRITICAL": sum(1 for a in all_alerts if a["severity"] == "CRITICAL"),
    }
    return {
        "run_id": run_id,
        "generated_at_utc": datetime.now(tz=UTC).isoformat(),
        "config": {
            "intercampaign_min_pressure_dbar": th.intercampaign_min_pressure_dbar,
            "intercampaign_max_gap_days": th.intercampaign_max_gap_days,
            "intercampaign_warn_c": th.temp_month_delta_warn_c,
            "intercampaign_error_c": th.temp_month_delta_error_c,
            "drift_min_pressure_dbar": th.drift_min_pressure_dbar,
            "drift_min_years_exclusive": th.min_years_for_trend,
            "drift_slope_warn_c_per_year": th.temp_annual_median_slope_warn_per_year,
            "drift_slope_critical_c_per_year": th.temp_annual_median_slope_critical_per_year,
            "drift_triennium_warn_c": th.temp_window_mean_diff_warn_c,
        },
        "summary": {
            "n_alerts": len(all_alerts),
            "n_intercampaign_jumps": len(jumps),
            "n_instrumental_drift": len(drifts),
            "by_severity": by_sev,
        },
        "intercampaign_jumps": jumps,
        "instrumental_drift": drifts,
        "alerts": all_alerts,
    }


# ---------------------------------------------------------------------------
# Utilidades de calendario y wrappers de resumen (Violation) para informes/UI
# ---------------------------------------------------------------------------


def _violations_sort_key(v: Violation) -> tuple[int, str]:
    order = {
        ViolationSeverity.CRITICAL: 0,
        ViolationSeverity.ERROR: 1,
        ViolationSeverity.WARNING: 2,
    }
    return order.get(v.severity, 3), v.code


def validate_sampling_dates_pandas(
    df: pd.DataFrame,
    *,
    col_fecha: str = "fecha",
    thresholds: RadialContractThresholds | None = None,
) -> list[Violation]:
    """Comprueba que ``fecha`` sea parseable y que el año calendario esté en rango operativo."""
    th = thresholds or default_thresholds_from_env()
    out: list[Violation] = []
    if col_fecha not in df.columns:
        return out

    ts = pd.to_datetime(df[col_fecha], errors="coerce", utc=False)
    n = len(ts)
    if n == 0:
        return out

    n_nat = int(ts.isna().sum())
    if n_nat == n:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "sampling_date_unparseable",
                f"Todas las {n} filas tienen ``{col_fecha}`` no parseable como fecha.",
                {"column": col_fecha, "n_rows": n},
            )
        )
        return sorted(out, key=_violations_sort_key)

    if n_nat > 0:
        out.append(
            Violation(
                ViolationSeverity.WARNING,
                "sampling_date_partially_missing",
                f"{n_nat} de {n} filas con ``{col_fecha}`` no parseable (NaT).",
                {"column": col_fecha, "n_nat": n_nat, "n_rows": n},
            )
        )

    ok = ts.dropna()
    years = ok.dt.year.astype("int64")
    y_min = int(years.min())
    y_max = int(years.max())
    bad_lo = years < th.sampling_year_min
    bad_hi = years > th.sampling_year_max
    n_lo = int(bad_lo.sum())
    n_hi = int(bad_hi.sum())
    if n_lo or n_hi:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "sampling_date_out_of_calendar_range",
                f"``{col_fecha}`` fuera del rango de años permitido "
                f"[{th.sampling_year_min}, {th.sampling_year_max}]: "
                f"{n_lo} fila(s) antes de {th.sampling_year_min}, {n_hi} fila(s) después de {th.sampling_year_max}. "
                f"Rango observado en datos válidos: {y_min}–{y_max}.",
                {
                    "column": col_fecha,
                    "year_min_seen": y_min,
                    "year_max_seen": y_max,
                    "n_below": n_lo,
                    "n_above": n_hi,
                    "allowed_min": th.sampling_year_min,
                    "allowed_max": th.sampling_year_max,
                },
            )
        )

    return sorted(out, key=_violations_sort_key)


def filter_sampling_dates_pandas(
    df: pd.DataFrame,
    *,
    col_fecha: str = "fecha",
    thresholds: RadialContractThresholds | None = None,
) -> tuple[pd.DataFrame, int]:
    """Elimina filas cuyo año en ``col_fecha`` quede fuera del rango operativo (para el visor/series)."""
    th = thresholds or default_thresholds_from_env()
    if col_fecha not in df.columns or df.empty:
        return df, 0

    ts = pd.to_datetime(df[col_fecha], errors="coerce", utc=False)
    years = ts.dt.year
    ok = years.notna() & (years >= th.sampling_year_min) & (years <= th.sampling_year_max)
    n_drop = int((~ok).sum())
    if n_drop == 0:
        return df, 0
    return df.loc[ok].copy(), n_drop


def infer_variable_kind(col_name: str) -> str:
    c = str(col_name).lower()
    if "temp" in c or c in ("temperatura", "temperatura_c"):
        return "temperature"
    if "sal" in c or "salin" in c:
        return "salinity"
    return "other"


def _violations_from_level1(res: Level1ContractResult, *, th: RadialContractThresholds) -> list[Violation]:
    out: list[Violation] = []
    m = res.metrics
    if m["n_fail_pressure"] > 0:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "pressure_non_monotonic_or_negative",
                f"{m['n_fail_pressure']} fila(s) con presión negativa o no monótona (Δp <= 0).",
                {"n_rows": m["n_fail_pressure"]},
            )
        )
    if m["n_fail_gross_range"] > 0:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "gross_range_out_of_bounds",
                f"{m['n_fail_gross_range']} fila(s) fuera de rango físico bruto "
                f"(T∈[{th.temp_abs_min}, {th.temp_abs_max}] °C, S∈[{th.sal_abs_min}, {th.sal_abs_max}] PSU).",
                {"n_rows": m["n_fail_gross_range"]},
            )
        )
    if m["n_suspect_coastal_salinity"] > 0:
        out.append(
            Violation(
                ViolationSeverity.WARNING,
                "coastal_salinity_suspect",
                f"{m['n_suspect_coastal_salinity']} fila(s) con salinidad costera baja (0 <= S < {th.sal_coastal_suspect_min} PSU).",
                {"n_rows": m["n_suspect_coastal_salinity"]},
            )
        )
    if m["n_fail_stuck"] > 0:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "flatline_sensor_fail",
                f"{m['n_fail_stuck']} fila(s) en racha congelada (N >= {th.stuck_run_length}).",
                {"n_rows": m["n_fail_stuck"]},
            )
        )
    if m["n_suspect_flatline"] > 0:
        out.append(
            Violation(
                ViolationSeverity.WARNING,
                "flatline_sensor_suspect",
                f"{m['n_suspect_flatline']} fila(s) en racha congelada sospechosa ({th.stuck_suspect_run_length} <= N < {th.stuck_run_length}).",
                {"n_rows": m["n_suspect_flatline"]},
            )
        )
    if m["n_fail_density_inversion"] > 0:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "density_inversion_deep",
                f"{m['n_fail_density_inversion']} fila(s) con inversión de densidad TEOS-10 (Δσ0 < -{th.density_inversion_threshold_kg_m3} kg/m³, p > {th.density_surface_boundary_dbar} dbar).",
                {"n_rows": m["n_fail_density_inversion"]},
            )
        )
    if m["n_suspect_density_surface"] > 0:
        out.append(
            Violation(
                ViolationSeverity.WARNING,
                "density_inversion_surface",
                f"{m['n_suspect_density_surface']} fila(s) con inversión superficial TEOS-10 (p <= {th.density_surface_boundary_dbar} dbar).",
                {"n_rows": m["n_suspect_density_surface"]},
            )
        )
    if m["n_fail_spike"] > 0:
        out.append(
            Violation(
                ViolationSeverity.ERROR,
                "qartod_spike_fail",
                f"{m['n_fail_spike']} fila(s) con pico bruto QARTOD (Spike_T > {th.spike_temp_fail_c} °C o Spike_S > {th.spike_sal_fail_psu} PSU).",
                {"n_rows": m["n_fail_spike"]},
            )
        )
    return out


def validate_profile_dataframe(
    df: pd.DataFrame,
    *,
    col_prof: str,
    col_value: str,
    col_estacion: str,
    cast_keys: tuple[str, ...] = ("acronimo", "estacion"),
    thresholds: RadialContractThresholds | None = None,
    variable_kind: str | None = None,
) -> list[Violation]:
    """Wrapper de resumen sobre `pd.DataFrame` usando exclusivamente las reglas de Nivel 1 (`CONTRATO.md`)."""
    th = thresholds or DEFAULT_THRESHOLDS
    kind = variable_kind or infer_variable_kind(col_value)
    out: list[Violation] = []

    req = [col_prof, col_value, col_estacion]
    for c in req:
        if c not in df.columns:
            out.append(
                Violation(
                    ViolationSeverity.ERROR,
                    "missing_column",
                    f"Falta columna requerida '{c}' para contrato de perfil.",
                    {"column": c},
                )
            )
            return sorted(out, key=_violations_sort_key)

    if kind not in ("temperature", "salinity"):
        return []

    z_or_p = pd.to_numeric(df[col_prof], errors="coerce").to_numpy(dtype=float)
    vals = pd.to_numeric(df[col_value], errors="coerce").to_numpy(dtype=float)
    est = pd.to_numeric(df[col_estacion], errors="coerce").to_numpy(dtype=float)
    if len(vals) == 0 or not (np.isfinite(z_or_p).any() and np.isfinite(vals).any() and np.isfinite(est).any()):
        return [
            Violation(
                ViolationSeverity.WARNING,
                "empty_after_coerce",
                "No quedan filas numéricas válidas (profundidad/valor/estación).",
            )
        ]

    is_pressure_col = "pres" in col_prof.lower() or col_prof.lower() in ("pr", "prsm", "prdm")
    p_arr = z_or_p if is_pressure_col else pressure_from_depth_m(z_or_p, DEFAULT_REFERENCE_COORDS[0])

    if kind == "temperature":
        temp_arr = vals
        sal_arr = np.full(len(vals), np.nan, dtype=float)
    else:
        temp_arr = np.full(len(vals), 15.0, dtype=float)
        sal_arr = vals

    gcols = [c for c in cast_keys if c in df.columns]
    if gcols:
        cast_ids = np.asarray(
            ["|".join(str(row[k]) for k in gcols) for _, row in df[gcols].iterrows()],
            dtype=object,
        )
    else:
        cast_ids = None

    res = evaluate_level1_arrays(
        pressure=p_arr,
        temp=temp_arr,
        sal=sal_arr,
        cast_ids=cast_ids,
        thresholds=th,
    )
    viols = _violations_from_level1(res, th=th)
    # Conservar alias históricos de código cuando falla rango bruto de una variable específica.
    if kind == "temperature" and int((res.qf_gross_range == QARTOD_FAIL).sum()) > 0:
        viols.append(
            Violation(
                ViolationSeverity.ERROR,
                "temp_out_of_absolute_range",
                f"{int((res.qf_gross_range == QARTOD_FAIL).sum())} filas con temperatura fuera de [{th.temp_abs_min}, {th.temp_abs_max}] °C.",
                {"n_rows": int((res.qf_gross_range == QARTOD_FAIL).sum())},
            )
        )
    elif kind == "salinity" and int((res.qf_gross_range == QARTOD_FAIL).sum()) > 0:
        viols.append(
            Violation(
                ViolationSeverity.ERROR,
                "salinity_out_of_absolute_range",
                f"{int((res.qf_gross_range == QARTOD_FAIL).sum())} filas con salinidad fuera de [{th.sal_abs_min}, {th.sal_abs_max}] PSU.",
                {"n_rows": int((res.qf_gross_range == QARTOD_FAIL).sum())},
            )
        )
    return sorted(viols, key=_violations_sort_key)


def validate_monthly_radial_series(
    monthly: pd.DataFrame,
    *,
    col_fecha: str = "fecha",
    col_val: str = "valor_prof",
    col_estacion: str = "estacion",
    thresholds: RadialContractThresholds | None = None,
    variable_kind: str | None = None,
) -> list[Violation]:
    """
    Wrapper de compatibilidad sobre una serie mensual agregada usando Theil-Sen y reglas de Nivel 2
    (`<= 90 días`, `> 5 años`). Para la auditoría estratificada completa usar `evaluate_temporal_audit`.
    """
    from scipy.stats import theilslopes  # type: ignore[import-untyped]

    th = thresholds or DEFAULT_THRESHOLDS
    kind = variable_kind or "temperature"
    out: list[Violation] = []

    for c in (col_fecha, col_val, col_estacion):
        if c not in monthly.columns:
            return [
                Violation(
                    ViolationSeverity.ERROR,
                    "missing_column",
                    f"Falta '{c}' en serie mensual.",
                    {"column": c},
                )
            ]

    if kind not in ("temperature", "salinity"):
        return []

    work = monthly.copy()
    work[col_fecha] = pd.to_datetime(work[col_fecha], errors="coerce")
    work[col_val] = pd.to_numeric(work[col_val], errors="coerce")
    work[col_estacion] = pd.to_numeric(work[col_estacion], errors="coerce")
    work = work.dropna(subset=[col_fecha, col_val, col_estacion]).sort_values(col_fecha)

    warm = th.temp_month_delta_warn_c if kind == "temperature" else th.sal_month_delta_warn_psu
    errm = th.temp_month_delta_error_c if kind == "temperature" else th.sal_month_delta_error_psu

    for est in work[col_estacion].dropna().unique():
        sub = work[work[col_estacion] == est].sort_values(col_fecha)
        if len(sub) < 2:
            continue
        v = sub[col_val].to_numpy(dtype=float)
        dates = sub[col_fecha].to_numpy()
        day_gaps = np.array(
            [
                (pd.Timestamp(dates[i + 1]) - pd.Timestamp(dates[i])).total_seconds() / 86400.0
                for i in range(len(dates) - 1)
            ]
        )
        gap_ok = (day_gaps > 0.0) & (day_gaps <= float(th.intercampaign_max_gap_days))
        d = np.abs(np.diff(v))[gap_ok]
        max_d = float(np.max(d)) if len(d) > 0 else 0.0

        if kind == "temperature":
            if max_d > errm:
                out.append(
                    Violation(
                        ViolationSeverity.ERROR,
                        "temp_month_to_month_spike",
                        f"Estación {int(est)}: salto intercampaña {max_d:.2f} °C (> {errm} °C).",
                        {"estacion": int(est), "max_delta_c": max_d},
                    )
                )
            elif max_d > warm:
                out.append(
                    Violation(
                        ViolationSeverity.WARNING,
                        "temp_month_to_month_jump",
                        f"Estación {int(est)}: salto intercampaña {max_d:.2f} °C (> {warm} °C).",
                        {"estacion": int(est), "max_delta_c": max_d},
                    )
                )

            sub_y = sub.copy()
            sub_y["_y"] = sub_y[col_fecha].dt.year
            yearly_med = sub_y.groupby("_y", as_index=True)[col_val].median().sort_index()
            years_arr = yearly_med.index.to_numpy(dtype=int)
            meds_arr = yearly_med.to_numpy(dtype=float)
            if len(years_arr) > th.min_years_for_trend:
                slope_f = float(theilslopes(meds_arr, years_arr.astype(float))[0])
                if abs(slope_f) > th.temp_annual_median_slope_critical_per_year:
                    out.append(
                        Violation(
                            ViolationSeverity.CRITICAL,
                            "temp_annual_median_trend_extreme",
                            f"Estación {int(est)}: pendiente Theil-Sen {slope_f:+.3f} °C/año (> {th.temp_annual_median_slope_critical_per_year}).",
                            {"estacion": int(est), "slope_c_per_year": slope_f},
                        )
                    )
                elif abs(slope_f) > th.temp_annual_median_slope_warn_per_year:
                    out.append(
                        Violation(
                            ViolationSeverity.WARNING,
                            "temp_annual_median_trend",
                            f"Estación {int(est)}: pendiente Theil-Sen {slope_f:+.3f} °C/año (> {th.temp_annual_median_slope_warn_per_year}).",
                            {"estacion": int(est), "slope_c_per_year": slope_f},
                        )
                    )

            if len(years_arr) >= 2 * th.drift_window_years:
                last_y = years_arr[-th.drift_window_years :]
                prev_y = years_arr[-2 * th.drift_window_years : -th.drift_window_years]
                diff = float(
                    np.nanmedian(meds_arr[-th.drift_window_years :])
                    - np.nanmedian(meds_arr[-2 * th.drift_window_years : -th.drift_window_years])
                )
                if abs(diff) > th.temp_window_mean_diff_warn_c:
                    out.append(
                        Violation(
                            ViolationSeverity.WARNING,
                            "temp_window_median_shift",
                            f"Estación {int(est)}: desplazamiento entre trienios {diff:+.2f} °C.",
                            {
                                "estacion": int(est),
                                "delta_c": diff,
                                "years_last": [int(x) for x in last_y],
                                "years_prev": [int(x) for x in prev_y],
                            },
                        )
                    )

    return sorted(out, key=_violations_sort_key)


def validate_canonical_ctd_polars(
    df: Any,
    *,
    thresholds: RadialContractThresholds | None = None,
) -> list[Violation]:
    """Evalúa un `polars.DataFrame` canónico con el Contrato de Nivel 1 y fechas de muestreo."""
    th = thresholds or default_thresholds_from_env()
    if pl is None:
        return [
            Violation(
                ViolationSeverity.WARNING,
                "polars_missing",
                "Polars no instalado; salto validación canónica.",
            )
        ]
    if not isinstance(df, pl.DataFrame):
        return [
            Violation(
                ViolationSeverity.ERROR,
                "invalid_input",
                "Se esperaba polars.DataFrame canónico.",
            )
        ]

    has_p_or_z = any(c in df.columns for c in ("pressure_dbar", "profundidad_m", "pressure", "depth"))
    if not has_p_or_z or "temperatura_c" not in df.columns:
        return [
            Violation(
                ViolationSeverity.WARNING,
                "canonical_missing_temp_cols",
                "DataFrame canónico sin presión/profundidad o temperatura_c; contrato omitido.",
            )
        ]

    _enriched, res = apply_radial_contract_polars(df, thresholds=th)
    out = _violations_from_level1(res, th=th)
    if "fecha" in df.columns:
        out.extend(
            validate_sampling_dates_pandas(
                df.select(["fecha"]).to_pandas(), col_fecha="fecha", thresholds=th
            )
        )
    out.sort(key=_violations_sort_key)
    return out


def format_violations_markdown(violations: list[Violation]) -> str:
    lines = []
    for v in violations:
        icon = "🔴" if v.severity in (ViolationSeverity.ERROR, ViolationSeverity.CRITICAL) else "🟠"
        lines.append(f"- {icon} **`{v.code}`** ({v.severity.value}): {v.message}")
    return "\n".join(lines) if lines else "_Sin incidencias._"


def format_contract_warning_postchart(v: Violation) -> str:
    """Texto breve en HTML para mostrar alertas del contrato o de `temporal_audit` en Streamlit."""
    d = v.details or {}
    _MAP = {
        "intercampaign_temp_jump_warning": ("📈", "Salto térmico intercampaña (WARNING)"),
        "intercampaign_temp_jump_error": ("🚨", "Salto térmico intercampaña (ERROR)"),
        "instrumental_drift_theil_sen_warning": ("📈", "Deriva Theil-Sen (WARNING)"),
        "instrumental_drift_theil_sen_critical": ("🚨", "Deriva Theil-Sen (CRITICAL)"),
        "instrumental_drift_triennium_shift": ("🔄", "Desplazamiento entre trienios (WARNING)"),
        "temp_month_to_month_jump": ("📈", "Salto térmico mensual elevado"),
        "temp_month_to_month_spike": ("🚨", "Salto térmico mensual crítico"),
        "temp_annual_median_trend": ("📈", "Tendencia en la mediana anual"),
        "temp_annual_median_trend_extreme": ("🚨", "Pendiente de mediana anual crítica"),
        "temp_window_median_shift": ("🔄", "Cambio en la mediana trienal"),
        "sampling_date_unparseable": ("📅", "Fecha de muestreo no parseable"),
        "sampling_date_partially_missing": ("📅", "Fechas parcialmente omitidas"),
        "sampling_date_out_of_calendar_range": ("📅", "Fecha fuera del rango permitido"),
        "pressure_non_monotonic_or_negative": ("📉", "Presión no monótona o negativa"),
        "gross_range_out_of_bounds": ("🌡️", "Valor fuera de rango físico bruto"),
        "coastal_salinity_suspect": ("💧", "Salinidad costera baja (posible pluma fluvial)"),
        "flatline_sensor_fail": ("🧊", "Sensor congelado (Flatline FAIL)"),
        "flatline_sensor_suspect": ("🧊", "Sensor congelado (Flatline SUSPECT)"),
        "density_inversion_deep": ("⚖️", "Inversión de densidad TEOS-10"),
        "density_inversion_surface": ("⚖️", "Inversión superficial de densidad TEOS-10"),
        "qartod_spike_fail": ("⚡", "Pico bruto QARTOD"),
    }
    icon, title = _MAP.get(v.code, ("⚠️", v.code.replace("_", " ").strip().capitalize()))
    est = d.get("station") or d.get("estacion")
    prefix = f"{icon} <b>{title}" + (f" (est. {est})" if est is not None else "") + ":</b> "
    return f"{prefix}{v.message}"


__all__ = [
    "DEFAULT_REFERENCE_COORDS",
    "DEFAULT_THRESHOLDS",
    "QARTOD_FAIL",
    "QARTOD_MISSING",
    "QARTOD_NOT_EVALUATED",
    "QARTOD_PASS",
    "QARTOD_SUSPECT",
    "QF_COLUMNS",
    "QF_CONTRACT_COL",
    "QF_DENSITY_COL",
    "QF_FLATLINE_COL",
    "QF_GROSS_RANGE_COL",
    "QF_PRESSURE_COL",
    "QF_SPIKE_COL",
    "RADIAL_REFERENCE_COORDS",
    "Level1ContractResult",
    "RadialContractThresholds",
    "Violation",
    "ViolationSeverity",
    "aggregate_qf_contract",
    "apply_radial_contract_polars",
    "default_thresholds_from_env",
    "eval_qf_density",
    "eval_qf_flatline",
    "eval_qf_gross_range",
    "eval_qf_pressure",
    "eval_qf_spike",
    "evaluate_level1_arrays",
    "evaluate_temporal_audit",
    "filter_sampling_dates_pandas",
    "format_contract_warning_postchart",
    "format_violations_markdown",
    "infer_variable_kind",
    "pressure_from_depth_m",
    "reference_coords_for_radial",
    "validate_canonical_ctd_polars",
    "validate_monthly_radial_series",
    "validate_profile_dataframe",
    "validate_sampling_dates_pandas",
]
