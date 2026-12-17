"""
run/app.py — Sistema de Alerta Temprana · Calidad de datos ambientales (IEO)
============================================================================

Visor Streamlit multi-radial Cantábrico + capa de presentación para
stakeholders (divulgación web / arquitectura agnóstica).

La lógica de pipeline, contrato radial y carga Parquet/CNV permanece aquí;
textos EWS, KPIs y selector de fuente viven en ``viewer_presentation.py``.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

RUN_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = RUN_DIR.parent
_SRC_DIR = (PROJECT_ROOT / "src").resolve()
_IEO_LOCAL = _SRC_DIR / "ieo"


def _bootstrap_ieo_repo_path() -> None:
    """`run/` en path; `src/` primero; quita `ieo` pip homónimo de `sys.modules`."""
    run_s = str(RUN_DIR)
    if run_s not in sys.path:
        sys.path.insert(0, run_s)
    s = str(_SRC_DIR)
    while s in sys.path:
        sys.path.remove(s)
    sys.path.insert(0, s)
    local_init = (_IEO_LOCAL / "__init__.py").resolve()

    def _loaded_ieo_is_local(mod: object) -> bool:
        f = getattr(mod, "__file__", None)
        if f:
            return Path(f).resolve() == local_init
        p = getattr(mod, "__path__", None)
        if p is None:
            return False
        roots = list(p) if not isinstance(p, (str, bytes)) else [p]
        want = _IEO_LOCAL.resolve()
        return any(Path(x).resolve() == want for x in roots)

    if sys.modules.get("ieo") is not None and not _loaded_ieo_is_local(sys.modules["ieo"]):
        for k in list(sys.modules):
            if k == "ieo" or k.startswith("ieo."):
                del sys.modules[k]


_bootstrap_ieo_repo_path()

import streamlit as st
from pipeline_runs import (
    LATEST_SENTINEL,
    PipelineViewerLoadResult,
    clean_parquet_cache_token,
    load_pipeline_viewer_data,
    read_iforest_v2_summary,
    read_iforest_v2_top_casts,
    read_temporal_audit_dict,
    resolve_run_root_for_ui,
)

from ieo.execution.data_paths import cnv_dir
from ieo.io_handlers.cnv_layout import cnv_data_tree_fingerprint
from ieo.reports.figures_radiales import (
    build_radial_transect_map_figure,
    parse_radial_station_coords_from_methodology,
)
from ieo.reports.radial_cnv_geo import build_radial_geo_index, stations_to_plotly_dicts

st.set_page_config(
    page_title="Alerta Temprana · Calidad Ambiental · IEO",
    layout="wide",
    page_icon=str(RUN_DIR / "assets" / "logo.webp"),
)

# ── Google Fonts + CSS global (Dark Abyss — tokens del portfolio datastur) ──
st.markdown(
    """
<style>
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;700&display=swap');
@import url('https://fonts.googleapis.com/icon?family=Material+Icons');

/* Fuentes base */
html, body, [class*="css"], .stMarkdown, .stText, p, div, span, li {
    font-family: 'Plus Jakarta Sans', sans-serif !important;
}
code, pre, .mono, kbd {
    font-family: 'JetBrains Mono', monospace !important;
}

