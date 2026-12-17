"""
Auditoría local en frío de ficheros Sea-Bird .cnv (solo lectura, sin dependencias externas).

Uso:
    python src/cnv_local.py data/raw
    python src/cnv_local.py data/raw --csv outputs/cnv_audit_inventory.csv
"""

from __future__ import annotations

import argparse
import csv
import itertools
import math
import re
import statistics
import unicodedata
from collections import Counter
from pathlib import Path

# --- Patrones de cabecera Sea-Bird ---
RE_NAME = re.compile(r"^#\s*name\s+\d+\s*=\s*(.+?)\s*:\s*", re.IGNORECASE)
RE_START_TIME = re.compile(
    r"^#\s*start_time\s*=\s*(\w+)\s+(\d+)\s+(\d{4})\s+(\d{1,2}):(\d{2}):(\d{2})",
    re.IGNORECASE,
)
RE_BAD_FLAG = re.compile(r"^#\s*bad_flag\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", re.IGNORECASE)
RE_INTERVAL = re.compile(r"^#\s*interval\s*=\s*(.+)$", re.IGNORECASE)
RE_BINSIZE = re.compile(r"^#\s*binavg_binsize\s*=\s*(.+)$", re.IGNORECASE)
RE_CRUISE = re.compile(r"^\*+\s*(?:Cruise|Campa[ñn]a)\s*:\s*(.*)$", re.IGNORECASE)
RE_STATION = re.compile(r"^\*+\s*(?:Station|Estaci[oó]n|N[uú]mero\s+de\s+estaci[oó]n)\s*:\s*(.*)$", re.IGNORECASE)
RE_LAT = re.compile(r"^\*{2,}\s*Latitud(?:e)?\s*:\s*(.*)$", re.IGNORECASE)
RE_LON = re.compile(r"^\*{2,}\s*Longitud(?:e)?\s*:\s*(.*)$", re.IGNORECASE)
RE_NMEA_LAT = re.compile(r"^\*\s*NMEA\s+Latitude\s*=\s*(.*)$", re.IGNORECASE)
RE_NMEA_LON = re.compile(r"^\*\s*NMEA\s+Longitude\s*=\s*(.*)$", re.IGNORECASE)

# --- Patrones de nombre de fichero por eras ---
_MON = r"ene|feb|mar|abr|apr|may|jun|jul|ago|aug|sep|oct|nov|dic|dec"
RE_ERA_2018 = re.compile(
    r"^r(?:ad)?can(?P<yyyy>\d{4})(?P<mm>\d{2})(?P<dd>\d{2})?st(?P<rad>[a-z])(?P<st>\d+)cast?(?P<cast>\d+)",
    re.IGNORECASE,
)
RE_ERA_2013 = re.compile(
    rf"^(?P<rad>[cgsv])(?P<mon>{_MON})(?P<st>\d)(?P<yy>\d{{2}})",
    re.IGNORECASE,
)
RE_ERA_2004_STD = re.compile(
    rf"^(?P<mon>{_MON})(?P<yy>\d{{2}})e(?P<st>\d+)",
    re.IGNORECASE,
)
RE_ERA_2004_INV = re.compile(
    rf"^e(?P<st>\d+)(?P<mon>{_MON})(?P<yy>\d{{2}})",
    re.IGNORECASE,
)
RE_ST_FOLDER = re.compile(r"st[\.\s_]?(\d+)", re.IGNORECASE)

TEMP_COLS = {"t090c", "t190c", "t068c", "t068", "tv290c", "ts068", "temp", "temperature", "temperatura_c"}
SAL_COLS = {"sal00", "sal11", "sal", "salinity", "salinidad_psu"}
COND_COLS = {"c0s/m", "c1s/m", "c0ms/cm", "c1ms/cm", "cond0s/m"}
PRES_COLS = {"prdm", "prsm", "prm", "pr", "press", "pressure", "pressure_dbar", "prse"}
DEPTH_COLS = {"depsm", "deps", "dep_sm", "depth", "dep", "profundidad_m"}

MONTH_MAP = {
    "jan": 1, "ene": 1, "feb": 2, "mar": 3, "apr": 4, "abr": 4,
    "may": 5, "jun": 6, "jul": 7, "aug": 8, "ago": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12, "dic": 12,
}


def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.lower().split())


