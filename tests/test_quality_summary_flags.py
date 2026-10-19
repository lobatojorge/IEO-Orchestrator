"""G2-7 — el resumen de salud debe distinguir bueno, malo y **sin comprobar**."""

from __future__ import annotations

import polars as pl

from ieo.observability.quality_summary import build_health_summary, summarize_qc_flags


def _audit(flags: list[int], reasons: list[str], threshold: float | None = 0.5) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "row_id": list(range(len(flags))),
            "qc_flag": flags,
            "qc_reason": reasons,
            "threshold": [threshold] * len(flags),
        }
    )


def test_counts_each_flag_of_the_iode_scale() -> None:
    audit = _audit(
        [1, 9, 4, 2, 3],
        [
            "good",
            "missing_data",
            "density_inversion",
            "stratum_too_small_to_evaluate",
            "vertical_jump_moderate",
        ],
    )
    m = summarize_qc_flags(audit)
    assert m["qc_flags_available"] is True
    assert m["n_flag_1_good"] == 1
    assert m["n_flag_2_not_evaluated"] == 1
    assert m["n_flag_3_suspect"] == 1
    assert m["n_flag_4_bad"] == 1
    assert m["n_flag_9_missing"] == 1
    assert m["fraction_flag_4_bad"] == 0.2
    assert m["fraction_flag_3_suspect"] == 0.2
    assert m["fraction_flag_2_not_evaluated"] == 0.2


def test_lists_why_rows_were_condemned_most_common_first() -> None:
    audit = _audit(
        [4, 4, 4, 1],
        ["density_inversion", "density_inversion", "gross_range", "good"],
    )
    reasons = summarize_qc_flags(audit)["bad_reasons"]
    assert reasons[0] == {"reason": "density_inversion", "n": 2}
    assert {"reason": "gross_range", "n": 1} in reasons


def test_reports_the_threshold_and_its_origin() -> None:
    m = summarize_qc_flags(_audit([1, 4], ["good", "isolation_forest"], threshold=0.73))
    assert m["threshold"] == 0.73
    assert m["threshold_source"] == "expert_labels"


def test_uncalibrated_threshold_is_reported_as_such() -> None:
    m = summarize_qc_flags(_audit([1, 1], ["good", "good"], threshold=None))
    assert m["threshold"] is None
    assert m["threshold_source"] == "uncalibrated"


def test_audit_without_flags_says_so_instead_of_inventing_zeros() -> None:
    assert summarize_qc_flags(pl.DataFrame())["qc_flags_available"] is False
    legacy = pl.DataFrame({"row_id": [0, 1], "anomaly_score": [0.1, 0.2]})
    assert summarize_qc_flags(legacy)["qc_flags_available"] is False


def test_lists_why_rows_are_suspect() -> None:
    audit = _audit([3, 3, 1], ["vertical_jump_moderate", "vertical_jump_moderate", "good"])
    assert summarize_qc_flags(audit)["suspect_reasons"] == [
        {"reason": "vertical_jump_moderate", "n": 2}
    ]


def test_health_summary_includes_the_flag_breakdown() -> None:
    canonical = pl.DataFrame({"row_id": [0, 1, 2], "temperatura_c": [10.0, 11.0, 95.0]})
    audit = _audit([1, 2, 4], ["good", "stratum_too_small_to_evaluate", "gross_range"])
    health = build_health_summary(
        canonical=canonical,
        clean=canonical.head(2),
        anomalies=canonical.tail(1),
        audit_log=audit,
    )
    assert health.metrics["n_flag_4_bad"] == 1
    assert health.metrics["n_flag_2_not_evaluated"] == 1
    assert health.metrics["n_rows_in"] == 3
