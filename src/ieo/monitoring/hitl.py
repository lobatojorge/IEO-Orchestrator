"""
Capa 4 - Arranque en frio y calibracion con experto (IF_new_methodology, Modulo 4).

El problema que resuelve
------------------------
El Isolation Forest da una puntuacion continua, no un si/no. Convertirla en si/no exige una
frontera, y no hay forma puramente estadistica de elegirla: solo un oceanografo sabe si un
nivel raro es un fallo de sonda o una lengua de agua real. En lugar de inventar un porcentaje
fijo de datos malos, se extraen los N candidatos mas extremos, un experto los etiqueta una
sola vez, y de esas etiquetas sale el umbral.

Flujo
-----
1. ``extract_top_n_candidates`` -> CSV ordenado por puntuacion descendente para revisar.
2. El experto rellena la columna ``etiqueta_experto`` con 1 (fallo) o 0 (hidrografia real).
3. ``calibrate_decision_threshold`` elige el umbral y lo guarda en JSON.
4. Las siguientes ejecuciones leen ese umbral; mientras no exista, el IF no condena solo.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

CALIBRATION_FILENAME = "threshold.json"
LABEL_COLUMN = "etiqueta_experto"
DEFAULT_TOP_N = 50


_CAST_ID_CANDIDATES: tuple[str, ...] = ("lance", "cast_id", "cast", "source_file")


def _resolve_cast_column(
    columns: list[str], *, distinct_casts: bool, distinct_by: str | None
) -> str | None:
    if distinct_by is not None:
        return distinct_by if distinct_by in columns else None
    if not distinct_casts:
        return None
    return next((c for c in _CAST_ID_CANDIDATES if c in columns), None)


def extract_top_n_candidates(
    df: pl.DataFrame,
    *,
    score_col: str = "anomaly_score",
    top_n: int = DEFAULT_TOP_N,
    distinct_casts: bool = True,
    distinct_by: str | None = None,
) -> pl.DataFrame:
    """
    Los ``top_n`` niveles con mayor puntuacion, con una columna de etiqueta vacia.

    Se ordena descendente porque tras la Capa 3 la puntuacion es S(x) = -decision_function:
    mas grande significa mas aislado, es decir mas sospechoso.

    Por defecto (``distinct_casts=True``) conserva **solo la fila mas anomala de cada lance**
    (detectando ``lance``, ``cast_id``, ``cast`` o ``source_file``, o usando ``distinct_by`` si
    se indica), de modo que un unico lance averiado no acapare el CSV y el experto revise
    ``top_n`` lances distintos. Si el DataFrame no trae columna de lance, devuelve las ``top_n``
    filas directamente.
    """
    if df.is_empty() or score_col not in df.columns:
        return pl.DataFrame()
    cast_col = _resolve_cast_column(
        df.columns, distinct_casts=distinct_casts, distinct_by=distinct_by
    )
    keep = [
        c
        for c in (
            "run_id",
            "source_file",
            "cast",
            "row_id",
            "fecha",
            "estacion",
            "radial_id",
            "profundidad_m",
            "temperatura_c",
            "salinidad_psu",
            score_col,
            "qc_flag",
            "qc_reason",
            "top_features",
        )
        if c in df.columns
    ]
    if cast_col is not None and cast_col not in keep:
        keep.append(cast_col)
    # Las filas Flag 0 no tienen puntuacion (NaN). Hay que descartarlas antes de ordenar:
    # polars coloca NaN por delante de cualquier numero al ordenar descendente, asi que si no
    # se filtran ocupan la lista entera y el experto no ve ningun candidato real.
    out = (
        df.select(keep)
        .filter(pl.col(score_col).is_not_null() & pl.col(score_col).is_not_nan())
        .sort(score_col, descending=True)
    )
    if cast_col is not None and cast_col in out.columns:
        out = out.unique(subset=[cast_col], keep="first", maintain_order=True)
    out = out.head(max(1, int(top_n)))
    return out.with_columns(pl.lit(None, dtype=pl.Int8).alias(LABEL_COLUMN))


def write_candidates_csv(candidates: pl.DataFrame, path: Path) -> Path:
    """Guarda el CSV de revision (listas de features serializadas como texto)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    out = candidates
    for name, dtype in out.schema.items():
        if dtype == pl.List(pl.String):
            out = out.with_columns(pl.col(name).list.join("; ").alias(name))
    out.write_csv(path)
    return path