/* Tokens Dark Abyss en componentes Streamlit no cubiertos por config.toml */
/* Sidebar oculta: selección por mapa principal */
section[data-testid="stSidebar"] { display: none !important; }
[data-testid="collapsedControl"], [data-testid="stSidebarCollapsedControl"] { display: none !important; }
.stTabs [data-baseweb="tab-list"] {
    background-color: #080D16 !important;
    gap: 4px;
}
.stTabs [data-baseweb="tab"] {
    background-color: #0E1626 !important;
    border: 1px solid rgba(255,255,255,0.07) !important;
    border-radius: 6px 6px 0 0 !important;
    color: #A8BBCF !important;
    font-weight: 600;
    letter-spacing: 0.02em;
}
.stTabs [aria-selected="true"] {
    background-color: #162033 !important;
    color: #E2EAF4 !important;
    border-bottom-color: #080D16 !important;
}
/* Botones primarios → acento #00BFFF */
.stButton button[kind="primary"] {
    background-color: #00BFFF !important;
    color: #080D16 !important;
    font-weight: 700 !important;
    border: none !important;
}
.stButton button[kind="secondary"] {
    background-color: #0E1626 !important;
    color: #A8BBCF !important;
    border: 1px solid rgba(255,255,255,0.12) !important;
}
.stButton button[kind="secondary"]:hover {
    border-color: rgba(0,191,255,0.35) !important;
    color: #E2EAF4 !important;
}
/* Expanders */
details[data-testid="stExpander"] summary {
    color: #A8BBCF !important;
    font-size: 0.83rem !important;
    font-weight: 600 !important;
}
/* Evitar solapamiento del icono nativo con el contenido del expander */
details[data-testid="stExpander"] > div[data-testid="stExpanderDetails"] {
    padding-top: 10px !important;
}
/* Asegurar que Material Icons se renderice como icono, no como texto */
.material-icons {
    font-family: 'Material Icons' !important;
    font-size: 20px !important;
}
/* Texto secundario Streamlit */
.stCaption, small { color: #5B7FA3 !important; }
/* Separadores */
hr { border-color: rgba(255,255,255,0.07) !important; }
/* Ocultar barra de herramientas de Streamlit (Deploy, menú) */
[data-testid="stToolbar"],
[data-testid="stDecoration"],
[data-testid="stStatusWidget"],
#MainMenu,
header[data-testid="stHeader"] {
    display: none !important;
}
/* Eliminar padding top que Streamlit añade para la toolbar */
.stApp > header { display: none !important; }
.block-container { padding-top: 1.5rem !important; }
</style>
""",
    unsafe_allow_html=True,
)

import markdown
import numpy as np
import pandas as pd

METODOLOGIA_RADIALES_CUDILLERO_MD = PROJECT_ROOT / "docs" / "metodologia_radiales_cudillero.md"

_radial_contract_mod: object | None = None


def _load_radial_contract_mod() -> object:
    """Import perezoso: el contrato radial solo se carga al abrir la vista (arranque más rápido)."""
    global _radial_contract_mod
    if _radial_contract_mod is not None:
        return _radial_contract_mod
    _rc_path = _SRC_DIR / "ieo" / "validators" / "radial_contract.py"
    _rc_spec = importlib.util.spec_from_file_location("_ieo_streamlit_radial_contract", _rc_path)
    if _rc_spec is None or _rc_spec.loader is None:  # pragma: no cover
        raise ImportError(f"No se pudo cargar el contrato radial desde {_rc_path}")
    _rc_mod = importlib.util.module_from_spec(_rc_spec)
    sys.modules[str(_rc_spec.name)] = _rc_mod
    _rc_spec.loader.exec_module(_rc_mod)
    _radial_contract_mod = _rc_mod
    return _rc_mod


def _load_temporal_audit_violations(
    pipe_viewer: PipelineViewerLoadResult | None,
    *,
    radial_id: str | None,
    station_id: int | None,
    rc_mod: object,
) -> list:
    """Convierte alertas de ``temporal_audit.json`` (Nivel 2) en ``Violation`` sin bloquear gráficas."""
    if pipe_viewer is None:
        return []
    payload = read_temporal_audit_dict(pipe_viewer.run_root)
    if not payload:
        return []
    raw_alerts = payload.get("alerts")
    if not isinstance(raw_alerts, list):
        return []

    sev_enum = rc_mod.ViolationSeverity  # type: ignore[attr-defined]
    vio_cls = rc_mod.Violation  # type: ignore[attr-defined]
    out: list = []
    for item in raw_alerts:
        if not isinstance(item, dict):
            continue
        a_rad = str(item.get("radial_id") or "").strip().lower()
        if radial_id and a_rad and a_rad != "unknown" and a_rad != str(radial_id).strip().lower():
            continue
        if station_id is not None:
            canon_st = item.get("estacion_canonica")
            raw_st = item.get("station")
            matched = False
            if canon_st is not None:
                try:
                    matched = int(canon_st) == int(station_id)
                except (TypeError, ValueError):
                    matched = False
            elif raw_st is not None:
                try:
                    matched = int(float(str(raw_st))) == int(station_id)
                except (TypeError, ValueError):
                    matched = False
            if not matched:
                continue

        sev_raw = str(item.get("severity") or "WARNING").upper()
        if sev_raw == "CRITICAL" and hasattr(sev_enum, "CRITICAL"):
            sev = sev_enum.CRITICAL
        elif sev_raw in ("ERROR", "CRITICAL"):
            sev = sev_enum.ERROR
        else:
            sev = sev_enum.WARNING

        out.append(
            vio_cls(
                severity=sev,
                code=str(item.get("code") or "temporal_audit_alert"),
                message=str(item.get("message") or ""),
                details=dict(item),
            )
        )
    return out


# Metadatos de las variables del CSV: etiqueta legible y unidades para el gráfico.
# Las variables que no estén aquí usarán el nombre de columna como etiqueta y "" como unidad.
_VAR_META: dict[str, tuple[str, str]] = {
    "temperatura":        ("Temperatura",    "°C"),
    "temperatura_c":      ("Temperatura",    "°C"),
    "salinidad":          ("Salinidad",      "PSU"),
    "salinidad_psu":      ("Salinidad",      "PSU"),
    "fluorescencia":      ("Fluorescencia",  "μg/L"),
    "fluorescencia_cdom": ("Fluorescencia CDOM", "ppb"),
    "fluorescencia_afl":  ("Fluorescencia AFL",  "μg/L"),
    "par":                ("PAR",            "μE/m²/s"),
    "oxigeno":            ("Oxígeno",        "mL/L"),
    "o_100":              ("Oxígeno (100 m)","mL/L"),
    "turbidez_ntu":       ("Turbidez",       "NTU"),
    "densidad00":         ("Densidad",       "kg/m³"),
}


def _var_meta(col_name: str) -> tuple[str, str]:
    """Devuelve (var_label, var_units) para una columna, con fallback al nombre."""
    key = str(col_name).lower().strip()
    return _VAR_META.get(key, (str(col_name).replace("_", " ").title(), ""))


def _atac_allowed_for_column(col_name: str) -> bool:
    """Ahora el modelo Marcos+ATAC se aplica a cualquier variable numérica."""
    return True


# build_atac_monthly_figure y radial_contract: carga perezosa (ver render_radiales_cudillero / _render_series_and_atac).

# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def load_methodology(product_id: str) -> str:
    """Lee el Markdown de metodología desde docs/ o devuelve placeholder."""
    path = PROJECT_ROOT / "docs" / f"metodologia_{product_id}.md"
    if path.exists():
        try:
            return path.read_text(encoding="utf-8")
        except Exception:
            pass
    return (
        "<p>Texto de metodología pendiente de redacción (muestreo, estaciones, instrumental). "
        f"Puede editarse en <code>docs/metodologia_{product_id}.md</code>.</p>"
    )


def _cached_cudillero_methodology_text() -> str:
    if METODOLOGIA_RADIALES_CUDILLERO_MD.exists():
        try:
            return METODOLOGIA_RADIALES_CUDILLERO_MD.read_text(encoding="utf-8")
        except OSError:
            pass
    return load_methodology("radiales_cudillero")


# parse_radial_station_coords_from_methodology y build_cudillero_radial_map_figure
# viven en src/ieo/reports/figures_radiales.py (Plotly puro, sin Streamlit).
# Se importan al inicio del archivo desde ese módulo.


def _render_pipeline_provenance_banner(
    n_clean: int,
    n_anom: int,
    fecha_min: str,
    fecha_max: str,
    *,
    radial_label: str = "",
    station_codes: str = "",
) -> None:
    """
    Cuatro tarjetas de proveniencia: comunican que los datos han pasado por un pipeline
    de ingesta, auditoría, QC y análisis antes de llegar al visor.
    """
    # TODO(visor): estas tres etiquetas se calculan y NUNCA se renderizan en las
    # tarjetas de abajo, de modo que el porcentaje de datos limpios, los codigos
    # de estacion y el nombre de la radial no llegan a la pantalla aunque los
    # llamantes los pasen. Detectado por ruff (F841) al adoptar el linter; ver
    # docs/auditoria_vibecoding.md. No se borra porque la intencion del autor era
    # mostrarlas, y no se cablea a ciegas porque no hay verificacion visual.
    pct_clean = round(100.0 * n_clean / max(n_clean + n_anom, 1))  # noqa: F841
    codes_txt = station_codes or "estaciones de la radial"  # noqa: F841
    radial_txt = f" · {radial_label}" if radial_label else ""  # noqa: F841

    _SVG_ATTRS = "width='22' height='22' viewBox='0 0 24 24' fill='none' stroke='#00BFFF' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'"
    # Ingesta: base de datos / importar
    _SVG_INGEST = (
        f"<svg {_SVG_ATTRS}>"
        "<ellipse cx='12' cy='5' rx='9' ry='3'/>"
        "<path d='M21 12c0 1.66-4 3-9 3s-9-1.34-9-3'/>"
        "<path d='M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5'/>"
        "</svg>"
    )
    # Filtrado: embudo
    _SVG_FILTER = (
        f"<svg {_SVG_ATTRS}>"
        "<polygon points='22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3'/>"
        "</svg>"
    )
    # Detección de anomalías: radar / scan
    _SVG_SCAN = (
        f"<svg {_SVG_ATTRS}>"
        "<circle cx='12' cy='12' r='2'/>"
        "<path d='M16.24 7.76a6 6 0 0 1 0 8.49m-8.48-.01a6 6 0 0 1 0-8.49m11.31-2.82a10 10 0 0 1 0 14.14m-14.14 0a10 10 0 0 1 0-14.14'/>"
        "</svg>"
    )
    # Análisis: gráfica de barras
    _SVG_CHART = (
        f"<svg {_SVG_ATTRS}>"
        "<line x1='18' y1='20' x2='18' y2='10'/>"
        "<line x1='12' y1='20' x2='12' y2='4'/>"
        "<line x1='6' y1='20' x2='6' y2='14'/>"
        "<line x1='2' y1='20' x2='22' y2='20'/>"
        "</svg>"
    )

    items = [
        (_SVG_INGEST,  "Ingesta",               ""),
        (_SVG_FILTER,  "Filtrado",               ""),
        (_SVG_SCAN,    "Detección de anomalías", ""),
        (_SVG_CHART,   "Análisis",               ""),
    ]
    footer_note = (
        "Cifras de la última corrida cargada en el visor. "
        "Datos procesados mediante pipeline reproducible con trazabilidad completa."
    )

    parts = []
    for i, (icon, title, _body) in enumerate(items):
        if i > 0:
            parts.append(
                '<div style="display:flex;align-items:center;color:#5B7FA3;font-size:1.5rem;'
                'padding:0 6px;">&rsaquo;</div>'
            )
        parts.append(
            f'<div style="flex:1;text-align:center;padding:10px 4px;">'
            f'<div style="margin-bottom:6px;line-height:1;">{icon}</div>'
            f'<div style="font-size:0.62rem;font-weight:700;text-transform:uppercase;'
            f'letter-spacing:0.1em;color:#E2EAF4;">{title}</div>'
            f'</div>'
        )

    html = (
        '<div style="display:flex;align-items:center;justify-content:space-between;'
        'background:linear-gradient(90deg,#0E1626 0%,#080D16 100%);'
        'border:1px solid rgba(255,255,255,0.07);border-radius:10px;'
        'padding:10px 16px;margin:14px 0 10px;">'
        + "".join(parts)
        + '</div>'
        f"<p style='font-size:0.66rem;color:#5B7FA3;margin:0 0 14px 0;"
        f"font-family:\"JetBrains Mono\",monospace;text-align:center;'>{footer_note}</p>"
    )
    st.markdown(html, unsafe_allow_html=True)


def _render_data_governance_card() -> None:
    pass  # sustituida por _render_pipeline_provenance_banner (se llama con datos reales)


# ---------------------------------------------------------------------------
# Carga y validación de datos — cacheada por sesión
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner="Cargando Parquet de la ejecución seleccionada…")
def load_pipeline_viewer_data_for_ui(run_root_str: str, cache_token: str) -> PipelineViewerLoadResult | None:
    """Carga Parquet limpio + anomalías de una corrida (multi-radial).

    ``cache_token`` participa en la clave de caché de Streamlit (mtime/tamaño del Parquet limpio).
    """
    _ = cache_token
    return load_pipeline_viewer_data(Path(run_root_str))


_RADIAL_GEO_DISK_CACHE = Path("outputs") / "temporal" / "radial_geo_index.cache.json"


@st.cache_data(show_spinner="Indexando radiales en data/cnv/…")
def _cached_radial_geo_index(project_root_str: str, cache_token: str) -> dict:
    root = Path(project_root_str)
    cache_path = root / _RADIAL_GEO_DISK_CACHE
    if cache_path.is_file() and cache_token not in ("missing", "empty"):
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if raw.get("token") == cache_token and isinstance(raw.get("cities"), list):
                return {
                    "cities": raw["cities"],
                    "stations_by_radial": raw.get("stations_by_radial") or {},
                    "n_cnv_scanned": int(raw.get("n_cnv_scanned", 0)),
                    "n_with_coords": int(raw.get("n_with_coords", 0)),
                }
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass

    idx = build_radial_geo_index(root)
    payload = {
        "cities": [
            {
                "radial_id": c.radial_id,
                "label": c.label,
                "lat": c.lat,
                "lon": c.lon,
                "n_cnv": c.n_cnv,
            }
            for c in idx.cities
        ],
        "stations_by_radial": {
            rid: stations_to_plotly_dicts(sts)
            for rid, sts in idx.stations_by_radial.items()
        },
        "n_cnv_scanned": idx.n_cnv_scanned,
        "n_with_coords": idx.n_with_coords,
    }
    if cache_token not in ("missing", "empty"):
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            to_write = {"token": cache_token, **payload}
            cache_path.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return payload


def _resolve_viewer_cnv_dir(project_root: Path) -> Path:
    """Resuelve el directorio de `.cnv` para el visor: `IEO_CNV_DIR`, `data/raw/` o `data/cnv/`."""
    import os

    if os.environ.get("IEO_CNV_DIR", "").strip():
        return cnv_dir(project_root)
    raw = project_root / "data" / "raw"
    legacy = project_root / "data" / "cnv"
    if raw.is_dir() and any(raw.rglob("*.cnv")):
        return raw.resolve()
    if legacy.is_dir() and any(legacy.rglob("*.cnv")):
        return legacy.resolve()
    return cnv_dir(project_root)


def _cnv_index_cache_token(project_root: Path) -> str:
    return cnv_data_tree_fingerprint(_resolve_viewer_cnv_dir(project_root))


@st.cache_data(show_spinner="Cargando perfiles .cnv de la radial…", ttl=3600)
def _cached_radial_cnv_dataframe(project_root_str: str, radial_id: str, cache_token: str) -> tuple[pd.DataFrame, dict]:
    _ = cache_token
    from ieo.visualization.load_radial_cnv_profiles import load_radial_profiles_pandas, max_files_from_env

    df, stats = load_radial_profiles_pandas(
        Path(project_root_str),
        radial_id,
        max_files=max_files_from_env(),
    )
    return df, stats


def _point_customdata_scalar(point: dict, default: str | None = None) -> str | None:
    cd = point.get("customdata")
    if cd is None:
        return default
    if isinstance(cd, (list, tuple)) and cd:
        return str(cd[0])
    if isinstance(cd, np.ndarray) and cd.size > 0:
        return str(cd.flatten()[0])
    return str(cd) if cd is not None else default


def _map_selection_points(raw_map: object) -> list:
    if raw_map is None:
        return []
    try:
        if isinstance(raw_map, dict):
            return (raw_map.get("selection") or {}).get("points", [])
        return (getattr(raw_map, "selection", None) or {}).get("points", [])
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Hitos del investigador
# ---------------------------------------------------------------------------


def _render_investigator_highlights(
    res: object,
    var_unt: str,
    pipe_viewer: object | None = None,
    station_id: int | None = None,
    radial_id: str | None = None,
    violations: list | None = None,
) -> None:
    """
    3 hitos de la serie temporal + 2 tarjetones de calidad del pipeline
    (contrato radial e Isolation Forest) calculados desde res.pipe y res.meta.
    """
    pipe = res.pipe  # type: ignore[attr-defined]
    meta = res.meta  # type: ignore[attr-defined]

    obs = pipe["observation"].dropna()
    is_holdout_col = pipe["is_holdout"]
    fitted_train = pipe.loc[is_holdout_col == False, "fitted"].dropna()  # noqa: E712

    # 1. Rango histórico
    if len(obs) >= 2:
        rango_stat = f"{float(obs.min()):.1f}–{float(obs.max()):.1f} {var_unt}"
        rango_body = "Rango completo de valores observados en la serie."
        rango_accent = "#00BFFF"
    else:
        rango_stat, rango_body, rango_accent = "—", "Datos insuficientes.", "#5B7FA3"

    # 2. Amplitud estacional (peak-to-trough del ajuste en entrenamiento)
    if len(fitted_train) > 12:
        amp = float(fitted_train.max() - fitted_train.min())
        amp_stat = f"Δ {amp:.1f} {var_unt}"
        amp_body = "Diferencia máx.–mín. del ciclo estacional modelado."
        amp_accent = "#00BFFF"
    else:
        amp_stat, amp_body, amp_accent = "—", "Muestra insuficiente.", "#5B7FA3"

    # 3. Tendencia lineal
    slope = meta.get("slope_c_per_year") or meta.get("trend_slope")
    if slope is None and len(fitted_train) >= 24:
        x = np.arange(len(fitted_train), dtype=float)
        slope = float(np.polyfit(x, fitted_train.to_numpy(dtype=float), 1)[0]) * 12
    if slope is not None:
        slope_f = float(slope)
        sym = "↑" if slope_f > 0 else "↓"
        trend_stat = f"{sym} {abs(slope_f):.3f} {var_unt}/año"
        trend_body = "Pendiente lineal estimada del ajuste (período de entrenamiento)."
        trend_accent = "#ef4444" if slope_f > 0 else "#22c55e"
    else:
        trend_stat, trend_body, trend_accent = "—", "No disponible.", "#5B7FA3"

    # SVG icons (18 px, stroke-only)
    _s = (
        "width='18' height='18' viewBox='0 0 24 24' fill='none' "
        "stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'"
    )
    _icon_range = f"<svg {_s}><line x1='3' y1='6' x2='21' y2='6'/><line x1='3' y1='12' x2='21' y2='12'/><line x1='3' y1='18' x2='21' y2='18'/></svg>"
    _icon_wave = f"<svg {_s}><path d='M2 12c2-4 4-4 6 0s4 4 6 0 4-4 6 0'/></svg>"
    _icon_trend = f"<svg {_s}><polyline points='22 7 13.5 15.5 8.5 10.5 2 17'/><polyline points='16 7 22 7 22 13'/></svg>"

    def _hi_card(icon: str, label: str, stat: str, body: str, accent: str) -> str:
        return (
            f"<div style='background:#0A1220;border-radius:10px;padding:12px 14px;"
            f"border-top:2px solid {accent};'>"
            f"<div style='display:flex;align-items:center;gap:6px;margin-bottom:4px;'>"
            f"<span style='color:{accent};line-height:1;'>{icon}</span>"
            f"<span style='font-size:0.57rem;font-weight:700;text-transform:uppercase;"
            f"letter-spacing:0.12em;color:#5B7FA3;'>{label}</span>"
            f"</div>"
            f"<div style='font-family:\"JetBrains Mono\",monospace;font-size:0.92rem;"
            f"font-weight:700;color:{accent};margin-bottom:3px;'>{stat}</div>"
            f"<div style='font-size:0.67rem;color:#A8BBCF;line-height:1.45;'>{body}</div>"
            f"</div>"
        )

    # ── 3 hitos de la serie ────────────────────────────────────────────────
    cards = (
        _hi_card(_icon_range, "Rango histórico", rango_stat, rango_body, rango_accent)
        + _hi_card(_icon_wave, "Amplitud estacional", amp_stat, amp_body, amp_accent)
        + _hi_card(_icon_trend, "Tendencia", trend_stat, trend_body, trend_accent)
    )
    st.markdown(
        "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
        "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;"
        "margin:20px 0 10px;border-top:1px solid rgba(255,255,255,0.07);padding-top:16px;'>"
        "Hitos de la serie</p>"
        "<div style='display:grid;grid-template-columns:repeat(3,1fr);gap:8px;'>"
        + cards
        + "</div>",
        unsafe_allow_html=True,
    )

    # ── Tarjetones de calidad del pipeline ─────────────────────────────────
    # Violaciones / alertas de coherencia temporal (temporal_audit.json)
    _rc_mod = _load_radial_contract_mod()
    vios = violations or []
    _crit_sev = getattr(_rc_mod.ViolationSeverity, "CRITICAL", _rc_mod.ViolationSeverity.ERROR)
    n_err = len(
        [v for v in vios if v.severity in (_rc_mod.ViolationSeverity.ERROR, _crit_sev)]
    )
    n_warn = len([v for v in vios if v.severity == _rc_mod.ViolationSeverity.WARNING])
    if n_err == 0 and n_warn == 0:
        vio_stat = "Sin incidencias"
        vio_accent = "#10b981"
    elif n_err > 0:
        vio_stat = f"{n_err} error · {n_warn} aviso"
        vio_accent = "#ef4444"
    else:
        vio_stat = f"{n_warn} aviso"
        vio_accent = "#f59e0b"

    # Flags QC por estación: Flag 4 (malo) y Flag 0 (sin evaluar).
    # Las Flag 0 viajan dentro de los datos limpios porque no están condenadas, pero tampoco
    # están verificadas: mezclarlas con las Flag 1 sería afirmar algo que nadie comprobó.
    n_anom_est = 0
    n_unchecked_est = 0
    n_suspect_est = 0
    if (
        pipe_viewer is not None
        and hasattr(pipe_viewer, "df_anomalies")
        and station_id is not None
        and radial_id is not None
    ):
        from ieo.catalog.radials import filter_dataframe_to_radial
        from ieo.execution.data_paths import cnv_dir

        _cnv_root = cnv_dir(PROJECT_ROOT)
        df_anom_radial, _ = filter_dataframe_to_radial(
            pipe_viewer.df_anomalies, radial_id, cnv_root=_cnv_root
        )
        if not df_anom_radial.empty:
            n_anom_est = int(
                (df_anom_radial["estacion"] == int(station_id)).sum()
            )
        df_clean_viewer = getattr(pipe_viewer, "df_clean", None)
        _flag_col = (
            "qf_contract"
            if df_clean_viewer is not None and "qf_contract" in getattr(df_clean_viewer, "columns", [])
            else ("qc_flag" if df_clean_viewer is not None and "qc_flag" in getattr(df_clean_viewer, "columns", []) else None)
        )
        if df_clean_viewer is not None and _flag_col is not None:
            df_clean_radial, _ = filter_dataframe_to_radial(
                df_clean_viewer, radial_id, cnv_root=_cnv_root
            )
            if not df_clean_radial.empty:
                _de_est = df_clean_radial["estacion"] == int(station_id)
                n_unchecked_est = int((_de_est & df_clean_radial[_flag_col].isin([0, 2])).sum())
                n_suspect_est = int((_de_est & (df_clean_radial[_flag_col] == 3)).sum())

    _partes = []
    if n_anom_est:
        _partes.append(f"{n_anom_est:,} Flag 4")
    if n_suspect_est:
        _partes.append(f"{n_suspect_est:,} Flag 3")
    if n_unchecked_est:
        _partes.append(f"{n_unchecked_est:,} sin evaluar")
    if not _partes:
        anom_stat = "0 filas marcadas"
        anom_accent = "#10b981"
    elif n_anom_est:
        anom_stat = " · ".join(_partes)
        anom_accent = "#f59e0b"
    elif n_suspect_est:
        anom_stat = " · ".join(_partes)
        anom_accent = "#eab308"
    else:
        anom_stat = " · ".join(_partes)
        anom_accent = "#64748b"

    # Contenido desplegable del contrato
    if n_err == 0 and n_warn == 0:
        _vio_detail = "<p style='color:#10b981;font-size:0.72rem;margin:6px 0 0;'>Sin incidencias en esta serie.</p>"
    else:
        _lines_html = "".join(
            f"<div style='padding:5px 0;border-bottom:1px solid rgba(255,255,255,0.05);"
            f"font-size:0.71rem;color:#E2EAF4;line-height:1.4;'>{_rc_mod.format_contract_warning_postchart(v)}</div>"
            for v in vios
        )
        _vio_detail = f"<div style='margin-top:8px;'>{_lines_html}</div>"

    # Contenido desplegable del IF
    _if_detail = (
        "<table style='width:100%;border-collapse:collapse;font-size:0.71rem;margin-top:8px;'>"
        "<tr style='color:#5B7FA3;'><th style='text-align:left;padding:3px 6px;'>Parámetro</th>"
        "<th style='text-align:left;padding:3px 6px;'>Valor</th></tr>"
        "<tr><td style='padding:3px 6px;color:#A8BBCF;font-family:\"JetBrains Mono\",monospace;'>"
        "<code>contamination</code></td><td style='padding:3px 6px;color:#E2EAF4;'>"
        "auto (sin tasa fija de datos malos)</td></tr>"
        "<tr style='background:rgba(255,255,255,0.02);'><td style='padding:3px 6px;color:#A8BBCF;"
        "font-family:\"JetBrains Mono\",monospace;'><code>features</code></td>"
        "<td style='padding:3px 6px;color:#E2EAF4;'>6 residuos: climático, gradiente "
        "vertical y spike, para T y S</td></tr>"
        "<tr><td style='padding:3px 6px;color:#A8BBCF;font-family:\"JetBrains Mono\",monospace;'>"
        "<code>n_estimators</code></td>"
        "<td style='padding:3px 6px;color:#E2EAF4;'>hasta 150 árboles</td></tr>"
        "<tr><td style='padding:3px 6px;color:#A8BBCF;font-family:\"JetBrains Mono\",monospace;'>"
        "<code>random_state</code></td><td style='padding:3px 6px;color:#E2EAF4;'>42</td></tr>"
        "</table>"
    )

    # Tarjetones desplegables como <details>/<summary>
    _card_css = (
        "<style>"
        "details.ieo-pipe-card{background:#0A1220;border-radius:10px;overflow:hidden;}"
        "details.ieo-pipe-card summary{"
        "  list-style:none;cursor:pointer;padding:12px 14px;"
        "  display:flex;flex-direction:column;gap:2px;"
        "}"
        "details.ieo-pipe-card summary::-webkit-details-marker{display:none;}"
        "details.ieo-pipe-card[open] summary{border-bottom:1px solid rgba(255,255,255,0.06);}"
        ".ieo-pipe-body{padding:0 14px 12px;}"
        "</style>"
    )

    _card_vio = (
        f"<details class='ieo-pipe-card' style='border-top:2px solid {vio_accent};'>"
        f"<summary>"
        f"<span style='display:flex;align-items:center;gap:6px;'>"
        f"<span style='font-size:0.57rem;font-weight:700;text-transform:uppercase;"
        f"letter-spacing:0.12em;color:#5B7FA3;'>🛡 Contrato radial</span>"
        f"<span style='font-size:0.55rem;color:#5B7FA3;margin-left:auto;'>▾</span>"
        f"</span>"
        f"<span style='font-family:\"JetBrains Mono\",monospace;font-size:0.92rem;"
        f"font-weight:700;color:{vio_accent};'>{vio_stat}</span>"
        f"</summary>"
        f"<div class='ieo-pipe-body'>{_vio_detail}</div>"
        f"</details>"
    )

    _card_if = (
        f"<details class='ieo-pipe-card' style='border-top:2px solid {anom_accent};'>"
        f"<summary>"
        f"<span style='display:flex;align-items:center;gap:6px;'>"
        f"<span style='font-size:0.57rem;font-weight:700;text-transform:uppercase;"
        f"letter-spacing:0.12em;color:#5B7FA3;'>🔍 Isolation Forest</span>"
        f"<span style='font-size:0.55rem;color:#5B7FA3;margin-left:auto;'>▾</span>"
        f"</span>"
        f"<span style='font-family:\"JetBrains Mono\",monospace;font-size:0.92rem;"
        f"font-weight:700;color:{anom_accent};'>{anom_stat}</span>"
        f"</summary>"
        f"<div class='ieo-pipe-body'>{_if_detail}</div>"
        f"</details>"
    )

    st.markdown(
        "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
        "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;"
        "margin:14px 0 6px;'>"
        "Calidad del pipeline</p>"
        + _card_css
        + "<div style='display:grid;grid-template-columns:1fr 1fr;gap:8px;'>"
        + _card_vio
        + _card_if
        + "</div>",
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# Vistas
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner="Agregando serie mensual por profundidad…")
def _monthly_value_at_depth(
    df: pd.DataFrame,
    col_fecha: str,
    col_prof: str,
    col_value: str,
    col_estacion: str,
    target_depth_m: float,
) -> tuple[pd.DataFrame, dict[str, float | int]]:
    from ieo.reports.monthly_at_depth import monthly_value_at_depth

    return monthly_value_at_depth(
        df,
        col_fecha=col_fecha,
        col_prof=col_prof,
        col_value=col_value,
        col_estacion=col_estacion,
        target_depth_m=target_depth_m,
    )


def _load_radial_viewer_frame(
    project_root: Path,
    radial_id: str,
    radial_label: str,
    *,
    cnv_tok: str,
    pipeline_run_select: str,
) -> tuple[
    pd.DataFrame | None,
    PipelineViewerLoadResult | None,
    dict,
    str,
    str | None,
    str | None,
    str | None,
    int,
    int,
    pd.Series,
]:
    """Carga Parquet de la corrida (`outputs/runs/`) si existe, filtrando por radial; si no, `.cnv`."""
    import time

    from ieo.catalog.canonical_station import apply_canonical_station_column
    from ieo.catalog.radials import filter_dataframe_to_radial
    from ieo.execution.data_paths import cnv_dir
    from ieo.pipelines.canonical_schema import resolve_depth_source_column

    _t_load = time.perf_counter()
    pipe: PipelineViewerLoadResult | None = None
    cnv_stats: dict = {}
    data_source = "cnv"
    df_c: pd.DataFrame | None = None
    col_temp: str | None = None
    col_sal: str | None = None
    col_prof: str | None = None
    n_anom_banner = 0
    n_clean_banner = 0
    _cnv_root = cnv_dir(project_root)

    run_root = resolve_run_root_for_ui(project_root, pipeline_run_select)
    if run_root is not None:
        cache_tok = f"{clean_parquet_cache_token(run_root)}:datefilt-v2"
        pipe = load_pipeline_viewer_data_for_ui(str(run_root.resolve()), cache_tok)

    if pipe is not None:
        df_c, n_other_radial = filter_dataframe_to_radial(
            pipe.df_clean, radial_id, cnv_root=_cnv_root
        )
        col_temp, col_sal, col_prof = pipe.col_temp, pipe.col_sal, pipe.col_prof
        data_source = "pipeline"
        n_anom_banner = len(pipe.df_anomalies)
        n_clean_banner = len(df_c)

        if df_c.empty:
            df_cnv, cnv_stats = _cached_radial_cnv_dataframe(
                str(project_root.resolve()),
                radial_id,
                cnv_tok,
            )
            if not df_cnv.empty:
                df_c = df_cnv
                data_source = "cnv"
                col_temp = next((c for c in df_c.columns if "temp" in str(c).lower()), "temperatura_c")
                col_sal = next(
                    (c for c in df_c.columns if "salin" in str(c).lower() or str(c).lower() == "sal"),
                    "salinidad_psu",
                )
                _depth_src = resolve_depth_source_column([str(c) for c in df_c.columns])
                col_prof = (
                    "profundidad_m" if "profundidad_m" in df_c.columns else (_depth_src or "profundidad_m")
                )
                n_anom_banner = 0
                n_clean_banner = len(df_c)
            elif n_other_radial > 0:
                st.warning(
                    f"No hay datos de **{radial_label}** en la última corrida del pipeline. "
                    f"Revisa que existan perfiles `.cnv` de esta radial en `data/cnv/`."
                )
    else:
        df_c, cnv_stats = _cached_radial_cnv_dataframe(
            str(project_root.resolve()),
            radial_id,
            cnv_tok,
        )
        col_temp = next((c for c in df_c.columns if "temp" in str(c).lower()), "temperatura_c")
        col_sal = next(
            (c for c in df_c.columns if "salin" in str(c).lower() or str(c).lower() == "sal"),
            "salinidad_psu",
        )
        _depth_src = resolve_depth_source_column([str(c) for c in df_c.columns])
        col_prof = "profundidad_m" if "profundidad_m" in df_c.columns else (_depth_src or "profundidad_m")
        n_anom_banner = 0
        n_clean_banner = len(df_c) if df_c is not None else 0

    _fc_banner = pd.Series(dtype="datetime64[ns]")
    if df_c is not None and not df_c.empty:
        df_c = apply_canonical_station_column(df_c, radial_id, overwrite=True)
        _fc_banner = df_c["fecha"].dropna()

    st.session_state["_viewer_load_ms"] = round((time.perf_counter() - _t_load) * 1000.0, 1)

    return (
        df_c,
        pipe,
        cnv_stats,
        data_source,
        col_temp,
        col_sal,
        col_prof,
        n_anom_banner,
        n_clean_banner,
        _fc_banner,
    )

def render_radiales_explorer() -> None:
    """Hub Radiales: localidad (mapa) → estación → series Marcos+ATAC."""

    _rc = _load_radial_contract_mod()
    _bootstrap_ieo_repo_path()
    from ieo.catalog.canonical_station import (
        canonical_station_options,
        station_display_name,
    )
    from ieo.catalog.radials import (
        RADIAL_ID_CUDILLERO,
        RADIAL_ID_GIJON,
        RADIAL_STATION_CODES,
    )

    st.session_state.setdefault("radial_id", RADIAL_ID_GIJON)
    if "estacion_seleccionada_csv" not in st.session_state:
        st.session_state["estacion_seleccionada_csv"] = 1

    # Sufijo de versión: invalida @st.cache_data tras cambios en filtro de fechas (p. ej. excluir 2080).
    cnv_tok = f"{_cnv_index_cache_token(PROJECT_ROOT)}:datefilt-v2"
    geo = _cached_radial_geo_index(
        str(PROJECT_ROOT.resolve()),
        cnv_tok,
    )
    cities: list[dict] = geo.get("cities", [])
    stations_by_radial: dict[str, list] = geo.get("stations_by_radial", {})

    from viewer_presentation import (
        render_ews_hero,
    )

    render_ews_hero()
    if not cities:
        has_runs = (
            resolve_run_root_for_ui(
                PROJECT_ROOT, st.session_state.get("pipeline_run_select", LATEST_SENTINEL)
            )
            is not None
        )
        if has_runs:
            st.info(
                "No hay perfiles `.cnv` en `data/raw/` ni en `data/cnv/`; "
                "se muestran los resultados del último run en `outputs/runs/`."
            )
            return
        st.warning("No hay radiales con coordenadas en `data/raw/` ni `data/cnv/`. Coloca ficheros `.cnv` y recarga.")
        st.stop()

    st.session_state["radial_id"] = RADIAL_ID_GIJON

    city_labels = {c["radial_id"]: str(c["label"]) for c in cities}
    radial_id = RADIAL_ID_GIJON
    if radial_id not in city_labels:
        st.info("No hay datos de **Gijón** en el índice geográfico.")
        st.stop()

    radial_label = city_labels[radial_id]
    _cnv_root = _resolve_viewer_cnv_dir(PROJECT_ROOT)

    # Carga de datos antes de mapas Plotly: evita esperar tras un clic en círculos del mapa.
    (
        df_c,
        pipe,
        cnv_stats,
        data_source,
        col_temp,
        col_sal,
        col_prof,
        n_anom_banner,
        n_clean_banner,
        _fc_banner,
    ) = _load_radial_viewer_frame(
        PROJECT_ROOT,
        radial_id,
        radial_label,
        cnv_tok=cnv_tok,
        pipeline_run_select=st.session_state.get("pipeline_run_select", LATEST_SENTINEL),
    )

    _station_codes_label = " · ".join(RADIAL_STATION_CODES.get(radial_id, ()))
    _show_provenance_banner = data_source == "pipeline" and pipe is not None
    if _show_provenance_banner:
        _render_pipeline_provenance_banner(
            n_clean=n_clean_banner,
            n_anom=n_anom_banner,
            fecha_min=str(_fc_banner.min().date()) if len(_fc_banner) else "—",
            fecha_max=str(_fc_banner.max().date()) if len(_fc_banner) else "—",
            radial_label=radial_label,
            station_codes=_station_codes_label,
        )


    st.markdown(
        "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
        "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;margin:12px 0 8px;'>"
        "1 · Mapa Cantábrico</p>",
        unsafe_allow_html=True,
    )

    from ieo.reports.figures_radiales import build_cantabrico_radials_overview_map
    fig_overview = build_cantabrico_radials_overview_map(
        cities,
        selected_radial_id=radial_id,
        interactive_radial_id=radial_id,
    )
    st.caption(
        f"Radial **{radial_label}**. Elige la estación con los botones de arriba; "
        "el mapa es solo contexto geográfico."
    )
    st.plotly_chart(
        fig_overview,
        use_container_width=True,
        key="radial_overview_map",
        config={"displayModeBar": False},
    )

    if df_c is None or df_c.empty:
        n_on_disk = cnv_stats.get("n_radial_clasificados")
        if n_on_disk is None and _cnv_root.is_dir():
            from ieo.io_handlers.cnv_radial import filter_paths_by_radial

            _all = sorted(_cnv_root.rglob("*.cnv"))
            _paths, _, _ = filter_paths_by_radial(_all, radial_id, cnv_root=_cnv_root)
            n_on_disk = len(_paths)
        st.error(
            f"No hay perfiles CTD para **{radial_label}**. "
            f"En disco: **{n_on_disk if n_on_disk is not None else '—'}** ficheros `.cnv` clasificados."
        )
        st.stop()

    _th_dates = _rc.default_thresholds_from_env()
    df_c, _n_drop_bad_dates = _rc.filter_sampling_dates_pandas(df_c, col_fecha="fecha", thresholds=_th_dates)
    if _n_drop_bad_dates > 0:
        st.warning(
            f"Se excluyeron **{_n_drop_bad_dates:,}** filas con fecha fuera del rango "
            f"**{_th_dates.sampling_year_min}–{_th_dates.sampling_year_max}** "
            "(p. ej. metadatos erróneos tipo año 2080)."
        )
    if df_c.empty:
        st.error("Tras filtrar fechas inválidas no quedan datos para esta radial.")
        st.stop()

    if "estacion" not in df_c.columns:
        st.error(
            f"El conjunto de datos para **{radial_label}** no incluye la columna `estacion`. "
            f"Columnas disponibles: {list(df_c.columns)}. Revisa la ingesta o el Parquet de la corrida."
        )
        st.stop()

    md_method = ""
    stations_geo = list(stations_by_radial.get(radial_id, []))
    if radial_id == RADIAL_ID_CUDILLERO:
        md_method = _cached_cudillero_methodology_text()
        md_stations = parse_radial_station_coords_from_methodology(md_method)
        if md_stations:
            stations_geo = md_stations

    _est_vals = sorted(df_c["estacion"].dropna().unique().astype(int).tolist())
    if _est_vals and radial_id == RADIAL_ID_CUDILLERO and not all(e in (1, 2, 3) for e in _est_vals):
        st.info(
            "Estaciones SeaBird (`** Station:`): "
            f"{_est_vals[:10]}{'…' if len(_est_vals) > 10 else ''}."
        )

    _fc = df_c["fecha"].dropna()
    _fecha_min_y = str(_fc.min().year) if len(_fc) else "—"
    _fecha_max_y = str(_fc.max().year) if len(_fc) else "—"
    _ultima_campana = _fc.max().strftime("%d/%m/%Y") if len(_fc) else "—"

    st.markdown(
        "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
        "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;margin:16px 0 8px;'>"
        f"2 · {radial_label} · 3 · Estación y series</p>",
        unsafe_allow_html=True,
    )
    st.markdown(
        f"""
<div style="background:linear-gradient(135deg,#0E1626 0%,#080D16 100%);
border:1px solid rgba(255,255,255,0.07);border-radius:12px;padding:22px 28px 18px;margin-bottom:16px;">
  <h2 style="font-family:'Plus Jakarta Sans',sans-serif;font-size:1.35rem;font-weight:800;
color:#E2EAF4;margin:0 0 8px;">{radial_label}</h2>
  <div style="display:flex;gap:8px;flex-wrap:wrap;">
    <span style="padding:4px 12px;border-radius:9999px;background:rgba(255,255,255,0.05);
border:1px solid rgba(255,255,255,0.1);font-size:0.72rem;color:#A8BBCF;
font-family:'JetBrains Mono',monospace;">Cobertura <strong style="color:#E2EAF4;">{_fecha_min_y}–{_fecha_max_y}</strong></span>
    <span style="padding:4px 12px;border-radius:9999px;background:rgba(255,255,255,0.05);
border:1px solid rgba(255,255,255,0.1);font-size:0.72rem;color:#A8BBCF;
font-family:'JetBrains Mono',monospace;">Última <strong style="color:#E2EAF4;">{_ultima_campana}</strong></span>
    <span style="padding:4px 12px;border-radius:9999px;background:rgba(255,255,255,0.05);
border:1px solid rgba(255,255,255,0.1);font-size:0.72rem;color:#A8BBCF;
font-family:'JetBrains Mono',monospace;">Fuente <strong style="color:#E2EAF4;">{data_source}</strong></span>
  </div>
</div>
""",
        unsafe_allow_html=True,
    )


    depth_m = 5.0

    ids_map = [int(s["estacion"]) for s in stations_geo] if stations_geo else []
    opts = canonical_station_options(df_c, radial_id)
    if ids_map:
        opts = sorted(set(opts) & set(ids_map)) or opts
    if not opts:
        st.warning("No hay estaciones con datos en esta radial.")
        st.stop()
    st.session_state.setdefault("station_tab_temp", opts[0])
    st.session_state.setdefault("station_tab_sal", opts[0])
    name_by_id = {int(s["estacion"]): str(s["nombre"]) for s in stations_geo}
    for e in opts:
        name_by_id[int(e)] = station_display_name(radial_id, int(e))

    _map_key = f"radial_transect_map_{radial_id}"

    def _axis_label_for_value_column(col: str) -> str:
        c = str(col).lower()
        if "temp" in c or c in ("temperatura", "temperatura_c"):
            return "T (°C)"
        if "salin" in c or c in ("sal", "salinidad_psu"):
            return "S (PSU)"
        if "fluor" in c or "cdom" in c or "afl" in c:
            return str(col)
        if "clor" in c:
            return str(col)
        if "par" in c:
            return str(col)
        if "ox" in c or "o2" in c or "o_100" in c:
            return str(col)
        if "turb" in c:
            return str(col)
        if "dens" in c or "density" in c:
            return str(col)
        if "cstar" in c or "at0" in c or "tr0" in c:
            return str(col)
        return str(col)

    def _render_series_and_atac(
        *,
        df_gijon: pd.DataFrame | None,
        source_label: str,
        col_prof: str | None = None,
        col_temp: str | None = None,
        col_value: str | None = None,
        target_depth_m: float = 5.0,
        col_estacion: str = "estacion",
        col_fecha: str = "fecha",
        fixed_station: int,
        widget_key_suffix: str = "",
    ) -> None:
        if df_gijon is None or df_gijon.empty:
            st.warning(
                "No hay datos listos para graficar: revisa que exista una **corrida del pipeline** con Parquet "
                "válido para Cudillero o que los `.cnv` tengan las columnas esperadas."
            )
            return

        # Resolver columnas en CSV legacy si no se pasan explícitas
        if col_prof is None:
            col_prof = next((str(c) for c in df_gijon.columns if "prof" in str(c).lower()), None)
        if col_temp is None:
            col_temp = next((str(c) for c in df_gijon.columns if "temp" in str(c).lower()), None)

        col_value_resolved = col_value if col_value is not None else col_temp

        # Comprobaciones mínimas
        if col_estacion not in df_gijon.columns or col_fecha not in df_gijon.columns:
            st.warning(f"[{source_label}] Faltan columnas requeridas: `{col_estacion}` y/o `{col_fecha}`.")
            return
        if col_prof is None or col_value_resolved is None or str(col_value_resolved) not in df_gijon.columns:
            st.warning(
                f"[{source_label}] No se encuentran columnas de profundidad/valor en: {list(df_gijon.columns)}"
            )
            return

        df_monthly, diag_interp = _monthly_value_at_depth(
            df_gijon,
            col_fecha=col_fecha,
            col_prof=col_prof,
            col_value=str(col_value_resolved),
            col_estacion=col_estacion,
            target_depth_m=float(target_depth_m),
        )
        if df_monthly.empty:
            st.warning(
                f"[{source_label}] No hay datos suficientes para la serie mensual a **{target_depth_m:g} m** "
                f"(`{col_value_resolved}`)."
            )
            return

        # --- Alertas metrológicas de Nivel 2 desde `temporal_audit.json` (sin bloquear gráficas a 5 m) ---
        selected = int(fixed_station)
        vk = _rc.infer_variable_kind(str(col_value_resolved))
        violations: list = (
            _load_temporal_audit_violations(
                pipe,
                radial_id=radial_id,
                station_id=selected,
                rc_mod=_rc,
            )
            if vk == "temperature"
            else []
        )
        df_station = df_monthly[df_monthly[col_estacion] == int(selected)].copy()
        df_station["fecha"] = pd.to_datetime(df_station["fecha"], errors="coerce")
        df_station["valor_prof"] = pd.to_numeric(df_station["valor_prof"], errors="coerce")
        df_station = df_station.dropna(subset=["fecha", "valor_prof"]).sort_values("fecha")
        if df_station.empty:
            st.warning(f"[{source_label}] No hay serie mensual válida para esta estación.")
            return

        n_obs_months = float(df_station["fecha"].dt.to_period("M").nunique())

        if n_obs_months < 2:
            st.info(
                f"No se calcula **Marcos+ATAC** porque hay pocos meses observados (n={int(n_obs_months)}). "
                "Añade campañas en meses distintos para activar el ajuste."
            )
            return

        var_lbl, var_unt = _var_meta(str(col_value_resolved))
        depth_lbl = int(target_depth_m) if float(target_depth_m).is_integer() else target_depth_m
        _est_name = name_by_id.get(int(selected), f"Estación {int(selected)}")
        st.subheader(f"{_est_name}")
        try:
            import importlib

            from ieo.analysis import atac_monthly_report as _atac_mod
            importlib.reload(_atac_mod)
            build_atac_monthly_figure = _atac_mod.build_atac_monthly_figure

            monthly_for_atac = df_station[["fecha", "valor_prof"]].rename(columns={"valor_prof": "temp_5m"})
            res = build_atac_monthly_figure(
                project_root=PROJECT_ROOT,
                monthly_5m=monthly_for_atac,
                station_label=_est_name,
                holdout_months=1,
                var_label=var_lbl,
                var_units=var_unt,
                depth_m=int(target_depth_m),
            )
        except Exception as exc:
            st.warning(
                f"No se pudo generar la figura Marcos+ATAC para **{var_lbl}**. "
                f"Motivo: `{type(exc).__name__}: {exc}`\n\n"
                f"Meses observados: **{int(n_obs_months)}**; rango: **{df_station['fecha'].min().date()} → {df_station['fecha'].max().date()}**."
            )
            return

        # ── Tarjetones de calidad de datos (encima de la gráfica) ──────────────
        _n_casts = diag_interp["n_casts"]
        _n_valid = diag_interp["n_casts_con_valor"]
        _pct_prof = round(100 * _n_valid / max(_n_casts, 1))

        # Cobertura mensual: meses observados vs meses en el calendario de la serie
        _fecha_min_st = df_station["fecha"].min()
        _fecha_max_st = df_station["fecha"].max()
        _total_months = int(
            (_fecha_max_st.year - _fecha_min_st.year) * 12
            + (_fecha_max_st.month - _fecha_min_st.month)
            + 1
        )
        _pct_months = round(100 * int(n_obs_months) / max(_total_months, 1))

        def _card_accent(pct: int) -> str:
            if pct >= 75:
                return "#10b981"  # verde
            if pct >= 45:
                return "#f59e0b"  # ámbar
            return "#ef4444"     # rojo

        _gap_label = res.gap_summary if res.gap_summary else "Sin huecos significativos."
        _gap_accent = "#10b981" if not res.gap_summary else "#f59e0b"
        _ultima = df_station["fecha"].max().strftime("%b %Y")

        def _metric_simple(stat: str, label: str) -> str:
            return (
                f"<div style='display:flex;align-items:baseline;gap:8px;'>"
                f"<span style='font-family:\"JetBrains Mono\",monospace;font-size:1rem;font-weight:700;color:#E2EAF4;'>{stat}</span>"
                f"<span style='font-size:0.75rem;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#A8BBCF;'>{label}</span>"
                f"</div>"
            )

        _quality_cards = (
            _metric_simple(f"{_pct_months}\u202f%", "Cobertura mensual")
            + _metric_simple(f"{_pct_prof}\u202f%", f"Perfiles válidos a {depth_lbl} m")
            + _metric_simple(_ultima, "Última campaña")
            + _metric_simple(str(len([s for s in res.gap_summary.split(";") if s.strip()])) if res.gap_summary else "0", "Períodos sin dato")
        )
        st.markdown(
            "<div style='display:flex;flex-wrap:wrap;gap:24px;margin-bottom:12px;padding:8px 0;border-bottom:1px solid rgba(255,255,255,0.05);'>"
            + _quality_cards
            + "</div>",
            unsafe_allow_html=True,
        )

        st.plotly_chart(res.fig, use_container_width=True)

        if violations:
            from viewer_presentation import render_alert_stream

            _crit_s = getattr(_rc.ViolationSeverity, "CRITICAL", _rc.ViolationSeverity.ERROR)
            _alert_lines = [
                (
                    "error" if v.severity in (_rc.ViolationSeverity.ERROR, _crit_s) else "warning",
                    _rc.format_contract_warning_postchart(v),
                )
                for v in violations
            ]
            render_alert_stream(extra_lines=_alert_lines)

        # Hitos del investigador + tarjetones de calidad del pipeline
        _render_investigator_highlights(
            res,
            var_unt,
            pipe_viewer=pipe,
            station_id=selected,
            radial_id=radial_id,
            violations=violations,
        )

        # Acordeón FAQ
        _pairs = [s.split("|||", 1) for s in res.footer_md.split("\n\n---\n\n") if "|||" in s]
        _qa_style = (
            "<style>"
            "details.ieo-qa{"
            "  border:1px solid rgba(255,255,255,0.07);"
            "  border-radius:8px;"
            "  margin-bottom:5px;"
            "  background:#0E1626;"
            "  overflow:hidden;"
            "}"
            "details.ieo-qa[open]{"
            "  border-left:3px solid #00BFFF;"
            "  border-radius:0 8px 8px 0;"
            "}"
            "details.ieo-qa summary{"
            "  cursor:pointer;"
            "  padding:9px 12px;"
            "  font-size:0.76rem;"
            "  font-weight:600;"
            "  color:#A8BBCF;"
            "  list-style:none;"
            "  display:flex;"
            "  justify-content:space-between;"
            "  align-items:center;"
            "  user-select:none;"
            "}"
            "details.ieo-qa[open] summary{color:#E2EAF4;}"
            "details.ieo-qa summary::-webkit-details-marker{display:none;}"
            ".ieo-qa-chevron{font-size:0.7rem;color:#5B7FA3;transition:transform 0.15s;}"
            "details.ieo-qa[open] .ieo-qa-chevron{transform:rotate(180deg);color:#00BFFF;}"
            ".ieo-qa-body{"
            "  padding:2px 12px 10px;"
            "  font-size:0.73rem;"
            "  color:#A8BBCF;"
            "  line-height:1.65;"
            "}"
            "</style>"
        )
        # Los avisos del contrato se muestran en el tarjetón desplegable "Calidad del pipeline".

        if _pairs:
            _items = "".join(
                f"<details class='ieo-qa'>"
                f"<summary>{q.strip()}<span class='ieo-qa-chevron'>▾</span></summary>"
                f"<div class='ieo-qa-body'>{a.strip()}</div>"
                f"</details>"
                for q, a in _pairs
            )
            st.markdown(
                _qa_style
                + "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
                "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;"
                "margin:16px 0 8px;'>"
                "Preguntas sobre esta gráfica</p>"
                + _items,
                unsafe_allow_html=True,
            )

    # ── Pestañas — primer elemento visual tras la cabecera ───────────────────
    st.markdown(
        "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
        "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;margin:20px 0 8px;'>"
        "Explorar datos</p>",
        unsafe_allow_html=True,
    )
    tab_temp, tab_sal = st.tabs(["Temperatura", "Salinidad"])

    def _station_buttons(tab_key: str) -> int:
        """Botones de estación (E1GI–E4GI); sin mapa Plotly para evitar reruns pesados."""
        current = int(st.session_state.get(tab_key, opts[0]))
        if current not in opts:
            current = opts[0]
            st.session_state[tab_key] = current
        btn_labels = [name_by_id.get(o, f"Estación {o}") for o in opts]
        pad = max(0, 4 - len(opts))
        bcols = st.columns(len(opts) + pad, gap="small")
        for i, (opt, lbl) in enumerate(zip(opts, btn_labels)):  # noqa: B905  # truncado tolerado: sin cobertura, no se verifica igualdad
            is_active = current == opt
            if bcols[i].button(
                lbl,
                key=f"btn_{tab_key}_{opt}",
                type="primary" if is_active else "secondary",
                use_container_width=True,
            ):
                st.session_state[tab_key] = opt
                current = opt
        return int(st.session_state[tab_key])

    def _depth_buttons(suffix: str) -> None:
        """Fila de profundidades: 5 m activa, resto deshabilitadas (próximamente)."""
        depth_opts = [5, 20, 50]
        pad = max(0, 7 - len(depth_opts))
        dcols = st.columns(len(depth_opts) + pad, gap="small")
        for i, d in enumerate(depth_opts):
            available = d == 5
            dcols[i].button(
                f"{d} m",
                key=f"btn_depth_{suffix}_{d}",
                type="primary" if available else "secondary",
                disabled=not available,
                help=None if available else "Próximamente disponible",
                use_container_width=True,
            )

    with tab_temp:
        sel_temp = _station_buttons("station_tab_temp")
        st.markdown(
            "<p style='font-size:0.63rem;font-family:\"JetBrains Mono\",monospace;"
            "text-transform:uppercase;letter-spacing:0.1em;color:#5B7FA3;margin:6px 0 2px 0;'>Profundidad</p>",
            unsafe_allow_html=True,
        )
        _depth_buttons("temp")
        st.markdown("<div style='margin-top:8px'></div>", unsafe_allow_html=True)
        _render_series_and_atac(
            df_gijon=df_c,
            source_label=data_source,
            col_prof=col_prof,
            col_temp=col_temp,
            col_value=col_temp,
            target_depth_m=depth_m,
            fixed_station=int(sel_temp),
        )

    with tab_sal:
        sel_sal = _station_buttons("station_tab_sal")
        st.markdown(
            "<p style='font-size:0.63rem;font-family:\"JetBrains Mono\",monospace;"
            "text-transform:uppercase;letter-spacing:0.1em;color:#5B7FA3;margin:6px 0 2px 0;'>Profundidad</p>",
            unsafe_allow_html=True,
        )
        _depth_buttons("sal")
        st.markdown("<div style='margin-top:8px'></div>", unsafe_allow_html=True)
        _render_series_and_atac(
            df_gijon=df_c,
            source_label=data_source,
            col_prof=col_prof,
            col_temp=col_temp,
            col_value=col_sal,
            target_depth_m=depth_m,
            fixed_station=int(sel_sal),
            widget_key_suffix="_sal",
        )

    # ── Transecto — mapa y contexto metodológico al final ────────────────────
    st.markdown("---")
    st.markdown(
        "<p style='font-size:0.65rem;font-family:\"JetBrains Mono\",monospace;font-weight:700;"
        "text-transform:uppercase;letter-spacing:0.18em;color:#00BFFF;margin:0 0 10px 0;'>"
        "Transecto · ubicación de las estaciones</p>",
        unsafe_allow_html=True,
    )
    col_map, col_txt = st.columns([1, 1], gap="large")

    with col_map:
        st.caption("Ubicación del transecto; la estación activa se elige con los botones de la sección anterior.")
        if not stations_geo:
            st.info(
                "Coordenadas no disponibles en las cabeceras `.cnv` ni en la metodología de la radial."
            )
        fig_map = build_radial_transect_map_figure(stations_geo)
        st.plotly_chart(
            fig_map,
            use_container_width=True,
            key=_map_key,
            config={"displayModeBar": False},
        )

    with col_txt:
        st.markdown("#### Metodología")
        st.caption("Perfiles CTD mensuales sobre la plataforma cantábrica, transecto perpendicular a la costa.")
        if md_method.strip():
            md_display = re.sub(r"<!--.*?-->", "", md_method, flags=re.DOTALL).strip()
            html_method = markdown.markdown(md_display, extensions=["extra", "sane_lists"])
        elif radial_id == RADIAL_ID_GIJON:
            html_method = (
                "<p><strong>Radial de Gijón</strong> (E1GI–E4GI): transecto desde la costa "
                "hacia el talud con estaciones fijas de muestreo mensual.</p>"
                "<p>Coordenadas de estaciones inferidas de las cabeceras de los perfiles `.cnv`.</p>"
            )
        else:
            html_method = (
                f"<p>Metodología de <strong>{radial_label}</strong> pendiente de documentar en "
                f"<code>docs/metodologia_radiales_{radial_id}.md</code>.</p>"
            )
        st.markdown(
            f"<div style='max-height:400px;overflow-y:auto;padding-right:8px;"
            f"font-size:0.86em;line-height:1.6;color:#A8BBCF;'>{html_method}</div>",
            unsafe_allow_html=True,
        )


def _render_iforest_v2_panel(run_root: Path | None) -> None:
    """Panel de solo lectura con las salidas de ``iforest_v2`` (si el run las tiene)."""
    if run_root is None:
        return
    summary = read_iforest_v2_summary(run_root)
    if not summary:
        return
    with st.expander("Isolation Forest v2 · Cudillero E2 (puntuación por lance)", expanded=False):
        st.caption(summary.get("escala_puntuacion", ""))
        part = summary.get("particion", {})
        st.write(
            f"Train: {part.get('campañas_train', '?')} campañas (hasta {str(part.get('train_hasta', '?'))[:10]}) · "
            f"Test: {part.get('campañas_test', '?')} campañas (desde {str(part.get('test_desde', '?'))[:10]})"
        )
        for variant in summary.get("variantes", ["4d"]):
            block = summary.get(variant, {})
            cortes = block.get("sensibilidad", {}).get("cortes", [])
            st.markdown(f"**Variante {variant.upper()}** · filas de test marcadas por corte")
            if cortes:
                st.dataframe(pd.DataFrame(cortes), hide_index=True, use_container_width=True)
            top = read_iforest_v2_top_casts(run_root, variant)
            if top is not None and not top.empty:
                st.markdown("Lances de test con peor puntuación (revisión experta)")
                st.dataframe(top, hide_index=True, use_container_width=True)


def main() -> None:
    # Una vez por sesión de navegador: diario legible de arranque (no en cada interacción).
    if "_public_run_journal_written" not in st.session_state:
        st.session_state["_public_run_journal_written"] = True
        try:
            _bootstrap_ieo_repo_path()
            from ieo.monitoring.session_audit import append_public_run_journal_entry

            append_public_run_journal_entry(PROJECT_ROOT, kind="streamlit_dashboard_boot")
        except Exception:
            pass

    from viewer_presentation import inject_presentation_css

    st.session_state.setdefault("pipeline_run_select", LATEST_SENTINEL)
    inject_presentation_css()
    render_radiales_explorer()
    _render_iforest_v2_panel(
        resolve_run_root_for_ui(PROJECT_ROOT, st.session_state.get("pipeline_run_select", LATEST_SENTINEL))
    )


if __name__ == "__main__":
    main()
