"""
Paso 02 del pipeline: contrato + cadena QC de 5 capas por perfil, en paralelo.

Cadena por perfil (IF_new_methodology):
  Capa 1 puertas fisicas -> Capa 2 features de residuos -> Capa 3 Isolation Forest
  -> Capa 4 umbral calibrado (si existe) -> Capa 5 flags IOC/UNESCO.

La climatologia de la Capa 2, el modelo IF de la Capa 3 (``TrainedIsolationForestBundle``) y el
umbral de la Capa 4 se calculan una sola vez antes de este paso, solo con los lances de train, y
se pasan por ruta: cada trabajador ve un unico perfil y no podria calcularlos. El trabajador
carga el bundle y solo hace inferencia.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ieo.monitoring.anomaly import (
    IsolationForestConfig,
    TrainedIsolationForestBundle,
    detect_anomalies_isolation_forest,
)
from ieo.monitoring.hitl import load_threshold
from ieo.pipelines.climatology import ClimatologyLookup
from ieo.validators.radial_contract import ViolationSeverity, validate_canonical_ctd_polars

ROW_ID_COL = "row_id"

#: Numero de arboles de la metodologia (Modulo 3).
DEFAULT_N_ESTIMATORS = 150


@dataclass(frozen=True, slots=True)
class QcOneResult:
    ok: bool
    skipped: bool
    clean_path: str | None
    n_contract_errors: int
    has_contract_error: bool
    n_anomalies: int
    error: str | None
    n_not_evaluated: int = 0
    n_bad_physical: int = 0
    n_suspect: int = 0
    n_missing: int = 0


def effective_n_estimators(n_rows: int, *, cap: int = DEFAULT_N_ESTIMATORS) -> int:
    """Menos árboles en perfiles pequeños (misma semilla y contamination)."""
    if n_rows <= 0:
        return 32
    # Perfil CTD típico: decenas–cientos de niveles; 200 árboles es redundante.
    scaled = max(48, min(cap, n_rows))
    return int(scaled)


def _outputs_paths(can_path: Path, run_data_dir: Path) -> tuple[Path, Path, Path]:
    stem = can_path.name.replace("ctd_canonical", "ctd_clean")
    clean = run_data_dir / stem
    anom = run_data_dir / can_path.name.replace("ctd_canonical", "ctd_anomalies")
    audit = run_data_dir / can_path.name.replace("ctd_canonical", "ctd_anomaly_audit")
    return clean, anom, audit


def qc_outputs_up_to_date(can_path: Path, run_data_dir: Path) -> bool:
    """True si clean/anomalies/audit existen y no son más viejos que el canónico."""
    clean, anom, audit = _outputs_paths(can_path, run_data_dir)
    if not (clean.is_file() and anom.is_file() and audit.is_file()):
        return False
    try:
        src_mtime = can_path.stat().st_mtime
        return (
            clean.stat().st_mtime >= src_mtime
            and anom.stat().st_mtime >= src_mtime
            and audit.stat().st_mtime >= src_mtime
        )
    except OSError:
        return False


@lru_cache(maxsize=2)
def _load_bundle(path_s: str, mtime_ns: int) -> TrainedIsolationForestBundle:
    """Carga el bundle una vez por proceso (``mtime_ns`` invalida la cache si cambia)."""
    return TrainedIsolationForestBundle.load(Path(path_s))


def _bundle_from_path(bundle_path: str | None) -> TrainedIsolationForestBundle | None:
    if not bundle_path:
        return None
    return _load_bundle(bundle_path, Path(bundle_path).stat().st_mtime_ns)


def _qc_one_impl(
    can_path: Path,
    run_data_dir: Path,
    *,
    run_id: str,
    reuse: bool,
    if_cap: int,
    if_jobs: int,
    clim_path: str | None = None,
    threshold: float | None = None,
    bundle_path: str | None = None,
) -> QcOneResult:
    import polars as pl

    clean_p, anom_p, audit_p = _outputs_paths(can_path, run_data_dir)

    if reuse and qc_outputs_up_to_date(can_path, run_data_dir):
        n_anom = 0
        with contextlib.suppress(Exception):
            n_anom = pl.scan_parquet(anom_p).select(pl.len()).collect().item()
        n_contract = 0
        try:
            df = pl.read_parquet(can_path)
            cv = validate_canonical_ctd_polars(df)
            n_contract = sum(1 for v in cv if v.severity == ViolationSeverity.ERROR)
        except Exception:
            pass
        return QcOneResult(
            ok=True,
            skipped=True,
            clean_path=str(clean_p),
            n_contract_errors=n_contract,
            has_contract_error=n_contract > 0,
            n_anomalies=int(n_anom),
            error=None,
        )

    try:
        df_can = pl.read_parquet(can_path)
        if ROW_ID_COL not in df_can.columns:
            raise ValueError(f"Artefacto canónico sin `{ROW_ID_COL}`: {can_path.name}")

        cv = validate_canonical_ctd_polars(df_can)
        n_contract_err = sum(1 for v in cv if v.severity == ViolationSeverity.ERROR)

        # Capa 2: climatologia precalculada. Si no existe, los residuos caen al respaldo
        # por perfil y el IF se apoya en gradientes y spikes.
        climatology = (
            ClimatologyLookup.load(Path(clim_path)) if clim_path else None
        )
        # Con bundle (entrenado en train) este trabajador solo hace inferencia. Se usa la
        # configuracion del bundle: define estratos y bandas con las que se entreno.
        bundle = _bundle_from_path(bundle_path)
        if bundle is None:
            raise ValueError("Falta `model_bundle_path` (TrainedIsolationForestBundle entrenado).")
        outs = detect_anomalies_isolation_forest(
            df=df_can,
            row_id_col=ROW_ID_COL,
            config=bundle.config,
            run_id=run_id,
            source_file=can_path.name,
            n_jobs=if_jobs,
            climatology=climatology,
            threshold=threshold,
            model_bundle=bundle,
        )

        outs.clean.write_parquet(clean_p)
        outs.anomalies.write_parquet(anom_p)
        outs.audit_log.write_parquet(audit_p)

        return QcOneResult(
            ok=True,
            skipped=False,
            clean_path=str(clean_p),
            n_contract_errors=n_contract_err,
            has_contract_error=n_contract_err > 0,
            n_anomalies=len(outs.anomalies),
            error=None,
            n_not_evaluated=int(outs.metrics.get("n_not_evaluated", 0) or 0),
            n_bad_physical=int(outs.metrics.get("flags_n_bad_physical", 0) or 0),
            n_suspect=int(outs.metrics.get("n_suspect", 0) or 0),
            n_missing=int(outs.metrics.get("n_missing", 0) or 0),
        )
    except Exception as exc:
        return QcOneResult(
            ok=False,
            skipped=False,
            clean_path=None,
            n_contract_errors=0,
            has_contract_error=False,
            n_anomalies=0,
            error=f"{can_path.name}: {type(exc).__name__}: {exc}",
        )


def _qc_worker(
    args: tuple[str, str, str, bool, int, int, str | None, float | None, str | None],
) -> QcOneResult:
    can_s, data_dir_s, run_id, reuse, if_cap, if_jobs, clim_s, threshold, bundle_s = args
    return _qc_one_impl(
        Path(can_s),
        Path(data_dir_s),
        run_id=run_id,
        reuse=reuse,
        if_cap=if_cap,
        if_jobs=if_jobs,
        clim_path=clim_s,
        threshold=threshold,
        bundle_path=bundle_s,
    )


def resolve_qc_workers(explicit: int | None = None) -> int:
    if explicit is not None and explicit > 0:
        return explicit
    raw = os.environ.get("IEO_QC_WORKERS", "").strip()
    if raw:
        try:
            n = int(raw)
            if n > 0:
                return n
        except ValueError:
            pass
    cpu = os.cpu_count() or 4
    return max(1, min(8, cpu - 1))


def run_qc_batch(
    *,
    canonical_paths: list[Path],
    run_data_dir: Path,
    run_id: str,
    on_progress: Callable[[int, int], None] | None = None,
    reuse: bool | None = None,
    workers: int | None = None,
    if_cap: int | None = None,
    climatology_path: Path | None = None,
    calibration_path: Path | None = None,
    model_bundle_path: Path | None = None,
) -> tuple[list[Path], list[str], int, int, int, int, int, int, int, int]:
    """
    Procesa todos los canónicos. Devuelve
    (clean_paths, step_errors, n_contract_errors, n_anomalies, n_skipped, n_files_contract_err,
    n_not_evaluated, n_bad_physical, n_suspect, n_missing).

    ``climatology_path`` es la tabla de la Capa 2 (ver `ieo.pipelines.climatology`) y
    ``calibration_path`` el umbral de la Capa 4. Sin umbral calibrado el Isolation Forest no
    condena por sí solo: únicamente las puertas físicas producen Flag 4.

    ``model_bundle_path`` es el `TrainedIsolationForestBundle` entrenado sobre train: cada
    trabajador lo carga y solo hace inferencia. Sin él se entrena un modelo por lance (respaldo).
    """
    if reuse is None:
        reuse = os.environ.get("IEO_REUSE_QC", "1").strip().lower() not in ("0", "false", "no")

    cap = (
        if_cap
        if if_cap is not None
        else _env_int_local("IEO_IF_N_ESTIMATORS", DEFAULT_N_ESTIMATORS) or DEFAULT_N_ESTIMATORS
    )
    n_workers = resolve_qc_workers(workers)
    if_jobs = 1 if n_workers > 1 else -1

    threshold: float | None = None
    if calibration_path is not None:
        threshold, _source = load_threshold(calibration_path)
    clim_s = str(climatology_path.resolve()) if climatology_path is not None else None
    bundle_s = (
        str(model_bundle_path.resolve())
        if model_bundle_path is not None and model_bundle_path.is_file()
        else None
    )

    clean_paths: list[Path] = []
    step_errors: list[str] = []
    n_contract = 0
    n_anomalies = 0
    n_skipped = 0
    n_files_contract_err = 0
    n_not_evaluated = 0
    n_bad_physical = 0
    n_suspect = 0
    n_missing = 0
    total = len(canonical_paths)
    done = 0

    task_args = [
        (
            str(p.resolve()),
            str(run_data_dir.resolve()),
            run_id,
            reuse,
            cap,
            if_jobs,
            clim_s,
            threshold,
            bundle_s,
        )
        for p in canonical_paths
    ]

    def _apply(r: QcOneResult) -> None:
        nonlocal n_contract, n_anomalies, n_skipped, n_files_contract_err
        nonlocal n_not_evaluated, n_bad_physical, n_suspect, n_missing
        if r.error:
            step_errors.append(r.error)
            return
        if r.clean_path:
            clean_paths.append(Path(r.clean_path))
        n_contract += r.n_contract_errors
        n_anomalies += r.n_anomalies
        n_not_evaluated += r.n_not_evaluated
        n_bad_physical += r.n_bad_physical
        n_suspect += r.n_suspect
        n_missing += r.n_missing
        if r.skipped:
            n_skipped += 1
        if r.has_contract_error:
            n_files_contract_err += 1

    if n_workers <= 1 or total <= 2:
        for args in task_args:
            _apply(_qc_worker(args))
            done += 1
            if on_progress:
                on_progress(done, total)
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            futures = [pool.submit(_qc_worker, a) for a in task_args]
            for fut in as_completed(futures):
                _apply(fut.result())
                done += 1
                if on_progress:
                    on_progress(done, total)

    return (
        clean_paths,
        step_errors,
        n_contract,
        n_anomalies,
        n_skipped,
        n_files_contract_err,
        n_not_evaluated,
        n_bad_physical,
        n_suspect,
        n_missing,
    )


def _env_int_local(name: str, default: int | None = None) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default
