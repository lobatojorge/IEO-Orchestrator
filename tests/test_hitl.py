"""Capa 4 — arranque en frío y calibración con experto (IF_new_methodology, Módulo 4)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import polars as pl

from ieo.observability.hitl import (
    LABEL_COLUMN,
    calibrate_decision_threshold,
    calibrate_from_csv,
    extract_top_n_candidates,
    load_threshold,
    write_calibration,
    write_candidates_csv,
)


def _scored(n: int = 20) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "row_id": list(range(n)),
            "anomaly_score": [float(i) / n for i in range(n)],
            "qc_flag": [1] * n,
            "profundidad_m": [float(i) for i in range(n)],
        }
    )


def test_candidates_are_sorted_most_suspicious_first() -> None:
    cands = extract_top_n_candidates(_scored(), top_n=5)
    scores = cands["anomaly_score"].to_list()
    assert scores == sorted(scores, reverse=True)
    assert cands.height == 5


def test_candidates_carry_an_empty_label_column_for_the_expert() -> None:
    cands = extract_top_n_candidates(_scored(), top_n=3)
    assert LABEL_COLUMN in cands.columns
    assert cands[LABEL_COLUMN].null_count() == 3


def test_threshold_separates_faults_from_legitimate_hydrography() -> None:
    scores = np.array([0.1, 0.2, 0.3, 0.8, 0.9, 1.0])
    labels = np.array([0, 0, 0, 1, 1, 1])
    cal = calibrate_decision_threshold(labels, scores)
    assert cal is not None
    assert 0.3 < cal.threshold <= 0.8
    assert cal.youden_j == 1.0
    assert cal.n_faults == 3
    assert cal.n_labelled == 6


def test_single_class_labels_give_no_threshold() -> None:
    """Si el experto marca todo como bueno no hay nada que separar."""
    assert calibrate_decision_threshold(np.zeros(5), np.arange(5.0)) is None
    assert calibrate_decision_threshold(np.ones(5), np.arange(5.0)) is None


def test_missing_calibration_file_means_uncalibrated(tmp_path: Path) -> None:
    """Arranque en frío: mejor no condenar que condenar con una frontera inventada."""
    value, source = load_threshold(tmp_path / "no_existe.json")
    assert value is None
    assert source == "uncalibrated"


def test_threshold_round_trips_through_disk(tmp_path: Path) -> None:
    cal = calibrate_decision_threshold(
        np.array([0, 0, 1, 1]), np.array([0.1, 0.2, 0.9, 1.0])
    )
    assert cal is not None
    path = write_calibration(cal, tmp_path / "threshold.json")
    value, source = load_threshold(path)
    assert value == cal.threshold
    assert source == "expert_labels"


def test_calibration_from_a_labelled_csv(tmp_path: Path) -> None:
    """Flujo completo: exportar candidatos, etiquetar, calibrar."""
    cands = extract_top_n_candidates(_scored(), top_n=6)
    labels = [1 if s >= 0.85 else 0 for s in cands["anomaly_score"].to_list()]
    cands = cands.with_columns(pl.Series(LABEL_COLUMN, labels, dtype=pl.Int8))
    csv_path = write_candidates_csv(cands, tmp_path / "qc_candidates.csv")

    cal = calibrate_from_csv(csv_path)
    assert cal is not None
    assert cal.threshold >= 0.85
    assert cal.tpr == 1.0
    assert cal.fpr == 0.0


def test_unlabelled_csv_yields_no_threshold(tmp_path: Path) -> None:
    cands = extract_top_n_candidates(_scored(), top_n=4)
    csv_path = write_candidates_csv(cands, tmp_path / "sin_etiquetar.csv")
    assert calibrate_from_csv(csv_path) is None


def test_unscored_rows_never_crowd_out_real_candidates() -> None:
    """
    Las filas Flag 0 no tienen puntuación (NaN) y polars las ordena por delante de cualquier
    número al pedir descendente: si no se filtran, el experto recibe una lista vacía de
    contenido útil.
    """
    df = pl.DataFrame(
        {
            "row_id": [0, 1, 2, 3, 4, 5],
            "anomaly_score": [float("nan"), float("nan"), 0.1, 0.9, 0.5, float("nan")],
            "qc_flag": [0, 0, 1, 1, 1, 0],
        }
    )
    cands = extract_top_n_candidates(df, top_n=5)
    assert cands.height == 3
    assert cands["row_id"].to_list() == [3, 4, 2]
    assert not np.isnan(cands["anomaly_score"].to_numpy()).any()
