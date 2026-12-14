"""G2-10 — la caché del paso 02 debe conocer el umbral y la climatología."""

from __future__ import annotations

import json
from pathlib import Path

from ieo.pipelines.cache import (
    QC_FINGERPRINT_KEY,
    qc_config_fingerprint,
    try_copy_cached_qc_triplet,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_fingerprint_is_stable_for_the_same_configuration(tmp_path: Path) -> None:
    clim = _write(tmp_path / "ctd_clim.parquet", "datos")
    thr = _write(tmp_path / "threshold.json", json.dumps({"threshold": 0.4}))
    assert qc_config_fingerprint([clim, thr]) == qc_config_fingerprint([clim, thr])


def test_fingerprint_changes_when_the_threshold_changes(tmp_path: Path) -> None:
    clim = _write(tmp_path / "ctd_clim.parquet", "datos")
    thr = tmp_path / "threshold.json"
    before = qc_config_fingerprint([clim, _write(thr, json.dumps({"threshold": 0.4}))])
    after = qc_config_fingerprint([clim, _write(thr, json.dumps({"threshold": 0.9}))])
    assert before != after


def test_fingerprint_changes_when_the_climatology_changes(tmp_path: Path) -> None:
    clim = tmp_path / "ctd_clim.parquet"
    thr = _write(tmp_path / "threshold.json", json.dumps({"threshold": 0.4}))
    before = qc_config_fingerprint([_write(clim, "pocos perfiles"), thr])
    after = qc_config_fingerprint([_write(clim, "el archivo historico completo"), thr])
    assert before != after


def test_calibrating_for_the_first_time_changes_the_fingerprint(tmp_path: Path) -> None:
    """Pasar de "sin umbral" a "con umbral" también debe invalidar la caché."""
    clim = _write(tmp_path / "ctd_clim.parquet", "datos")
    thr = tmp_path / "threshold.json"
    sin_umbral = qc_config_fingerprint([clim, thr])
    con_umbral = qc_config_fingerprint([clim, _write(thr, json.dumps({"threshold": 0.4}))])
    assert sin_umbral != con_umbral


def _cached_triplet(project_root: Path, slug: str) -> None:
    """Replica el layout de `pipeline_cache._kind_paths`: <cache>/<kind>/<slug>.<sufijo>."""
    cache = project_root / "outputs" / "artifact_cache"
    for kind, suffix in (
        ("clean", "ctd_clean.parquet"),
        ("anomalies", "ctd_anomalies.parquet"),
        ("audit", "ctd_anomaly_audit.parquet"),
    ):
        _write(cache / kind / f"{slug}.{suffix}", kind)


def test_cache_is_reused_when_the_configuration_matches(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _cached_triplet(root, "slug1")
    entry = {"slug": "slug1", QC_FINGERPRINT_KEY: "abc123"}
    ok = try_copy_cached_qc_triplet(
        project_root=root,
        entry=entry,
        stem="perfil",
        run_data_dir=tmp_path / "run",
        fingerprint="abc123",
    )
    assert ok
    assert (tmp_path / "run" / "perfil.ctd_clean.parquet").is_file()
    assert (tmp_path / "run" / "perfil.ctd_anomaly_audit.parquet").is_file()


def test_cache_is_rejected_when_the_threshold_changed(tmp_path: Path) -> None:
    """
    El caso que daba resultados silenciosamente incorrectos: el `.cnv` no cambió, pero el
    umbral sí, así que los flags cacheados se calcularon con otra frontera de decisión.
    """
    root = tmp_path / "proj"
    _cached_triplet(root, "slug1")
    entry = {"slug": "slug1", QC_FINGERPRINT_KEY: "huella_vieja"}
    ok = try_copy_cached_qc_triplet(
        project_root=root,
        entry=entry,
        stem="perfil",
        run_data_dir=tmp_path / "run",
        fingerprint="huella_nueva",
    )
    assert not ok
    assert not (tmp_path / "run" / "perfil.ctd_clean.parquet").exists()


def test_cache_without_fingerprint_is_rejected(tmp_path: Path) -> None:
    """Artefactos cacheados antes de este cambio: no se sabe con qué se calcularon."""
    root = tmp_path / "proj"
    _cached_triplet(root, "slug1")
    ok = try_copy_cached_qc_triplet(
        project_root=root,
        entry={"slug": "slug1"},
        stem="perfil",
        run_data_dir=tmp_path / "run",
        fingerprint="cualquiera",
    )
    assert not ok