def parse_coord(raw: str, is_lon: bool) -> float | None:
    s = raw.strip().upper().replace(",", ".")
    if not s:
        return None
    neg = ("-" in s) or (("W" in s or "O" in s) if is_lon else ("S" in s))
    cleaned = re.sub(r"[^0-9.\s]", " ", s)
    parts = cleaned.split()
    try:
        nums = [float(p) for p in parts[:3]]
    except ValueError:
        return None
    if not nums:
        return None
    deg = abs(nums[0])
    if len(nums) > 1:
        deg += nums[1] / 60.0
    if len(nums) > 2:
        deg += nums[2] / 3600.0
    return -deg if neg else deg


def classify_filename(stem: str) -> dict[str, str | int | None]:
    m = RE_ERA_2018.match(stem)
    if m:
        return {
            "era": "2018+_rcan",
            "rad_fn": m.group("rad").lower(),
            "st_fn": int(m.group("st")),
            "year_fn": int(m.group("yyyy")),
            "ym_fn": f"{m.group('yyyy')}-{m.group('mm')}",
        }
    m = RE_ERA_2013.match(stem)
    if m:
        yy = int(m.group("yy"))
        yyyy = 1900 + yy if yy >= 80 else 2000 + yy
        mm = MONTH_MAP.get(m.group("mon").lower()[:3], 0)
        return {
            "era": "2013-2017_prefijo",
            "rad_fn": m.group("rad").lower(),
            "st_fn": int(m.group("st")),
            "year_fn": yyyy,
            "ym_fn": f"{yyyy:04d}-{mm:02d}" if mm else None,
        }
    for era, pat in (("2004-2012_std", RE_ERA_2004_STD), ("2004-2012_inv", RE_ERA_2004_INV)):
        m = pat.match(stem)
        if m:
            yy = int(m.group("yy"))
            yyyy = 1900 + yy if yy >= 80 else 2000 + yy
            mm = MONTH_MAP.get(m.group("mon").lower()[:3], 0)
            return {
                "era": era,
                "rad_fn": None,
                "st_fn": int(m.group("st")),
                "year_fn": yyyy,
                "ym_fn": f"{yyyy:04d}-{mm:02d}" if mm else None,
            }
    return {"era": "otro/pre2004", "rad_fn": None, "st_fn": None, "year_fn": None, "ym_fn": None}


