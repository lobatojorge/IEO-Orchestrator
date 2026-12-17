"""Integracion de ``iforest_v2`` con el pipeline (``cli``) y con el visor (``run/pipeline_runs.py``)."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pipeline_runs as pr

from ieo import cli


class _Console:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.done: list[str] = []

    def step_warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def step_done(self, step: str, detail: str) -> None:
        self.done.append(step)


def test_step_is_skipped_with_warning_when_run_has_no_e2(tmp_path: Path) -> None:
    console = _Console()
    ok: list[str] = []
    failed: list[str] = []
    cli._run_iforest_v2_step(tmp_path, console=console, artifacts={}, steps_ok=ok, steps_failed=failed)
    assert ok == [] and failed == []
    assert len(console.warnings) == 1 and "omitido" in console.warnings[0]


def test_step_can_be_turned_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("IEO_IFOREST_V2", "off")
    console = _Console()
    cli._run_iforest_v2_step(tmp_path, console=console, artifacts={}, steps_ok=[], steps_failed=[])
    assert console.warnings == [] and console.done == []


def test_viewer_helpers_read_iforest_v2_outputs(tmp_path: Path) -> None:
    assert pr.read_iforest_v2_summary(tmp_path) is None
    assert pr.read_iforest_v2_top_casts(tmp_path) is None
    out = tmp_path / "iforest_v2"
    out.mkdir()
    (out / "iforest_v2_summary.json").write_text(json.dumps({"variantes": ["4d"]}), encoding="utf-8")
    pd.DataFrame({"cast_id": ["a"], "decision_function": [-0.2]}).to_csv(out / "audit_top15_casts_4d.csv", index=False)
    assert pr.read_iforest_v2_summary(tmp_path) == {"variantes": ["4d"]}
    top = pr.read_iforest_v2_top_casts(tmp_path, "4d")
    assert top is not None and top["cast_id"].tolist() == ["a"]
    (out / "iforest_v2_summary.json").write_text("{roto", encoding="utf-8")
    assert pr.read_iforest_v2_summary(tmp_path) is None
