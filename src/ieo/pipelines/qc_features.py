"""
Capa 2 - Ingenieria de features en espacio de residuos (IF_new_methodology, Modulo 2).

Por que no se alimenta el IF con T y S crudas
---------------------------------------------
En un perfil CTD la estructura dominante es la termoclina: la temperatura cae varios grados
en pocos metros porque asi es el oceano. Un IF entrenado sobre T cruda y profundidad aprende
esa estructura y marca como anomalos los niveles de la termoclina, que son los mas valiosos
del perfil. La solucion es no darle valores, sino **desviaciones respecto a lo esperado**:

- Residuo climatologico: cuanto se aparta este valor de lo normal **a esa profundidad**.
- Gradiente vertical:    cuanto cambia por metro.
- Spike:                 cuanto se despega del punto de arriba y del de abajo.

Un gradiente monotono muy fuerte (termoclina real) da spike ~ 0; solo un pico de un unico
nivel (fallo de sensor) da spike alto. Esa es la distincion que el IF crudo no podia hacer.

Todas las formulas se evaluan **dentro de un tramo de profundidad monotono**
(`monotonic_depth_segment_bounds`), para no calcular nada entre dos lances concatenados.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from ieo.validators.radial_contract import monotonic_depth_segment_bounds

#: Orden canonico de las columnas de la matriz X (N x 6) del Modulo 3.
FEATURE_COLUMNS: tuple[str, ...] = (
    "feat_t_res",
    "feat_s_res",
    "feat_grad_t",
    "feat_grad_s",
    "feat_spike_t",
    "feat_spike_s",
)

#: Paso vertical minimo (m) para que una derivada sea fiable.
MIN_DEPTH_STEP_M: float = 0.1

#: Suelo de la dispersion climatologica, evita dividir por ~0.
SIGMA_FLOOR: float = 0.01


def _segment_median_fill(a: int, b: int, out: np.ndarray) -> None:
    """Rellena los NaN del tramo [a, b) con su propia mediana (0.0 si el tramo es todo NaN)."""
    seg = out[a:b]
    finite = np.isfinite(seg)
    if bool(finite.all()):
        return
    med = float(np.nanmedian(seg)) if bool(finite.any()) else 0.0
    if not np.isfinite(med):
        med = 0.0
    seg[~finite] = med
    out[a:b] = seg


def compute_vertical_gradients(
    depth: np.ndarray,
    values: np.ndarray,
    *,
    min_depth_step_m: float = MIN_DEPTH_STEP_M,
) -> np.ndarray:
    """
    g_i = |(v_i - v_{i-1}) / (z_i - z_{i-1})|, solo si z_i - z_{i-1} > min_depth_step_m.

    Se toma el valor absoluto: lo que informa es la magnitud del cambio por metro, no si el
    perfil sube o baja. El primer nivel de cada tramo no tiene predecesor y recibe la mediana
    del tramo, no 0.0: un nivel sin derivada no es un nivel "tranquilo".
    """
    n = len(values)
    out = np.full(n, np.nan, dtype=float)
    for a, b in monotonic_depth_segment_bounds(depth, min_len=2):
        dz = np.diff(depth[a:b])
        dv = np.diff(values[a:b])
        ok = np.isfinite(dv) & (dz > float(min_depth_step_m))
        grad = np.full(dv.shape, np.nan, dtype=float)
        grad[ok] = np.abs(dv[ok] / dz[ok])
        out[a + 1 : b] = grad
        _segment_median_fill(a, b, out)
    out[~np.isfinite(out)] = 0.0
    return out


def compute_spike_scores(depth: np.ndarray, values: np.ndarray) -> np.ndarray:
    """
    spike_i = |v_i - (v_{i-1} + v_{i+1}) / 2| - |(v_{i+1} - v_{i-1}) / 2|   (QARTOD Spike Test)

    Es la formula completa de QARTOD: distancia del nivel al punto medio de sus vecinos menos
    media amplitud de la rampa entre ellos. Una rampa monotona, aunque sea muy pronunciada, da
    spike <= 0 (el punto esta sobre la recta que une a los vecinos y se descuenta la pendiente);
    solo un pico de un unico nivel da un valor positivo alto. Los extremos de cada tramo
    reciben la mediana del tramo, asi que nunca quedan NaN.
    """
    n = len(values)
    out = np.full(n, np.nan, dtype=float)
    for a, b in monotonic_depth_segment_bounds(depth, min_len=3):
        vs = values[a:b]
        out[a + 1 : b - 1] = np.abs(vs[1:-1] - 0.5 * (vs[:-2] + vs[2:])) - np.abs(
            0.5 * (vs[2:] - vs[:-2])
        )
        _segment_median_fill(a, b, out)
    out[~np.isfinite(out)] = 0.0
    return out


def compute_climatological_residuals(
    values: np.ndarray,
    clim_median: np.ndarray,
    clim_spread: np.ndarray,
    *,
    sigma_floor: float = SIGMA_FLOOR,
) -> np.ndarray:
    """
    res_i = (v_i - mediana_clima(bin, mes, estacion)) / max(dispersion_clima, sigma_floor)

    Es una distancia tipificada **con signo**: +7 es "7 desviaciones mas calido/salino de lo
    normal para esta estacion, este mes y esta profundidad" y -7 "mas frio/dulce". Conservar el
    signo permite distinguir una intrusion de agua calida o salina de una fria o dulce. Al estar
    normalizado por profundidad, la termoclina deja de ser una anomalia: se compara agua de 50 m
    con agua de 50 m.

    Las filas sin climatologia utilizable devuelven 0.0 (no aportan evidencia de anomalia),
    y `climatology.py` deja constancia de que se uso un nivel de respaldo.
    """
    spread = np.where(np.isfinite(clim_spread), clim_spread, np.nan)
    spread = np.maximum(spread, float(sigma_floor))
    res = (values - clim_median) / spread
    res[~np.isfinite(res)] = 0.0
    return res


@dataclass(frozen=True, slots=True)
class FeatureMatrix:
    """Matriz X (N x 6) del Modulo 3 mas la trazabilidad de como se construyo."""

    x: np.ndarray
    columns: tuple[str, ...]
    metrics: dict[str, Any]


def build_feature_matrix(
    *,
    depth: np.ndarray,
    temp: np.ndarray,
    sal: np.ndarray,
    temp_clim_median: np.ndarray | None = None,
    temp_clim_spread: np.ndarray | None = None,
    sal_clim_median: np.ndarray | None = None,
    sal_clim_spread: np.ndarray | None = None,
) -> FeatureMatrix:
    """
    X_i = [ T_res, S_res, |dT/dz|, |dS/dz|, spike_T, spike_S ]

    No se escala ninguna columna: el Isolation Forest parte por una variable a la vez, asi que
    es invariante a reescalados monotonos por columna. Los residuos conservan el signo (calido
    vs. frio) y el spike QARTOD es <= 0 en tramos suaves; los gradientes son magnitudes.
    """
    n = len(depth)
    zeros = np.zeros(n, dtype=float)

    t_res = (
        compute_climatological_residuals(temp, temp_clim_median, temp_clim_spread)
        if temp_clim_median is not None and temp_clim_spread is not None
        else zeros.copy()
    )
    s_res = (
        compute_climatological_residuals(sal, sal_clim_median, sal_clim_spread)
        if sal_clim_median is not None and sal_clim_spread is not None
        else zeros.copy()
    )
    grad_t = compute_vertical_gradients(depth, temp)
    grad_s = compute_vertical_gradients(depth, sal) if bool(np.isfinite(sal).any()) else zeros.copy()
    spike_t = compute_spike_scores(depth, temp)
    spike_s = compute_spike_scores(depth, sal) if bool(np.isfinite(sal).any()) else zeros.copy()

    x = np.column_stack([t_res, s_res, grad_t, grad_s, spike_t, spike_s]).astype(float)
    x[~np.isfinite(x)] = 0.0

    nonzero = {c: int(np.count_nonzero(x[:, i])) for i, c in enumerate(FEATURE_COLUMNS)}
    return FeatureMatrix(
        x=x,
        columns=FEATURE_COLUMNS,
        metrics={
            "n_rows": n,
            "n_features": len(FEATURE_COLUMNS),
            "has_salinity": bool(np.isfinite(sal).any()),
            "has_temp_climatology": temp_clim_median is not None,
            "has_sal_climatology": sal_clim_median is not None,
            "nonzero_per_feature": nonzero,
        },
    )