def audit_file(path: Path, root: Path) -> dict[str, object]:
    rel = path.relative_to(root).as_posix()
    fn_info = classify_filename(path.stem)
    rec: dict[str, object] = {
        "rel_path": rel,
        "ext": path.suffix,
        "size_bytes": path.stat().st_size,
        "era": fn_info["era"],
        "has_end": False,
        "cruise": "",
        "station_hdr": "",
        "station_num": None,
        "start_time_year": None,
        "start_time_ym": None,
        "lat": None,
        "lon": None,
        "temp_col": None,
        "has_sal": False,
        "has_cond": False,
        "pres_col": None,
        "interval_hdr": None,
        "bad_flag_hdr": None,
        "n_rows": 0,
        "max_p_dbar": None,
        "downcast_step_dbar": None,
        "has_upcast": False,
        "n_bad_flag_hits": 0,
        "is_cudillero_cand": False,
        "is_e2_cand": False,
        "e2_geo_ok": None,
        "e2_depth_ok": None,
    }

    if rec["size_bytes"] == 0:
        return rec

    cols: list[str] = []
    lat_raw = lon_raw = nmea_lat = nmea_lon = ""
    bad_flag: float | None = None
    data_start = -1

    lines = path.read_text(encoding="latin-1", errors="replace").splitlines()
    for i, line in enumerate(lines):
        st = line.strip()
        if st.upper() == "*END*":
            rec["has_end"] = True
            data_start = i + 1
            break
        if m := RE_NAME.match(st):
            cols.append(m.group(1).strip().lower())
        elif m := RE_START_TIME.match(st):
            mm = MONTH_MAP.get(m.group(1).lower()[:3])
            yy = int(m.group(3))
            rec["start_time_year"] = yy
            if mm:
                rec["start_time_ym"] = f"{yy:04d}-{mm:02d}"
        elif m := RE_BAD_FLAG.match(st):
            bad_flag = float(m.group(1))
            rec["bad_flag_hdr"] = m.group(1)
        elif m := RE_INTERVAL.match(st):
            rec["interval_hdr"] = m.group(1).strip()
        elif (m := RE_BINSIZE.match(st)) and rec["interval_hdr"] is None:
            rec["interval_hdr"] = f"binsize:{m.group(1).strip()}"
        elif m := RE_CRUISE.match(st):
            rec["cruise"] = m.group(1).strip()
        elif m := RE_STATION.match(st):
            rec["station_hdr"] = m.group(1).strip()
        elif m := RE_LAT.match(st):
            lat_raw = m.group(1).strip()
        elif m := RE_LON.match(st):
            lon_raw = m.group(1).strip()
        elif m := RE_NMEA_LAT.match(st):
            nmea_lat = m.group(1).strip()
        elif m := RE_NMEA_LON.match(st):
            nmea_lon = m.group(1).strip()

    lat = parse_coord(lat_raw or nmea_lat, is_lon=False)
    lon = parse_coord(lon_raw or nmea_lon, is_lon=True)
    rec["lat"] = round(lat, 4) if lat is not None else None
    rec["lon"] = round(lon, 4) if lon is not None else None

    col_set = set(cols)
    rec["temp_col"] = next((c for c in cols if c in TEMP_COLS), None)
    rec["has_sal"] = bool(col_set & SAL_COLS)
    rec["has_cond"] = bool(col_set & COND_COLS)
    p_col = next((c for c in cols if c in PRES_COLS), None) or next((c for c in cols if c in DEPTH_COLS), None)
    rec["pres_col"] = p_col

    # Estación (cabecera -> nombre -> carpeta)
    st_num = None
    if rec["station_hdr"]:
        m_num = re.search(r"(\d+)", str(rec["station_hdr"]))
        if m_num:
            st_num = int(m_num.group(1))
    if st_num is None and fn_info["st_fn"] is not None:
        st_num = int(fn_info["st_fn"])
    if st_num is None:
        m_fld = RE_ST_FOLDER.search(path.parent.name)
        if m_fld:
            st_num = int(m_fld.group(1))
    rec["station_num"] = st_num

    # Candidato a Cudillero (geo, cruise, station C*, nombre)
    cruise_n = norm_text(str(rec["cruise"]))
    st_hdr_u = str(rec["station_hdr"]).strip().upper()
    is_cudi = (
        (lon is not None and -7.5 < lon <= -6.0 and lat is not None and 43.2 <= lat <= 44.5)
        or any(k in cruise_n for k in ("cudi", "cuideiru"))
        or (st_hdr_u.startswith("C") and not st_hdr_u.startswith("CO"))
        or fn_info["rad_fn"] == "c"
    )
    rec["is_cudillero_cand"] = is_cudi
    rec["is_e2_cand"] = is_cudi and (st_num == 2)

    # Lectura rápida del bloque de datos
    if data_start >= 0 and cols:
        p_idx = cols.index(p_col) if p_col in cols else None
        p_vals: list[float] = []
        n_rows = 0
        bad_hits = 0
        for raw in lines[data_start:]:
            s = raw.strip()
            if not s or s.startswith("*"):
                continue
            try:
                vals = [float(x) for x in s.split()]
            except ValueError:
                continue
            n_rows += 1
            if bad_flag is not None and any(math.isclose(v, bad_flag, rel_tol=1e-3, abs_tol=0.0) for v in vals):
                bad_hits += 1
            if p_idx is not None and p_idx < len(vals):
                pv = vals[p_idx]
                if bad_flag is None or not math.isclose(pv, bad_flag, rel_tol=1e-3, abs_tol=0.0):
                    p_vals.append(pv)

        rec["n_rows"] = n_rows
        rec["n_bad_flag_hits"] = bad_hits
        if p_vals:
            max_p = max(p_vals)
            idx_max = p_vals.index(max_p)
            rec["max_p_dbar"] = round(max_p, 2)
            rec["has_upcast"] = (len(p_vals) - 1 - idx_max >= 3) and (p_vals[-1] < max_p - 2.0)
            down = p_vals[: idx_max + 1]
            dps = [round(b - a, 3) for a, b in itertools.pairwise(down) if b > a]
            if dps:
                rec["downcast_step_dbar"] = round(statistics.median(dps), 2)

    # Validación física cruzada para Cudillero E2 (~43.70 N, -6.15 W, 80-160 dbar)
    if rec["is_e2_cand"]:
        if lat is not None and lon is not None:
            rec["e2_geo_ok"] = (43.60 <= lat <= 43.80) and (-6.28 <= lon <= -6.02)
        if rec["max_p_dbar"] is not None:
            rec["e2_depth_ok"] = 70.0 <= float(rec["max_p_dbar"]) <= 170.0

    return rec


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cnv_dir", type=Path, help="Carpeta raíz con ficheros .cnv")
    ap.add_argument("--csv", type=Path, default=None, help="Ruta opcional para guardar inventario CSV")
    args = ap.parse_args()

    root = args.cnv_dir.resolve()
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".cnv")
    records = [audit_file(p, root) for p in files]

    print(f"=== AUDITORÍA CNV LOCAL ({root}) ===")
    print(f"Total ficheros (.cnv/.CNV): {len(records)} | Extensiones: {dict(Counter(r['ext'] for r in records))}")
    print(f"Por era (nombre)          : {dict(Counter(r['era'] for r in records))}")
    print(f"Vacíos / Sin *END*        : {sum(r['size_bytes'] == 0 for r in records)} / {sum(not r['has_end'] for r in records)}")

    e2 = [r for r in records if r["is_e2_cand"]]
    e2_2018 = [r for r in e2 if (r["start_time_year"] or 0) >= 2018 or r["era"] == "2018+_rcan"]
    e2_04_17 = [r for r in e2 if 2004 <= (r["start_time_year"] or 0) <= 2017]
    e2_pre04 = [r for r in e2 if (r["start_time_year"] or 9999) < 2004]

    print(f"\n--- Candidatos CUDILLERO ESTACIÓN 2: {len(e2)} ---")
    print(f"  2018+: {len(e2_2018)} | 2004-2017: {len(e2_04_17)} | <2004: {len(e2_pre04)} | Sin año: {sum(r['start_time_year'] is None for r in e2)}")
    print(f"  Paso vertical downcast (dbar): {dict(Counter(r['downcast_step_dbar'] for r in e2))}")
    print(f"  Canal temperatura            : {dict(Counter(r['temp_col'] for r in e2))}")
    print(f"  Canal presión/prof           : {dict(Counter(r['pres_col'] for r in e2))}")
    print(f"  Con upcast / Con bad_flag    : {sum(bool(r['has_upcast']) for r in e2)} / {sum((r['n_bad_flag_hits'] or 0) > 0 for r in e2)}")
    print(f"  Sin salinidad (pero sí cond) : {sum(not r['has_sal'] for r in e2)} ({sum((not r['has_sal']) and bool(r['has_cond']) for r in e2)})")
    print(f"  Sin lat/lon / Geo sospechosa : {sum(r['lat'] is None for r in e2)} / {sum(r['e2_geo_ok'] is False for r in e2)}")
    print(f"  Profundidad fuera 70-170 dbar: {sum(r['e2_depth_ok'] is False for r in e2)}")

    ym_counts = Counter(r["start_time_ym"] for r in e2 if r["start_time_ym"])
    dups = {ym: n for ym, n in ym_counts.items() if n > 1}
    print(f"  Meses con >1 lance (posibles duplicados): {len(dups)} (total lances extra: {sum(dups.values()) - len(dups)})")

    suspects = [
        r for r in e2
        if r["e2_geo_ok"] is False or r["e2_depth_ok"] is False or r["temp_col"] is None or r["pres_col"] is None
    ]
    if suspects:
        print(f"\n--- Muestra de E2 sospechosos ({len(suspects)} total, máx. 15) ---")
        for r in suspects[:15]:
            print(
                f"  · {r['rel_path']} | st={r['station_hdr']!r} | lat/lon=({r['lat']},{r['lon']}) "
                f"| maxP={r['max_p_dbar']} | step={r['downcast_step_dbar']} | T={r['temp_col']} | P={r['pres_col']}"
            )

    unmatched = [r for r in records if r["era"] == "otro/pre2004"]
    if unmatched:
        print(f"\n--- Muestra de nombres no reconocidos ({len(unmatched)} total, máx. 15) ---")
        for r in unmatched[:15]:
            print(f"  · {r['rel_path']} | cruise={r['cruise']!r} | st={r['station_hdr']!r} | year={r['start_time_year']}")

    if args.csv and records:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(records[0].keys()))
            w.writeheader()
            w.writerows(records)
        print(f"\nInventario guardado en: {args.csv}")


if __name__ == "__main__":
    main()
