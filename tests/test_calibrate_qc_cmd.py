"""G2-9 — el comando `ieo calibrate-qc` cierra el bucle de la Capa 4."""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl

from ieo.cli import build_parser, run_calibrate_qc
from ieo.observability.hitl import LABEL_COLUMN, calibration_path, load_threshold


def _labelled_csv(path: Path, *, both_classes: bool = True) -> Path:
    scores = [0.95, 0.90, 0.40, 0.20, 0.10]
    labels = [1, 1, 0, 0, 0] if both_classes else [1, 1, 1, 1, 1]
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"row_id": list(range(5)), "anomaly_score": scores, LABEL_COLUMN: labels}
    ).write_csv(path)
    return path


def test_parser_exposes_the_command() -> None:
    args = build_parser().parse_args(["calibrate-qc", "candidatos.csv"])
    assert args.cmd == "calibrate-qc"
    assert args.csv == "candidatos.csv"


def test_command_writes_the_threshold(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    csv = _labelled_csv(tmp_path / "qc_candidates.csv")

    assert run_calibrate_qc(project_root=root, csv_path=csv) == 0

    out = calibration_path(root)
    assert out.is_file()
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert 0.40 < saved["threshold"] <= 0.90
    assert saved["n_labelled"] == 5
    assert saved["n_faults"] == 2
    assert saved["source"] == "expert_labels"

    value, source = load_threshold(out)
    assert value == saved["threshold"]
    assert source == "expert_labels"


def test_command_fails_on_a_missing_csv(tmp_path: Path) -> None:
    assert run_calibrate_qc(project_root=tmp_path, csv_path=tmp_path / "no_existe.csv") == 1
    assert not calibration_path(tmp_path).exists()


def test_command_fails_when_the_expert_marked_only_one_class(tmp_path: Path) -> None:
    """Sin ejemplos de las dos clases no hay frontera que aprender."""
    csv = _labelled_csv(tmp_path / "solo_fallos.csv", both_classes=False)
    assert run_calibrate_qc(project_root=tmp_path / "proj", csv_path=csv) == 1
    assert not calibration_path(tmp_path / "proj").exists()
