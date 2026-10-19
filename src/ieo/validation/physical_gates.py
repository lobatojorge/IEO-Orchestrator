"""
Capa 1 - Contrato fisico determinista (IF_new_methodology, Modulo 1).

Que hace
--------
Tres comprobaciones **por fila**, sin aprendizaje automatico, sobre temperatura y salinidad:

1. ``check_gross_range``       - el valor es termodinamicamente posible?
2. ``check_stuck_values``      - el sensor se ha congelado mientras la sonda bajaba?
3. ``check_density_inversion`` - hay agua pesada encima de agua ligera (imposible)?

Diferencia con `radial_contract.py`
-----------------------------------
El contrato devuelve `Violation` **agregadas** ("37 filas fuera de rango"), utiles para informar.
Aqui hacen falta mascaras booleanas **fila a fila**, porque la Capa 5 (`qc_flags.py`) marca
Flag 4 a la fila concreta que falla. Los umbrales son los mismos: `RadialContractThresholds`
sigue siendo la unica fuente de verdad.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from ieo.validation.radial_contract import (
    RadialContractThresholds,
    default_thresholds_from_env,
    monotonic_depth_segment_bounds,
)

# Coordenadas de referencia por radial, usadas SOLO para la conversion TEOS-10 de salinidad
# practica a absoluta. Esa correccion es de orden 0.1 % y varia muy poco dentro de
# Galicia/Cantabrico, asi que el centroide del radial basta; no se usa para nada mas.
_RADIAL_REFERENCE_COORDS: dict[str, tuple[float, float]] = {
    "vigo": (42.15, -8.90),
    "coruna": (43.42, -8.45),
    "cudillero": (43.60, -6.15),
    "gijon": (43.67, -5.58),
    "santander": (43.50, -3.78),
}
_DEFAULT_COORDS: tuple[float, float] = (43.50, -6.00)

REASON_RANGE = "gross_range"
REASON_STUCK = "stuck_sensor"
REASON_DENSITY = "density_inversion"


@dataclass(frozen=True, slots=True)
class PhysicalGateResult:
    """Mascaras por fila, motivo acumulado y metricas de la capa."""

    fail_range: np.ndarray
    fail_stuck: np.ndarray
    fail_density: np.ndarray
    fail_jump: np.ndarray
    density_evaluated: np.ndarray
    missing: np.ndarray
    suspect: np.ndarray
    suspect_reasons: list[str]
    reasons: list[str]
    metrics: dict[str, Any]

    @property
    def failed(self) -> np.ndarray:
        """Fila que incumple alguna regla **critica**: Flag 4 sin pasar por el IF."""
        return self.fail_range | self.fail_stuck | self.fail_density | self.fail_jump

    @property
    def excluded_from_training(self) -> np.ndarray:
        """Filas que no deben entrenar el Isolation Forest: las condenadas y las vacias."""
        return self.failed | self.missing


def reference_coords_for_radial(radial_id: str | None) -> tuple[float, float]:
    """Centroide aproximado del radial (lat, lon) para la conversion TEOS-10."""
    if radial_id is None:
        return _DEFAULT_COORDS
    return _RADIAL_REFERENCE_COORDS.get(str(radial_id).strip().lower(), _DEFAULT_COORDS)


def check_gross_range(
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds,
) -> np.ndarray:
    """
    fail_i = [T_i fuera de rango] o [S_i fuera de rango]

    Rango de temperatura: [temp_abs_min, temp_abs_max].
    Rango de salinidad:   [sal_abs_min, sal_abs_max].
    Los nulos no fallan: ausencia de dato no es dato malo.
    """
    bad = np.zeros(int(temp.shape[0]), dtype=bool)
    t_ok = np.isfinite(temp)
    bad |= t_ok & ((temp < thresholds.temp_abs_min) | (temp > thresholds.temp_abs_max))
    s_ok = np.isfinite(sal)
    bad |= s_ok & ((sal < thresholds.sal_abs_min) | (sal > thresholds.sal_abs_max))
    return bad


def _stuck_one_variable(
    z: np.ndarray,
    v: np.ndarray,
    *,
    eps: float,
    min_depth_step_m: float,
    run_length: int,
) -> np.ndarray:
    """
    Marca rachas de ``run_length`` niveles con |delta v| < eps mientras delta z > paso minimo.

    Un valor repetido una sola vez es normal (resolucion del sensor). Lo patologico es la
    repeticion sostenida mientras la sonda sigue descendiendo.
    """
    n = len(v)
    out = np.zeros(n, dtype=bool)
    k = max(2, int(run_length))
    for a, b in monotonic_depth_segment_bounds(z, min_len=k):
        dz = np.diff(z[a:b])
        dv = np.diff(v[a:b])
        frozen = np.isfinite(dv) & (np.abs(dv) < float(eps)) & (dz > float(min_depth_step_m))
        if not bool(frozen.any()):
            continue
        # Una racha de k niveles son k-1 diferencias consecutivas congeladas.
        need = k - 1
        count = 0
        for i, is_frozen in enumerate(frozen.tolist()):
            if is_frozen:
                count += 1
                if count >= need:
                    out[a + i - count + 1 : a + i + 2] = True
            else:
                count = 0
    return out


def check_stuck_values(
    depth: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    thresholds: RadialContractThresholds,
) -> np.ndarray:
    """Sensor congelado en temperatura **o** en salinidad."""
    stuck_t = _stuck_one_variable(
        depth,
        temp,
        eps=thresholds.stuck_eps_temp_c,
        min_depth_step_m=thresholds.stuck_min_depth_step_m,
        run_length=thresholds.stuck_run_length,
    )
    if bool(np.isfinite(sal).any()):
        stuck_s = _stuck_one_variable(
            depth,
            sal,
            eps=thresholds.stuck_eps_sal_psu,
            min_depth_step_m=thresholds.stuck_min_depth_step_m,
            run_length=thresholds.stuck_run_length,
        )
    else:
        stuck_s = np.zeros_like(stuck_t)
    return stuck_t | stuck_s


def check_density_inversion(
    depth: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    *,
    lat: float,
    lon: float,
    thresholds: RadialContractThresholds,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Inestabilidad hidrostatica via TEOS-10 (``gsw``), con tolerancia por capas.

    SA = SA_from_SP(S, p, lon, lat);  CT = CT_from_t(SA, T, p);  sigma0 = sigma0(SA, CT)

    Condicion de estabilidad:  sigma0(n-1) + DT <= sigma0(n)   <=>   delta sigma0 >= -DT
    fail_i = [ sigma0_i - sigma0_{i-1} < -DT(p_i) ]

    La tolerancia DT no es constante en la columna:

    - ``p <= density_layer_boundary_dbar`` (100 dbar): DT = 0.08 kg/m3. En la capa de mezcla el
      viento genera turbulencia real, asi que pequenas inversiones son fisicas y no deben
      marcarse.
    - por debajo: DT = 0.03 kg/m3. Agua estratificada y estable, donde una inversion es
      sospechosa de entrada.

    Se evalua sobre la **diferencia** de densidad, no sobre la derivada por metro: es la forma
    que fija `Contract_new_methodology.txt` y la habitual en QC oceanografico (GTSPP, Argo).

    Devuelve ``(fail, evaluated)``. ``evaluated=False`` donde falta salinidad o no hay `gsw`:
    "no se pudo comprobar" nunca equivale a "esta mal".
    """
    n = len(depth)
    fail = np.zeros(n, dtype=bool)
    evaluated = np.zeros(n, dtype=bool)

    try:
        import gsw  # type: ignore[import-untyped]
    except ImportError:
        return fail, evaluated

    usable = np.isfinite(depth) & np.isfinite(temp) & np.isfinite(sal)
    if int(usable.sum()) < 2:
        return fail, evaluated

    # Presion (dbar) desde profundidad (m): gsw.p_from_z espera z negativa hacia abajo.
    p = np.full(n, np.nan, dtype=float)
    p[usable] = gsw.p_from_z(-depth[usable], lat)

    sa = np.full(n, np.nan, dtype=float)
    ct = np.full(n, np.nan, dtype=float)
    sigma0 = np.full(n, np.nan, dtype=float)
    sa[usable] = gsw.SA_from_SP(sal[usable], p[usable], lon, lat)
    ct[usable] = gsw.CT_from_t(sa[usable], temp[usable], p[usable])
    sigma0[usable] = gsw.sigma0(sa[usable], ct[usable])

    boundary = float(thresholds.density_layer_boundary_dbar)
    dt_upper = float(thresholds.density_dt_upper_kg_m3)
    dt_deep = float(thresholds.density_dt_deep_kg_m3)

    for a, b in monotonic_depth_segment_bounds(depth, min_len=2):
        dz = np.diff(depth[a:b])
        dsig = np.diff(sigma0[a:b])
        # Tolerancia del nivel inferior de cada par, que es el que se marca.
        p_lower = p[a + 1 : b]
        dt = np.where(p_lower <= boundary, dt_upper, dt_deep)
        ok = np.isfinite(dsig) & (dz > 0.0) & np.isfinite(p_lower)
        if not bool(ok.any()):
            continue
        # El par (i-1, i) es inestable: se marca el nivel inferior, que es el sospechoso.
        evaluated[a + 1 : b] |= ok
        fail[a + 1 : b] |= ok & (dsig < -dt)

    return fail, evaluated


