"""Bandas Marcos iid (sin AR)."""

from __future__ import annotations

import numpy as np
import pandas as pd


def _load_analysis():
    from ieo.analysis import marcos_model

    return marcos_model


def test_holdout_bands_constant_width() -> None:
    mod = _load_analysis()
    idx = pd.date_range("2020-01-01", periods=24, freq="MS")
    rs = pd.Series(0.1 * np.random.default_rng(0).standard_normal(24), index=idx)
    cutoff = pd.Timestamp("2021-01-01")
    out, meta = mod.marcos_iid_bands_on_residuals(rs, cutoff_holdout_start=cutoff, holdout_months=6, fechas=idx)
    assert meta["error_model"] == "marcos_iid_gaussian"
    hold = out.loc[(out["fecha"] >= cutoff) & out["resid_fc_hi_95"].notna()]
    widths = (hold["resid_fc_hi_95"] - hold["resid_fc_lo_95"]).dropna()
    assert len(widths) >= 2
    assert float(widths.std()) < 1e-9