@dataclass(frozen=True, slots=True)
class ThresholdCalibration:
    """Umbral de decision y la evidencia con la que se eligio."""

    threshold: float
    n_labelled: int
    n_faults: int
    tpr: float
    fpr: float
    youden_j: float
    calibrated_on: str
    source: str = "expert_labels"

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold": float(self.threshold),
            "n_labelled": int(self.n_labelled),
            "n_faults": int(self.n_faults),
            "tpr": float(self.tpr),
            "fpr": float(self.fpr),
            "youden_j": float(self.youden_j),
            "calibrated_on": self.calibrated_on,
            "source": self.source,
        }


def calibrate_decision_threshold(
    expert_labels: np.ndarray,
    scores: np.ndarray,
) -> ThresholdCalibration | None:
    """
    Elige el umbral que maximiza el indice J de Youden, J = TPR - FPR.

    Se prueba cada puntuacion observada como frontera candidata y se queda la que mejor
    separa "fallo de sensor" (1) de "hidrografia legitima" (0) sobre los candidatos
    etiquetados. J trata por igual los dos errores posibles: tirar un dato bueno y dejar
    pasar uno malo. Si solo hay una de las dos clases no hay nada que separar y devuelve None.
    """
    y = np.asarray(expert_labels, dtype=float)
    s = np.asarray(scores, dtype=float)
    ok = np.isfinite(y) & np.isfinite(s)
    y, s = y[ok], s[ok]
    if y.size == 0:
        return None
    pos = y >= 0.5
    n_pos = int(pos.sum())
    n_neg = int((~pos).sum())
    if n_pos == 0 or n_neg == 0:
        return None

    best: tuple[float, float, float, float] | None = None
    for cand in np.unique(s):
        pred = s >= cand
        tpr = float((pred & pos).sum() / n_pos)
        fpr = float((pred & ~pos).sum() / n_neg)
        j = tpr - fpr
        if best is None or j > best[0]:
            best = (j, float(cand), tpr, fpr)
    assert best is not None
    j, thr, tpr, fpr = best
    return ThresholdCalibration(
        threshold=thr,
        n_labelled=int(y.size),
        n_faults=n_pos,
        tpr=tpr,
        fpr=fpr,
        youden_j=j,
        calibrated_on=date.today().isoformat(),
    )


def calibration_path(project_root: Path) -> Path:
    """Ruta del umbral calibrado, persistente entre ejecuciones."""
    return project_root / "data" / "qc_calibration" / CALIBRATION_FILENAME


def write_calibration(calibration: ThresholdCalibration, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(calibration.to_dict(), indent=2), encoding="utf-8")
    return path


def load_threshold(path: Path) -> tuple[float | None, str]:
    """
    Lee el umbral calibrado.

    Devuelve ``(umbral, origen)``. Sin fichero o con fichero ilegible devuelve
    ``(None, "uncalibrated")``: mejor no condenar que condenar con una frontera inventada.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        value = float(raw["threshold"])
    except Exception:
        return None, "uncalibrated"
    if not np.isfinite(value):
        return None, "uncalibrated"
    return value, str(raw.get("source", "expert_labels"))


def calibrate_from_csv(csv_path: Path, *, score_col: str = "anomaly_score") -> ThresholdCalibration | None:
    """Calibra a partir del CSV de candidatos ya etiquetado por el experto."""
    try:
        df = pl.read_csv(csv_path)
    except Exception:
        return None
    if LABEL_COLUMN not in df.columns or score_col not in df.columns:
        return None
    labelled = df.filter(pl.col(LABEL_COLUMN).is_not_null())
    if labelled.is_empty():
        return None
    return calibrate_decision_threshold(
        labelled[LABEL_COLUMN].to_numpy().astype(float),
        labelled[score_col].to_numpy().astype(float),
    )