REASON_VERTICAL_JUMP = "vertical_jump"
REASON_VERTICAL_JUMP_SUSPECT = "vertical_jump_moderate"


def _jump_bands(
    kind: str, thresholds: RadialContractThresholds
) -> tuple[tuple[float, float, float, float], ...]:
    """(dz_min, dz_max, umbral_aviso, umbral_error) por banda, para T o para S."""
    th = thresholds
    if kind == "temperature":
        warn_b, err_b = th.temp_adjacent_delta_warn_band_b_c, th.temp_adjacent_delta_error_band_b_c
        warn_c, err_c = th.temp_adjacent_delta_warn_band_c_c, th.temp_adjacent_delta_error_band_c_c
    else:
        warn_b, err_b = th.sal_adjacent_delta_warn_band_b_psu, th.sal_adjacent_delta_error_band_b_psu
        warn_c, err_c = th.sal_adjacent_delta_warn_band_c_psu, th.sal_adjacent_delta_error_band_c_psu
    return (
        (th.temp_adjacent_min_dz_m, th.temp_adjacent_band_b_max_m, warn_b, err_b),
        (th.temp_adjacent_band_b_max_m, th.temp_adjacent_max_dz_m, warn_c, err_c),
    )


def check_vertical_jump(
    depth: np.ndarray,
    values: np.ndarray,
    *,
    kind: str,
    thresholds: RadialContractThresholds,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Salto vertical entre niveles adyacentes, **por fila**, con las bandas de delta z del contrato.

    Devuelve ``(error, aviso)``. Es la version fila a fila de la regla que
    `validate_profile_dataframe` ya evaluaba de forma agregada ("3 perfiles con saltos
    moderados"): los umbrales son los mismos, lo que cambia es que aqui se sabe **que nivel**
    produjo el salto, que es lo que hace falta para ponerle un flag.

    Pares con delta z fuera de [min_dz, max_dz] se ignoran: demasiado cerca es ruido del sensor y
    demasiado lejos ya no es un gradiente local. Se marca el nivel inferior del par.
    """
    n = len(values)
    error = np.zeros(n, dtype=bool)
    warn = np.zeros(n, dtype=bool)
    bands = _jump_bands(kind, thresholds)

    for a, b in monotonic_depth_segment_bounds(depth, min_len=2):
        dz = np.diff(depth[a:b])
        dv = np.abs(np.diff(values[a:b]))
        usable = np.isfinite(dv) & np.isfinite(dz)
        if not bool(usable.any()):
            continue
        seg_err = np.zeros(dv.shape, dtype=bool)
        seg_warn = np.zeros(dv.shape, dtype=bool)
        for dz_lo, dz_hi, warn_lim, err_lim in bands:
            in_band = usable & (dz >= float(dz_lo)) & (dz <= float(dz_hi))
            if not bool(in_band.any()):
                continue
            seg_err |= in_band & (dv >= float(err_lim))
            seg_warn |= in_band & (dv >= float(warn_lim)) & (dv < float(err_lim))
        error[a + 1 : b] |= seg_err
        warn[a + 1 : b] |= seg_warn

    # Un nivel que ya es error no se degrada a aviso.
    return error, warn & ~error


def check_missing(depth: np.ndarray, temp: np.ndarray, sal: np.ndarray) -> np.ndarray:
    """
    Filas sin nada que calificar: Flag 9.

    Se considera ausente la fila que no trae **ninguna** variable medida (ni T ni S), o la que no
    trae profundidad, porque sin ella la medida no se puede situar en la columna de agua. Si solo
    falta la salinidad, la fila **no** es Flag 9: la temperatura sigue siendo un dato que se
    puede calificar, y la salinidad simplemente queda sin evaluar en las pruebas que la usan.
    """
    sin_medida = ~np.isfinite(temp) & ~np.isfinite(sal)
    return sin_medida | ~np.isfinite(depth)


def run_physical_gates(
    *,
    depth: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    radial_id: str | None = None,
    thresholds: RadialContractThresholds | None = None,
) -> PhysicalGateResult:
    """
    Evalua fila a fila todas las reglas del contrato que son propiedad de un nivel.

    Criticas (Flag 4): rango bruto, sensor congelado, inversion de densidad y salto vertical de
    severidad ERROR. No criticas (Flag 3): salto vertical de severidad WARNING. Ausencia de
    medida (Flag 9) se devuelve aparte.

    Las reglas del contrato que **no** son propiedad de un nivel —saltos mes a mes, pendiente de
    la mediana anual, desplazamiento entre ventanas— no aparecen aqui: hablan de la serie
    temporal de una estacion a lo largo de anos, no de un nivel de un perfil, y meterlas en el
    flag de una fila seria afirmar sobre el dato algo que es cierto sobre la serie.
    """
    th = thresholds or default_thresholds_from_env()
    lat, lon = reference_coords_for_radial(radial_id)

    missing = check_missing(depth, temp, sal)
    fail_range = check_gross_range(temp, sal, thresholds=th)
    fail_stuck = check_stuck_values(depth, temp, sal, thresholds=th)
    fail_density, density_evaluated = check_density_inversion(
        depth, temp, sal, lat=lat, lon=lon, thresholds=th
    )

    jump_err_t, jump_warn_t = check_vertical_jump(
        depth, temp, kind="temperature", thresholds=th
    )
    if bool(np.isfinite(sal).any()):
        jump_err_s, jump_warn_s = check_vertical_jump(
            depth, sal, kind="salinity", thresholds=th
        )
    else:
        jump_err_s = np.zeros_like(jump_err_t)
        jump_warn_s = np.zeros_like(jump_warn_t)

    fail_jump = jump_err_t | jump_err_s
    suspect = (jump_warn_t | jump_warn_s) & ~fail_jump

    reasons: list[str] = []
    for r, s_stuck, d, j in zip(
        fail_range.tolist(),
        fail_stuck.tolist(),
        fail_density.tolist(),
        fail_jump.tolist(),
        strict=True,
    ):
        parts: list[str] = []
        if r:
            parts.append(REASON_RANGE)
        if s_stuck:
            parts.append(REASON_STUCK)
        if d:
            parts.append(REASON_DENSITY)
        if j:
            parts.append(REASON_VERTICAL_JUMP)
        reasons.append("+".join(parts))

    suspect_reasons = [REASON_VERTICAL_JUMP_SUSPECT if s else "" for s in suspect.tolist()]

    return PhysicalGateResult(
        fail_range=fail_range,
        fail_stuck=fail_stuck,
        fail_density=fail_density,
        fail_jump=fail_jump,
        density_evaluated=density_evaluated,
        missing=missing,
        suspect=suspect,
        suspect_reasons=suspect_reasons,
        reasons=reasons,
        metrics={
            "n_rows": len(depth),
            "n_missing": int(missing.sum()),
            "n_fail_gross_range": int(fail_range.sum()),
            "n_fail_stuck": int(fail_stuck.sum()),
            "n_fail_density_inversion": int(fail_density.sum()),
            "n_fail_vertical_jump": int(fail_jump.sum()),
            "n_suspect_vertical_jump": int(suspect.sum()),
            "n_density_evaluated": int(density_evaluated.sum()),
            "temp_bounds": [th.temp_abs_min, th.temp_abs_max],
            "sal_bounds": [th.sal_abs_min, th.sal_abs_max],
            "density_dt": [th.density_dt_upper_kg_m3, th.density_dt_deep_kg_m3],
            "density_layer_boundary_dbar": th.density_layer_boundary_dbar,
            "reference_lat_lon": [lat, lon],
        },
    )
