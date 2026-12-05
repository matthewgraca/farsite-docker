#!/usr/bin/env python3
"""orchestrate - chain the tools/ data-prep scripts, WindNinja, and runfarsite
from a single TOML config file.

Runs the full FARSITE data pipeline behind one human-editable config
(see config.example.toml): ingest a LANDFIRE landscape (ingest_landscape),
resolve the ignition (calfire_ignition), generate + run a WindNinja CLI config
(mesh = the LCP grid, native write_farsite_atm output), ingest HRRR weather
(hrrr_to_wxs), then assemble the FARSITE inputs file + command file and invoke
runfarsite.

Execution order is sequential and every stage is individually resumable via its
enable=false + input-override fields after a partial or network failure.

CLI:
    python tools/orchestrate.py --config config.example.toml [--dry-run]

--dry-run prints every planned subprocess argv and the full text of every file
that would be written (WindNinja cfg, FARSITE inputs, command file) and touches
nothing on disk. Config errors exit 2 (via die()); success exits 0.
"""

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

# A stray PROJ_LIB/PROJ_DATA (e.g. a native-tool variable pointing at the
# repo's older bundled proj.db, which is still set in some recipe terminals)
# makes the conda pyproj return (inf, inf) / no finite result for valid WGS84
# coordinates. pyproj falls back to its own installed data dir when these are
# unset, and the native children get exactly the data they need via
# _native_env() below, so neutralize the pair for this Python process
# regardless of the shell.
for _proj_k in ("PROJ_LIB", "PROJ_DATA"):
    os.environ.pop(_proj_k, None)

from hrrr_to_wxs import die, parse_utc, resolve_timezone
from runroot_to_atm import scan_frames, verify_atm

TOOL_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOL_DIR.parent


def _native_env(*, proj=True):
    """os.environ + the native child's data variables.

    The Python stages deliberately neutralize PROJ_LIB/PROJ_DATA in-process
    (a stray value pointing at the repo's older proj.db breaks conda pyproj
    transforms into (inf, inf)). Compute the native vars from the repo layout
    so the pipeline is independent of terminal state.

    ``proj=True`` restores the repo's bundled proj.db for runfarsite's
    3.11-era DLL stack. ``proj=False`` removes PROJ_LIB/PROJ_DATA entirely:
    WindNinja 4.0 is self-contained and locates its own layout-6 database
    relative to the exe, and an inherited repo path would shadow it
    (``PROJ_DATA`` outranks WindNinja's own ``CPLSetConfigOption``).
    """
    env = dict(os.environ)
    share = REPO_ROOT / "FireBehaviorModels" / "bin" / "share"
    for var, sub in (("GDAL_DATA", "gdal-data"),
                     ("WINDNINJA_DATA", "windninja-data")):
        env[var] = str(share / sub)
    if proj:
        for var in ("PROJ_LIB", "PROJ_DATA"):
            env[var] = str(share / "proj")
    else:
        for var in ("PROJ_LIB", "PROJ_DATA"):
            env.pop(var, None)
    return env


# Default FARSITE 1-hr fuel-moisture tuple (verified sample block):
#  Model F1 F10 F100 FMLiveHerb FMLiveWoody
_FUEL_MOISTURE_DEFAULTS = "6 7 8 60 90 16"

# FARSITE ignition preflight -------------------------------------------------
_IGNITION_MAX_NUDGE_M = 5000.0               # refuse to teleport the seed farther
_NB_FUEL_MODELS = {0} | set(range(91, 100))  # Scott & Burgan NB1-NB9 + model 0

_DEFAULTS = {
    "fire": {"enable": True, "source": "calfire", "name": None, "year": None,
             "index": None,
             "inc": None, "lat": None, "lon": None, "crs": None, "fire_json": None,
             "origin_tolerance_m": 100.0},
    "landscape": {"enable": True, "lcp": None, "bbox": None, "mapzone": None,
                  "email": None, "version": "2024", "fuel_model": "fbfm40",
                  "resolution": 30, "dem_out": None,
                  "bbox_from": None, "bbox_margin_m": "auto"},
    "simulation": {"start": None, "end": None, "row_timezone": None,
                   "lead_days": 0, "burn_periods": []},
    "windninja": {"enable": True, "command": "", "run_root": None, "threads": 4,
                  "options": {}, "mesh_m": None},
    "weather": {"enable": True, "wxs": None, "cache_dir": None, "threads": 8,
                "elevation_tol_ft": 500},
    "farsite": {"enable": True, "command": "", "cwd": None,
                "barrier": "0", "out_base": None, "outputs_type": 2,
                "timestep": 60, "distance_res": 30, "perimeter_res": 60,
                "spot_grid_resolution": 15, "spot_probability": 0.035,
                "spot_ignition_delay": 0, "minimum_spot_distance": 30,
                "acceleration_on": 1, "fill_barriers": 0,
                "foliar_moisture_content": 100.0,
                "crown_fire_method": "ScottReinhardt", "fuel_moistures": {}},
    "realdata": {"root": None, "fire_id": None, "start_step": None,
                 "hours": None, "reference": "realdata"},
    "output": {"run_dir": None},
}

TOP_LEVEL = ("fire", "landscape", "simulation", "windninja", "weather",
             "farsite", "realdata", "output")
_SECTION_KEYS = {
    "fire": ("enable", "source", "name", "year", "index", "inc", "lat", "lon",
             "crs", "fire_json", "origin_tolerance_m"),
    "landscape": ("enable", "lcp", "bbox", "mapzone", "email", "version",
                  "fuel_model", "resolution", "dem_out",
                  "bbox_from", "bbox_margin_m"),
    "simulation": ("start", "end", "row_timezone", "lead_days", "burn_periods"),
    "windninja": ("enable", "command", "run_root", "threads", "options", "mesh_m"),
    "weather": ("enable", "wxs", "cache_dir", "threads", "elevation_tol_ft"),
    "farsite": ("enable", "command", "cwd", "barrier", "out_base",
                "outputs_type", "timestep", "distance_res", "perimeter_res",
                "spot_grid_resolution", "spot_probability", "spot_ignition_delay",
                "minimum_spot_distance", "acceleration_on", "fill_barriers",
                "foliar_moisture_content", "crown_fire_method", "fuel_moistures"),
    "realdata": ("root", "fire_id", "start_step", "hours", "reference"),
    "output": ("run_dir",),
}


def slugify(name):
    return str(name).lower().replace(" ", "-")


def split_command(s):
    """Split a [windninja]/[farsite] command string into argv tokens.

    posix=False keeps backslashes literal (Windows paths) and groups a
    double-quoted argument into one token; the enclosing quotes are then
    dropped so the quoted path becomes a single clean argv element (a path
    with spaces passed to subprocess as one argument).
    """
    return [
        t[1:-1] if len(t) > 1 and t[0] == t[-1] == '"' else t
        for t in shlex.split(s, posix=False)
    ]


def respath(v):
    """Resolve a config path against the repo root; absolute paths pass through."""
    p = Path(v)
    if p.is_absolute():
        return p
    return REPO_ROOT / p


# ingest_landscape forces this output projection, so it is the landscape CRS
# any LFPS ingestion (incl. auto-bbox) targets.
_LFPS_CRS = "EPSG:5070"


def _geometry_extent(reader, ref_shp):
    """Extent from the actual shape records, NOT the SHP header bbox.

    The header extent is advisory (the spec allows zero/stale values, and
    writers like GDAL/pyshp may leave it unset), so auto-bbox must never trust
    it - a corrupt header previously routed non-finite bounds through the CRS
    transform (lat snapped to the 90-degree pole, lon became NaN)."""
    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    n = 0
    for shp in reader.iterShapes():
        for x, y in shp.points:
            n += 1
            if not (math.isfinite(x) and math.isfinite(y)):
                die(f"auto-bbox: {ref_shp} has a non-finite vertex ({x!r}, {y!r}) - "
                    "corrupt reference perimeter")
            x0 = min(x0, x); x1 = max(x1, x)
            y0 = min(y0, y); y1 = max(y1, y)
    if n == 0 or x1 <= x0 or y1 <= y0:
        die(f"auto-bbox: {ref_shp} is empty or degenerate (no valid extent)")
    return x0, y0, x1, y1


def _expanded_projected_bounds(ref_shp, target_crs=_LFPS_CRS, margin="auto"):
    """Reference perimeter bounds, reprojected into `target_crs` and expanded.

    Returns ``(x0, y0, x1, y1)`` in `target_crs`. margin is a meter value, or
    "auto" = 10% of the perimeter's width/height per axis. Dies on a missing
    reference/.prj or a corrupt/empty extent. The extent is derived from the
    geometry records (the SHP header bbox is advisory and ignored).
    """
    import shapefile
    from pyproj import CRS, Transformer

    ref_shp = Path(ref_shp)
    if not ref_shp.is_file():
        die(f"auto-bbox needs the reference perimeter at {ref_shp} (resolve the "
            "fire first: [fire] enable=true, or reuse its fire.json)")
    prj = ref_shp.with_suffix(".prj")
    if not prj.is_file():
        die(f"auto-bbox needs a .prj CRS alongside {ref_shp}")
    try:
        ref_crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig"))
    except Exception as e:  # noqa: BLE001
        die(f"auto-bbox cannot parse {prj}: {e}")
    reader = shapefile.Reader(str(ref_shp))
    x0, y0, x1, y1 = _geometry_extent(reader, ref_shp)
    tgt = CRS.from_user_input(target_crs)
    to_tgt = Transformer.from_crs(ref_crs, tgt, always_xy=True)
    xs, ys = to_tgt.transform([x0, x1], [y0, y1])
    x0t, x1t, y0t, y1t = float(xs[0]), float(xs[1]), float(ys[0]), float(ys[1])
    if margin == "auto":
        mx = 0.1 * (x1t - x0t)
        my = 0.1 * (y1t - y0t)
    else:
        mx = my = float(margin)
    return x0t - mx, y0t - my, x1t + mx, y1t + my


def _reference_bbox(ref_shp, target_crs=_LFPS_CRS, margin="auto"):
    """WGS84 'W S E N' box bounding the reference perimeter + margin.

    margin is a meter value, or "auto" = 10% of the perimeter's width/height
    per axis (headroom so FARSITE can overestimate without hitting the
    landscape edge). Expansion happens in `target_crs` meters; the expanded
    rectangle's corners are then transformed to WGS84 for LFPS.
    """
    from pyproj import CRS
    from proj_axes import GeoProj

    x0, y0, x1, y1 = _expanded_projected_bounds(ref_shp, target_crs, margin)
    tgt = CRS.from_user_input(target_crs)
    to_geo = GeoProj(tgt, "EPSG:4326")   # axis-robust (always_xy quirks)
    lons, lats = [], []
    for px, py in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        lon, lat = to_geo.to_lonlat(px, py)
        lons.append(float(lon))
        lats.append(float(lat))
    bbox = (min(lons), min(lats), max(lons), max(lats))
    if (not all(map(math.isfinite, bbox))
            or not (-180.0 <= bbox[0] <= 180.0 and -180.0 <= bbox[2] <= 180.0)
            or not (-90.0 <= bbox[1] <= 90.0 and -90.0 <= bbox[3] <= 90.0)
            or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]):
        die(f"auto-bbox invalid WGS84 extent from {ref_shp}: {bbox}")
    return f"{bbox[0]} {bbox[1]} {bbox[2]} {bbox[3]}"


def _render_wn_value(key, value):
    """Render a TOML value the way WindNinja's config parser expects it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    die(f"windninja.options.{key} must be scalar (bool/str/int/float), "
        f"got {type(value).__name__}")


def load_config(path):
    """Load + validate a TOML config. Unknown sections/keys die (typo guard)."""
    path = Path(path)
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        die(f"--config not found: {path}")
    except tomllib.TOMLDecodeError as e:
        die(f"cannot parse {path}: {e}")
    for sec in data:
        if sec not in TOP_LEVEL:
            die(f"unknown top-level section [{sec}] in {path} "
                f"(valid: {'/'.join(TOP_LEVEL)})")
        for key in data[sec]:
            if key not in _SECTION_KEYS[sec]:
                die(f"unknown key '{key}' in [{sec}] in {path} "
                    f"(valid: {'/'.join(_SECTION_KEYS[sec])})")
    if "farsite" in data and "fuel_moistures" in data["farsite"]:
        fm = {}
        for model, value in data["farsite"]["fuel_moistures"].items():
            try:
                model = int(model)
            except (TypeError, ValueError):
                die(f"[farsite.fuel_moistures] keys must be integer fuel-model "
                    f"numbers, got {model!r}")
            if not isinstance(value, str):
                die(f"[farsite.fuel_moistures] {model} value must be a string "
                    f"tuple like '6 7 8 60 90 16', got {value!r}")
            fm[model] = value
        data["farsite"]["fuel_moistures"] = fm
    land_ = data.get("landscape", {})
    if land_.get("bbox_from") not in (None, "reference"):
        die('landscape.bbox_from must be "reference" '
            "(the only supported source)")
    m = land_.get("bbox_margin_m")
    if m is not None and not (
            m == "auto" or (isinstance(m, (int, float)) and m >= 0)):
        die('landscape.bbox_margin_m must be "auto" or a non-negative meter '
            f"value, got {m!r}")
    fire_ = data.get("fire", {})
    otol = fire_.get("origin_tolerance_m")
    if otol is not None and not (isinstance(otol, (int, float)) and otol >= 0):
        die(f"[fire] origin_tolerance_m must be a non-negative meter value, "
            f"got {otol!r}")
    source = fire_.get("source", "calfire")
    if source not in ("calfire", "realdata"):
        die(f"[fire] source must be 'calfire' or 'realdata', got {source!r}")
    rd = data.get("realdata", {})
    if source == "calfire" and any(v is not None for v in rd.values()):
        die("[realdata] is only valid with [fire] source = 'realdata'")
    if source == "realdata" and fire_.get("enable", True):
        if rd.get("root") is None:
            die("[fire] source = 'realdata' requires [realdata] root "
                "(the v5 product directory)")
        step = rd.get("start_step")
        if not (isinstance(step, int) and not isinstance(step, bool) and step >= 0):
            die("[fire] source = 'realdata' requires [realdata] start_step = "
                f"<int >= 0>, got {step!r}")
        hours = rd.get("hours")
        if hours is not None and not (
                isinstance(hours, int) and not isinstance(hours, bool)
                and hours > 0 and hours % 12 == 0):
            die(f"[realdata] hours must be a positive multiple of 12, got {hours!r}")
        reference = rd.get("reference", "realdata")
        if reference not in ("realdata", "calfire"):
            die(f"[realdata] reference must be 'realdata' or 'calfire', "
                f"got {reference!r}")
    # fill schema defaults (validated above, so only known keys remain)
    for sec, defaults in _DEFAULTS.items():
        data.setdefault(sec, {})
        for key, value in defaults.items():
            data[sec].setdefault(key, value)
    return data


def build_parser():
    p = argparse.ArgumentParser(
        prog="orchestrate.py",
        description="Chain the tools/ data-prep scripts + WindNinja + runfarsite "
                    "from a single TOML config.",
        epilog="--dry-run prints every planned subprocess argv and the full text "
               "of every file that would be written; nothing is touched.",
    )
    p.add_argument("--config", metavar="PATH", required=True,
                   help="TOML config (see config.example.toml); relative paths "
                        "resolve against the repo root")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan and generated file texts; touch nothing")
    return p


def _utc_naive(dt):
    """fire.json datetimes -> naive UTC (they are stored as UTC instants)."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def read_fire_json(path):
    """Read fire.json (calfire_ignition output); returns a normalized dict."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        die(f"cannot read fire.json: {path}: {e}")
    for k in ("name", "year"):
        if data.get(k) is None:
            die(f"fire.json {path} missing non-null '{k}'")
    return {
        "name": data["name"],
        "year": data["year"],
        "alarm_date": _utc_naive(datetime.fromisoformat(data["alarm_date"])
                                 if data.get("alarm_date") else None),
        "cont_date": _utc_naive(datetime.fromisoformat(data["cont_date"])
                                if data.get("cont_date") else None),
        "lat": data.get("lat"),
        "lon": data.get("lon"),
    }


def _open_lcp(lcp):
    import rasterio
    try:
        return rasterio.open(lcp)
    except Exception as e:  # noqa: BLE001 - surface the rasterio message verbatim
        die(f"cannot open LCP {lcp}: {e}")


def lcp_crs(cfg, lcp):
    """--crs argument for calfire_ignition: config override, else the LCP CRS."""
    if cfg["fire"].get("crs"):
        return str(cfg["fire"]["crs"])
    with _open_lcp(lcp) as ds:
        epsg = ds.crs.to_epsg()
    return f"EPSG:{epsg}" if epsg is not None else ds.crs.to_wkt()


def lcp_cell_m(cfg, lcp):
    """WindNinja mesh resolution = the LCP x-cell size (native atm must match)."""
    with _open_lcp(lcp) as ds:
        rx, ry = ds.res
    if rx != ry:
        die(f"non-square LCP cells not supported -- native atm must match the "
            f"LCP grid: {lcp} res=({rx}, {ry})")
    return float(rx)


def write_dem_band1(src_path, dem_path):
    """Extract LCP band 1 as a single-band int16 GeoTIFF for WindNinja.

    Mirrors ingest_landscape._write_dem exactly (same profile/dtype/band desc).
    """
    import rasterio
    dem_path = Path(dem_path)
    dem_path.parent.mkdir(parents=True, exist_ok=True)
    with _open_lcp(src_path) as src:
        profile = src.profile.copy()
        profile.update(count=1, dtype="int16", driver="GTiff")
        with rasterio.open(dem_path, "w", **profile) as dst:
            dst.write(src.read(1).astype("int16"), 1)
            dst.set_band_description(1, "elev")


def fuel_models(lcp):
    """Distinct int fuel models from LCP band 4 among valid cells, 0 always."""
    import numpy as np
    with _open_lcp(lcp) as ds:
        if ds.count < 4:
            die(f"LCP {lcp} has {ds.count} bands; band 4 (fuel model) required")
        band = ds.read(4)
        masks = ds.read_masks(4)
        nodata = ds.nodata
    valid = masks != 0
    if nodata is not None:
        valid &= band != nodata
    models = {int(v) for v in band[valid]}
    models.add(0)
    return sorted(models)


def wxs_to_raws(wxs_path):
    """Parse a .wxs into (RAWS_ELEVATION, rows): drop RAWS_UNITS + the header
    line, keep the remaining non-empty lines verbatim."""
    elev = None
    rows = []
    with open(wxs_path) as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            low = stripped.lower()
            if low.startswith("raws_units:"):
                continue
            if low.startswith("raws_elevation:"):
                elev = int(stripped.split(":", 1)[1].strip())
                continue
            if low.startswith("year"):   # "Year Mth Day Time ..." header
                continue
            rows.append(stripped)
    if elev is None:
        die(f"no RAWS_ELEVATION line in {wxs_path}")
    return elev, rows


def ftime(dt):
    """FARSITE local-clock instant 'M D HHMM' (sample uses unpadded M/D)."""
    return f"{dt.month} {dt.day} {dt.hour:02d}{dt.minute:02d}"


def _burn_periods_local(periods, std_off):
    """User UTC burn periods -> FARSITE per-day local "M D HHMM HHMM" lines.

    Each period is ["%Y-%m-%dT%H:%M"(,Z)] UTC instants — the same grammar as
    [simulation] start/end. Periods are converted to the fire-local STANDARD
    clock and split per local calendar day, because FARSITE burn periods are
    per-day "M D HHMM HHMM": a UTC period spanning a local midnight yields one
    entry per local day, each clamped to the day's bounds. A period ending
    exactly at local midnight is written as 2400 on the previous day.
    """
    lines = []
    for period in periods:
        if not (isinstance(period, list) and len(period) == 2):
            die(f"simulation.burn_periods entries must be [start, end] UTC "
                f"instants, got {period!r}")
        s, e = parse_utc(str(period[0])), parse_utc(str(period[1]))
        if e < s:
            die(f"simulation burn period end {e:%Y-%m-%dT%H:%M}Z before start "
                f"{s:%Y-%m-%dT%H:%M}Z")
        ls, le = s + std_off, e + std_off
        day = ls.date()
        while day <= le.date():
            day_start = datetime(day.year, day.month, day.day)
            day_end = day_start + timedelta(days=1)
            start_d, end_d = max(ls, day_start), min(le, day_end)
            if end_d > start_d:
                start_min = start_d.hour * 100 + start_d.minute
                # a segment clamped to the full local day ends at midnight ->
                # FARSITE reads that as 2400 on the current day
                end_min = 2400 if end_d == day_end \
                    else end_d.hour * 100 + end_d.minute
                lines.append(f"{day.month} {day.day} {start_min:04d} {end_min:04d}")
            day += timedelta(days=1)
    return lines


def find_wn_atm(run_root):
    """The single native WindNinja '*.atm' directly under run_root."""
    atms = sorted(respath(run_root).glob("*.atm"))
    if not atms:
        die(f"no .atm produced by WindNinja under {run_root} "
            f"(write_farsite_atm=true is injected; check the WindNinja run log)")
    if len(atms) > 1:
        die(f"ambiguous: multiple .atm under {run_root}: "
            + ", ".join(p.name for p in atms))
    return atms[0]


def ensure_ignition_burnable(lcp, ign_shp, fire_json, *,
                             max_nudge_m=_IGNITION_MAX_NUDGE_M, dry=False):
    """Pre-flight: make sure the FARSITE ignition seed sits on burnable LCP.

    A WFIGS/IRWIN seed is the real ignition point, but the LCP fuel code at that
    exact 30 m pixel can be non-burnable (NB1-9 / model 0 / nodata), in which
    case FARSITE would report no growth. When so, nudge the seed to the nearest
    burnable cell (ring expansion on LCP band 4, ), persist the moved geometry
    (the .shp file FARSITE reads) and an audit block in fire.json, and return a
    dict describing the decision. fire.json's top-level lat/lon (the weather /
    elevation anchor) is left untouched. dry=True computes and reports but
    writes nothing.
    """
    import json as _json  # noqa (module json already imported; kept explicit)
    import numpy as np
    import shapefile
    from pyproj import CRS, Transformer
    from proj_axes import GeoProj

    ign_shp = respath(ign_shp)
    fire_json = respath(fire_json)

    def _base(**kw):
        return {"seed_fuel": None, "burnable": False, "adjusted": False,
                "offset_m": None, "seed_pixel": None, "seed_latlon": None,
                "adjusted_pixel": None, "adjusted_latlon": None,
                "adjusted_fuel": None, **kw}

    reader = shapefile.Reader(str(ign_shp))
    x, y = map(float, reader.shape(0).points[0])

    with _open_lcp(lcp) as ds:
        lcp_crs = ds.crs
        band = ds.read(4)
        hgt, wid = band.shape
        nod = ds.nodata

        # reproject the seed into LCP space (identity when the CRSs match)
        prj = ign_shp.with_suffix(".prj")
        shp_crs = None
        if prj.is_file():
            try:
                shp_crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig"))
            except Exception:  # noqa: BLE001 - a broken .prj means "unknown CRS"
                shp_crs = None
        tr = Transformer.from_crs(shp_crs or lcp_crs, lcp_crs, always_xy=True)
        if shp_crs is not None:
            x, y = tr.transform(x, y)
        py, px = ds.index(x, y)
        inb = 0 <= py < hgt and 0 <= px < wid
        seed_fuel = int(band[py, px]) if inb else nod

        def _burnable(v):
            return not (v == nod or v in _NB_FUEL_MODELS)

        to_wgs = GeoProj(lcp_crs, "EPSG:4326")   # axis-robust lon/lat out
        lon, lat = to_wgs.to_lonlat(x, y)
        rec = _base(seed_fuel=seed_fuel, seed_pixel=(py, px) if inb else None,
                    seed_latlon={"lat": lat, "lon": lon})
        if _burnable(seed_fuel):
            rec["burnable"] = True
            return rec

        # nearest burnable cell: ring expansion, capped at max_nudge_m
        res = abs(ds.res[0])
        cap_px = int(max_nudge_m / res) + 1
        best = None
        for sr in range(1, cap_px + 1):
            rmin, rmax = max(0, py - sr), min(hgt, py + sr + 1)
            cmin, cmax = max(0, px - sr), min(wid, px + sr + 1)
            rrows, rcols = [], []
            for rr in range(rmin, rmax):
                for cc in (cmin, cmax - 1):
                    if cmin <= cc < cmax:
                        rrows.append(rr)
                        rcols.append(cc)
            for cc in range(cmin, cmax):
                for rr in (rmin, rmax - 1):
                    if rmin <= rr < rmax:
                        rrows.append(rr)
                        rcols.append(cc)
            if not rrows:
                continue
            rows = np.asarray(rrows, dtype=np.intp)
            cols = np.asarray(rcols, dtype=np.intp)
            vals = band[rows, cols]
            burn = np.array([_burnable(int(v)) for v in vals])
            if burn.any():
                dr = rows[burn] - py
                dc = cols[burn] - px
                k = int(np.argmin(dr * dr + dc * dc))
                best = (int(rows[burn][k]), int(cols[burn][k]))
                break
        if best is None:
            die(f"no burnable LCP cell within {max_nudge_m:.0f} m of the ignition "
                f"seed; refusing to nudge the seed farther")
        npy, npx = best
        nx2, ny2 = ds.xy(npy, npx)
        off_m = float(((nx2 - x) ** 2 + (ny2 - y) ** 2)) ** 0.5
        nlon, nlat = to_wgs.to_lonlat(nx2, ny2)
        rec = _base(seed_fuel=seed_fuel, burnable=False, adjusted=True,
                    offset_m=off_m, seed_pixel=(py, px) if inb else None,
                    seed_latlon={"lat": lat, "lon": lon},
                    adjusted_pixel=(npy, npx),
                    adjusted_latlon={"lat": nlat, "lon": nlon},
                    adjusted_fuel=int(band[npy, npx]))
        if dry:
            return rec
        # the .shp FARSITE reads: rewrite the moved seed (same fields/CRS)
        w = shapefile.Writer(str(ign_shp))
        w.shapeType = reader.shapeType
        w.fields = [f for f in reader.fields if f[0] != "DeletionFlag"]
        w.record(*list(reader.record(0)))
        w.point(nx2, ny2)
        w.close()
        # audit trail in fire.json; the weather anchor (lat/lon) is untouched
        fj = json.loads(fire_json.read_text())
        fj["ignition_adjusted"] = {
            "original": {"lat": lat, "lon": lon},
            "adjusted": {"lat": nlat, "lon": nlon},
            "offset_m": round(off_m, 1),
            "original_fuel": seed_fuel,
            "adjusted_fuel": rec["adjusted_fuel"],
        }
        fire_json.write_text(json.dumps(fj, indent=2) + "\n")
        return rec


def ensure_polygon_ignition_burnable(lcp, ign_shp, fire_json, *, dry=False):
    """Pre-flight for a POLYGON ignition seed: does it cover burnable LCP?

    realdata_ignition writes the observed start frame as a polygon (FARSITE
    ignites every cell it covers). Unlike the point seed there is nothing to
    nudge - the polygon IS the observed state - so this only counts the LCP
    band-4 cells it rasterizes onto and dies when none of them can burn
    (fuel model 0 / 91-99 / nodata): such a run would grow nothing.
    `dry` is accepted for call-site symmetry; nothing is ever written here.
    Returns {"cells", "burnable_cells", "burnable"}.
    """
    import numpy as np
    import rasterio.features
    from pyproj import CRS, Transformer
    from shapely import transform as shp_transform
    from shapely.geometry import mapping

    ign_shp = respath(ign_shp)
    geom = _rings_union(ign_shp)
    if geom is None or geom.is_empty:
        die(f"cannot read a polygon from the ignition shapefile {ign_shp}")

    prj = ign_shp.with_suffix(".prj")
    shp_crs = None
    if prj.is_file():
        try:
            shp_crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001 - a broken .prj means "unknown CRS"
            shp_crs = None

    with _open_lcp(lcp) as ds:
        tr = Transformer.from_crs(shp_crs or ds.crs, ds.crs, always_xy=True)
        if shp_crs is not None:
            geom = shp_transform(geom, lambda xy: np.column_stack(
                tr.transform(xy[:, 0], xy[:, 1])))
        mask = rasterio.features.rasterize(
            [(mapping(geom), 1)], out_shape=(ds.height, ds.width),
            transform=ds.transform, fill=0, dtype="uint8")
        fuel = ds.read(4)
        nod = ds.nodata

    cells = int(mask.sum())
    nonburn = np.isin(fuel, list(_NB_FUEL_MODELS))
    if nod is not None:
        nonburn |= fuel == nod
    burnable_cells = int(((mask == 1) & ~nonburn).sum())
    rec = {"cells": cells, "burnable_cells": burnable_cells,
           "burnable": burnable_cells > 0}
    if not rec["burnable"]:
        where = (f"the polygon covers {cells} LCP cell(s), none burnable "
                 f"(fuel model 0 / NB1-9 / nodata)")
        die(f"polygon ignition {ign_shp} cannot start a fire: {where}; "
            f"check [realdata] start_step against the LCP, or use a landscape "
            f"that covers the observed frame")
    return rec


def _rings_union(shp_path):
    """Reference perimeter as a shapely (Multi)Polygon.

    Writers normalize ring winding (pyshp writes every part CW), so holes
    cannot be recovered from sign; reconstruction is purely geometric: a ring
    strictly contained in another ring of the same record is that ring's hole,
    everything else is a separate island. Unary-union merges across records.
    Empty on no/broken geometry.
    """
    import shapefile
    from shapely.geometry import Polygon
    from shapely.geometry.polygon import orient
    from shapely.ops import unary_union

    filled = []
    for rec in shapefile.Reader(str(shp_path)).shapes():
        rings = [Polygon(list(rec.points[i:j]))
                 for i, j in zip(rec.parts, list(rec.parts[1:]) + [None])
                 if len(rec.points[i:j]) >= 4]
        rings = [orient(r, sign=1.0) for r in rings]   # valid, matched area
        if not rings:
            continue
        holes_by_host = {}
        for r in rings:
            hosts = [h for h in rings if h is not r and h.covers(r)
                     and h.area > r.area + 1e-9]
            if hosts:
                host = min(hosts, key=lambda h: h.area)
                holes_by_host.setdefault(host, []).append(r)
        for h, hs in holes_by_host.items():
            try:
                filled.append(Polygon(list(h.exterior.coords),
                                      holes=[list(o.exterior.coords) for o in hs]))
            except Exception:  # noqa: BLE001 - fall back to the plain ring
                filled.append(h)
        emitted = {id(h) for h in holes_by_host}
        emitted |= {id(o) for hs in holes_by_host.values() for o in hs}
        for r in rings:
            if id(r) not in emitted:
                filled.append(r)
    return unary_union(filled) if filled else None


def ensure_ignition_within_perimeter(fire_json, ref_shp, *,
                                     tolerance_m=100.0, plot_path=None,
                                     dry=False):
    """WFIGS origin vs CAL FIRE reference perimeter containment check.

    fire.json's top-level lat/lon is the original WFIGS anchor. Returns a dict
    {lat, lon, crs, distance_m, inside, nearest_lat, nearest_lon} or None when
    there is nothing to check (no reference/.prj). When the origin lies more
    than `tolerance_m` outside the perimeter, writes a diagnostic PNG
    (perimeter + origin + nearest boundary + distance) at plot_path unless
    dry=True, so the caller can abort showing the user where the seed sits.
    """
    import shapefile
    from pyproj import CRS
    from proj_axes import GeoProj
    from shapely.geometry import Point

    fire_json = respath(fire_json)
    ref_shp = respath(ref_shp)
    if not ref_shp.is_file():
        return None
    prj = ref_shp.with_suffix(".prj")
    if not prj.is_file():
        return None
    try:
        ref_crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - unparsable .prj means "cannot check"
        return None
    union = _rings_union(ref_shp)
    if union is None or union.is_empty:
        return None

    fj = read_fire_json(fire_json)
    lat, lon = fj["lat"], fj["lon"]
    if not (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
            and math.isfinite(lat) and math.isfinite(lon)):
        return None  # a bogus origin has nothing to check against
    to_ref = GeoProj("EPSG:4326", ref_crs)   # axis-robust (always_xy quirks)
    rec = {"lat": float(lat), "lon": float(lon),
           "crs": ref_crs.to_epsg() or ref_crs.to_string()}
    try:
        p = Point(*to_ref.transform(lon, lat))
    except Exception:  # noqa: BLE001 - out-of-domain origin, can't check
        return None
    if not (math.isfinite(float(p.x)) and math.isfinite(float(p.y))):
        return None
    boundary = union.boundary
    rec["inside"] = bool(union.covers(p))
    rec["distance_m"] = float(boundary.distance(p))
    if rec["inside"] or rec["distance_m"] <= tolerance_m:
        return rec

    nb = boundary.interpolate(boundary.project(p))
    nlon, nlat = GeoProj(ref_crs, "EPSG:4326").to_lonlat(nb.x, nb.y)
    rec["nearest_lat"], rec["nearest_lon"] = float(nlat), float(nlon)
    rec["tolerance_m"] = float(tolerance_m)
    if not dry and plot_path is not None:
        _plot_seed_vs_perimeter(union, p, nb, rec["distance_m"], plot_path,
                                ref_crs, fj)
    return rec


def _plot_seed_vs_perimeter(union, origin, nearest, dist_m, out_png, ref_crs,
                            fj):
    """PNG: reference perimeter + WFIGS origin + nearest boundary + distance."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    name = str(fj.get("name") or "fire").upper()
    epsg = ref_crs.to_epsg()
    crs_lab = f"EPSG:{epsg}" if epsg else "projected m"
    bx0, by0, bx1, by1 = union.bounds
    span = max(bx1 - bx0, by1 - by0, 1.0)
    mx = span * 0.06

    fig, ax = plt.subplots(figsize=(11, 9), dpi=110)
    polys = union.geoms if union.geom_type == "MultiPolygon" else [union]
    for poly in polys:
        for ring in [poly.exterior] + list(poly.interiors):
            xs, ys = ring.xy
            ax.fill(xs, ys, "#d9d9d9", edgecolor="red", lw=1.1, zorder=2)
    ax.plot(origin.x, origin.y, "*", ms=26, color="magenta", mec="black",
            zorder=5, label="WFIGS point of origin")
    ax.plot(nearest.x, nearest.y, "s", ms=9, color="darkgreen", mec="black",
            zorder=5, label=f"nearest perimeter point ({dist_m:.0f} m)")
    ax.plot([origin.x, nearest.x], [origin.y, nearest.y], "k--", lw=1,
            alpha=0.7, zorder=4)
    ax.set_xlim(bx0 - mx, bx1 + 2 * mx)
    ax.set_ylim(min(by0, origin.y) - mx, max(by1, origin.y) + 2 * mx)
    ax.set_aspect("equal")
    ax.grid(True, alpha=0.3)
    ax.set_xlabel(f"{crs_lab} easting (m)")
    ax.set_ylabel(f"{crs_lab} northing (m)")
    ax.legend(loc="upper left", fontsize=8.5, framealpha=0.9)
    ax.set_title(f"{name} {fj.get('year', '')}: WFIGS ignition is "
                 f"{dist_m:.0f} m outside the CAL FIRE reference perimeter\n"
                 f"origin ({fj.get('lat', float('nan')):.5f}, "
                 f"{fj.get('lon', float('nan')):.5f})")
    fig.tight_layout()
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, facecolor="white")
    plt.close(fig)


class Runner:
    """Sequential pipeline over one config; stages are individually resumable."""

    def __init__(self, cfg, *, dry=False):
        self.cfg = cfg
        self.dry = dry
        # resolved paths/state, filled by the stages in order
        self.run_dir = None
        self.slug = None
        self.lcp = None
        self.dem = None
        self.wind_root = None
        self.cache_dir = None
        self.wxs_path = None
        self.ign_shp = None
        self.atm_path = None
        self.utc_start = self.utc_end = None
        self.lead_start = None
        self.local_start = self.local_end = None
        self.std_off = timedelta(0)
        self.tz_name = None
        self._anchor = None
        self.wxs = None
        self.out_base = None

    # ------------------------------------------------------------------ io --
    def run_cmd(self, stage, argv, *, cwd=None, native=False, proj=True):
        argv = [str(a) for a in argv]
        cwd = cwd or REPO_ROOT
        if self.dry:
            print(f"\n[stage: {stage}] planned argv (dry-run, not executed):\n"
                  f"  {' '.join(argv)}   (cwd: {cwd})")
            return
        print(f"\n[stage: {stage}]")
        print(f"  $ {' '.join(argv)}   (cwd: {cwd})")
        # native binaries get exactly the data env they need: runfarsite the
        # repo's bundled GDAL/PROJ (its 3.11-era DLL stack), WindNinja only
        # GDAL/WindNinja data (it finds its own proj.db). The Python stages
        # deliberately must NOT see PROJ_LIB/PROJ_DATA (a stray value breaks
        # conda pyproj transforms).
        r = subprocess.run(argv, cwd=cwd,
                           env=_native_env(proj=proj) if native else None)
        if r.returncode != 0:
            die(f"stage '{stage}' failed (rc={r.returncode}): {' '.join(argv)}")

    def write_file(self, path, content, *, what):
        path = Path(path)
        if self.dry:
            print(f"\n[stage: farsite-assemble] would write {what}: "
                  f"{path.resolve()}\n{'-' * 72}\n{content.rstrip(chr(10))}\n"
                  f"{'-' * 72}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def stage(self, name):
        print(f"\n[{name}]")

    # ------------------------------------------------------------- paths ----
    def init_paths(self):
        """Resolve run_dir + slug before the first stage (landscape needs the
        slug for the default DEM name; the fire stage pins the run dir)."""
        fire = self.cfg["fire"]
        out = self.cfg["output"].get("run_dir")
        if out:
            run_dir = respath(out)
        elif fire["enable"]:
            name = fire["name"] or die("fire.enable=true requires [fire] name")
            year = fire["year"] or die("fire.enable=true requires [fire] year "
                                       "(pins the run dir and calfire's "
                                       "disambiguation)")
            run_dir = REPO_ROOT / (
                f"FireBehaviorModels/SampleData/{year}_{slugify(name)}"
                f"{'-realdata' if fire['source'] == 'realdata' else ''}")
        else:
            fj = fire["fire_json"] or die("fire.enable=false requires [fire] fire_json")
            run_dir = respath(fj).parent
        if fire["enable"]:
            slug = slugify(fire["name"])
        else:
            fj = respath(fire["fire_json"])
            slug = slugify(read_fire_json(fj)["name"]) if fj.is_file() else "run"
        self.run_dir = run_dir
        self.slug = slug
        self.wind_root = respath(self.cfg["windninja"].get("run_root")) \
            if self.cfg["windninja"].get("run_root") else run_dir / "windroot"
        default_cache = REPO_ROOT / "FireBehaviorModels/.cache/hrrr"
        self.cache_dir = respath(self.cfg["weather"].get("cache_dir")) \
            if self.cfg["weather"].get("cache_dir") else default_cache
        self.wxs_path = run_dir / f"{slug}-hrrr.wxs"
        print(f"run dir: {run_dir}")
        print(f"wind root: {self.wind_root}")

    # ---------------------------------------------------------- stage 3 ----
    def stage_landscape(self):
        """LCP (FARSITE) + single-band DEM (WindNinja)."""
        land = self.cfg["landscape"]
        dem_from_cfg = respath(land["dem_out"]) if land.get("dem_out") else None
        dem = dem_from_cfg or self.run_dir / f"{self.slug}-dem.tif"
        name = "landscape"
        if not land["enable"]:
            lcp = land["lcp"] or die("landscape.enable=false requires [landscape] lcp")
            lcp = respath(lcp)
            if not lcp.is_file():
                die(f"[landscape] lcp not found: {lcp}")
            self.stage(name)
            print(f"landscape disabled (enable=false); reusing LCP {lcp.resolve()}")
        else:
            mapzone = land.get("mapzone")
            if land.get("bbox_from"):
                if mapzone is not None or land.get("bbox"):
                    die("landscape.enable=true: give exactly one of "
                        "bbox / mapzone / bbox_from")
                bbox = _reference_bbox(
                    self.run_dir / "reference_perimeter.shp",
                    _LFPS_CRS,
                    land.get("bbox_margin_m", "auto") or "auto")
            else:
                bbox = land.get("bbox")
                if (bbox is None) == (mapzone is None):
                    die("landscape.enable=true requires exactly one of "
                        "[landscape] bbox or mapzone")
            email = land.get("email") or die("landscape.enable=true requires "
                                             "[landscape] email (LFPS requester)")
            argv = [sys.executable, str(TOOL_DIR / "ingest_landscape.py")]
            if bbox is not None:
                argv += ["--bbox", str(bbox)]
            else:
                argv += ["--mapzone", str(mapzone)]
            argv += ["--email", str(email), "--version", str(land["version"]),
                     "--fuel-model", str(land["fuel_model"]),
                     "--resolution", str(land["resolution"]),
                     "--out", str(self.run_dir / "landscape")]
            if dem_from_cfg is not None:
                argv += ["--dem-out", str(dem_from_cfg)]
            self.run_cmd(name, argv)
            lcp = self.run_dir / "landscape.tif"
        self.lcp = lcp
        self.dem = dem
        # WindNinja elevation: configured dem_out, else extract LCP band 1
        if dem_from_cfg is not None:
            print(f"DEM: {dem.resolve()}")
        elif self.dry:
            print(f"DEM: {dem} (band-1 elevation will be extracted from the "
                  f"LCP on a real run)")
        else:
            if not dem.is_file():
                self.stage("landscape: extract DEM")
                write_dem_band1(lcp, dem)
                print(f"DEM: extracted LCP band 1 -> {dem}")
            else:
                print(f"DEM: {dem} (already present)")
        if lcp.is_file():
            with _open_lcp(lcp) as ds:
                epsg = ds.crs.to_epsg()
                print(f"LCP: {lcp.resolve()} ({ds.count} bands, crs "
                      f"{'EPSG:' + str(epsg) if epsg else ds.crs}, res "
                      f"{ds.res[0]}/{ds.res[1]} m)")

    # ----------------------------------------------------------- stage 4 ----
    def stage_fire(self):
        """Ignition shapefile seed + fire.json; then read fire.json fields.

        [fire] source picks the producer: "calfire" (FRAP+WFIGS point seed) or
        "realdata" (v5 product frame -> polygon ignition); both write the same
        ignition.shp / reference_perimeter.shp / fire.json contract.
        """
        fire = self.cfg["fire"]
        name = "fire"
        if fire["enable"]:
            if self.cfg["fire"].get("crs"):
                crs = str(self.cfg["fire"]["crs"])
            elif self.lcp and Path(self.lcp).is_file():
                crs = lcp_crs(self.cfg, self.lcp)
            else:
                # auto-bbox (bbox_from): the LFPS landscape about to be
                # ingested is EPSG:5070 but does not exist yet on this pass.
                crs = _LFPS_CRS
            if fire["source"] == "realdata":
                rd = self.cfg["realdata"]
                argv = [sys.executable, str(TOOL_DIR / "realdata_ignition.py"),
                        "--real-data", str(respath(rd["root"])),
                        "--fire-name", str(fire["name"]),
                        "--year", str(fire["year"]),
                        "--start-step", str(int(rd["start_step"]))]
                if rd.get("fire_id"):
                    argv += ["--fire-id", str(rd["fire_id"])]
                if fire.get("inc"):
                    argv += ["--inc", str(fire["inc"])]
                if rd.get("hours") is not None:
                    argv += ["--hours", str(int(rd["hours"]))]
                if rd.get("reference") == "calfire":
                    argv += ["--reference-source", "calfire"]
                    if fire.get("index") is not None:
                        argv += ["--calfire-index", str(fire["index"])]
                if self.cfg["simulation"].get("row_timezone"):
                    argv += ["--row-timezone",
                             str(self.cfg["simulation"]["row_timezone"])]
                if fire.get("lat") is not None and fire.get("lon") is not None:
                    argv += ["--lat", f"{fire['lat']:.6f}",
                             "--lon", f"{fire['lon']:.6f}"]
            else:
                argv = [sys.executable, str(TOOL_DIR / "calfire_ignition.py"),
                        "--fire-name", str(fire["name"]),
                        "--year", str(fire["year"])]
                if fire.get("index") is not None:
                    argv += ["--index", str(fire["index"])]
                if fire.get("inc"):
                    argv += ["--inc", str(fire["inc"])]
                if fire.get("lat") is not None and fire.get("lon") is not None:
                    argv += ["--lat", f"{fire['lat']:.6f}", "--lon", f"{fire['lon']:.6f}"]
            argv += ["--crs", crs, "--out-dir", str(self.run_dir)]
            self.run_cmd(name, argv)
            fire_json = self.run_dir / "fire.json"
        else:
            fire_json = respath(fire["fire_json"])
            if not fire_json.is_file():
                die(f"[fire] fire_json not found: {fire_json}")
        self.stage(name)
        print(f"fire.json: {fire_json.resolve()}")
        if not fire_json.is_file():
            if self.dry:
                print("[dry-run] fire.json not present yet (fire stage not "
                      "executed); using [fire]/[simulation] config values")
                return None
            die(f"fire.json not produced: {fire_json} (fire stage failed?)")
        return read_fire_json(fire_json)

    def ignition_shp(self):
        """FARSITE ignition seed: fire-stage output, else the fire.json dir."""
        if self.cfg["fire"]["enable"]:
            return self.run_dir / "ignition.shp"
        return respath(self.cfg["fire"]["fire_json"]).parent / "ignition.shp"

    # ----------------------------------------------------------- stage 5 ----
    def stage_window(self, fj):
        """Whole-hour UTC window + fire-local standard IANA clock."""
        sim = self.cfg["simulation"]
        when = fj["alarm_date"] if fj is not None else None
        utc_start = parse_utc(sim["start"]) if sim.get("start") else when
        if utc_start is None:
            die("no [simulation] start and fire.json has no alarm_date; "
                "set [simulation] start = <UTC whole hour YYYY-MM-DDTHH:MM>")
        cont = fj["cont_date"] if fj is not None else None
        utc_end = parse_utc(sim["end"]) if sim.get("end") else cont
        if utc_end is None:
            die("missing simulation end: fire.json has no cont_date and "
                "[simulation] end is not set; set [simulation] end = "
                "<UTC whole hour YYYY-MM-DDTHH:MM>")
        if utc_end < utc_start:
            die(f"[simulation] end {utc_end:%Y-%m-%dT%H:%M} is before start "
                f"{utc_start:%Y-%m-%dT%H:%M}")
        lat = None
        lon = None
        if fj is not None and fj["lat"] is not None and fj["lon"] is not None:
            lat, lon = fj["lat"], fj["lon"]
        if lat is None and self.cfg["fire"].get("lat") is not None \
                and self.cfg["fire"].get("lon") is not None:
            lat, lon = self.cfg["fire"]["lat"], self.cfg["fire"]["lon"]
        self._anchor = (lat, lon)
        zi, std_off = resolve_timezone(sim["row_timezone"], lat, lon)
        self.utc_start, self.utc_end = utc_start, utc_end
        self.local_start = utc_start + std_off
        self.local_end = utc_end + std_off
        self.std_off = std_off
        self.tz_name = sim["row_timezone"] or zi.key
        self.lead_start = utc_start - timedelta(days=sim.get("lead_days", 0))
        self.stage("window")
        print(f"window: {utc_start:%Y-%m-%dT%H:%M}Z .. {utc_end:%Y-%m-%dT%H:%M}Z"
              f"  (local {self.local_start:%Y-%m-%d %H:%M} .. "
              f"{self.local_end:%Y-%m-%d %H:%M} {self.tz_name}, "
              f"std_off {std_off})")
        if sim.get("lead_days"):
            print(f"fuel-conditioning lead: {sim['lead_days']} day(s) prepended "
                  f"({self.lead_start:%Y-%m-%dT%H:%M}Z .. {utc_start:%Y-%m-%dT%H:%M}Z)")

    # ---------------------------------------------------------- stage 6 ----
    def stage_windninja(self):
        """WindNinja CLI cfg; decisions, first match wins:
        1) pairs present -> reuse (resume path; no cfg write)
        2) enable=false -> skip entirely
        3) no pairs -> write cfg (optionally run / hand-off)."""
        wn = self.cfg["windninja"]
        opts = dict(wn.get("options") or {})
        pairs = scan_frames(self.wind_root) if self.wind_root.is_dir() else {}
        if pairs:
            self.stage("windninja")
            print(f"reusing {len(pairs)} terrain-resolved wind pairs under "
                  f"{self.wind_root.resolve()}")
            return
        if not wn["enable"]:
            self.stage("windninja")
            print("windninja disabled (enable=false); the .atm delivery is "
                  "checked by the atmosphere stage")
            return
        # write the cfg
        self.stage("windninja")
        if not isinstance(opts.get("initialization_method"), str) \
                or not opts["initialization_method"]:
            die("windninja.options.initialization_method is required "
                "(e.g. initialization_method = \"wxModelInitialization\")")
        cell_m = lcp_cell_m(self.cfg, self.lcp) if self.lcp.is_file() \
            else float(self.cfg["landscape"].get("resolution", 30))
        mesh = wn.get("mesh_m")
        eff_mesh = cell_m if mesh is None else float(mesh)
        lines = [f"{k} = {_render_wn_value(k, v)}" for k, v in opts.items()]
        lines += [
            f"elevation_file = {self.dem.resolve()}",
            f"output_path = {self.wind_root.resolve()}",
            f"time_zone = {self.tz_name}",
            f"num_threads = {wn['threads']}",
            "write_ascii_output = true",
            "write_farsite_atm = true",
            f"mesh_resolution = {eff_mesh:g}",
            "units_mesh_resolution = m",
        ]
        if mesh is not None:
            print(f"  wind mesh override: mesh_resolution = {eff_mesh:g} m "
                  f"(LCP cell {cell_m:g} m); FARSITE regrids the winds onto "
                  f"the landscape internally")
        # WindNinja >= 4.0 PASTCAST runs need a start/stop window (not
        # forecast_duration); derive it from [simulation] on the injected
        # fire-local clock so the user needn't duplicate the window. Standalone
        # (non-PASTCAST) models keep forecast_duration/user options.
        wx_type = str(opts.get("wx_model_type", ""))
        if wx_type.startswith("PASTCAST-") and not any(
                k in opts for k in ("start_year", "start_month", "start_day",
                                    "start_hour", "start_minute")):
            ls, le = self.local_start, self.local_end
            lines += [
                f"start_year = {ls.year}", f"start_month = {ls.month}",
                f"start_day = {ls.day}", f"start_hour = {ls.hour}",
                f"start_minute = {ls.minute}",
                f"stop_year = {le.year}", f"stop_month = {le.month}",
                f"stop_day = {le.day}", f"stop_hour = {le.hour}",
                f"stop_minute = {le.minute}",
            ]
        cfg_path = self.wind_root / f"{self.slug}.cfg"
        self.write_file(cfg_path, "\n".join(lines) + "\n", what="WindNinja cfg")
        command = str(wn["command"]).strip()
        if command:
            if self.dry:
                print(f"[dry-run] windninja.command set; would run: "
                      f"{command} {cfg_path}"
                      f" (pair verification skipped in dry-run)")
                return
            self.run_cmd("windninja", [*split_command(command), str(cfg_path)],
                         native=True, proj=False)
            if not scan_frames(self.wind_root):
                die(f"no pairs produced under {self.wind_root} after running "
                    f"{command}; run WindNinja manually and re-run")
        else:
            print(f"WindNinja config written: {cfg_path.resolve()}")
            print(f"run manually, then re-run this orchestrator with the same "
                  f"--config (it resumes automatically):")
            print(f"  {command or 'WindNinja_cli'} {cfg_path.resolve()}")
            print("WindNinja not invoked (windninja.command empty); run the "
                  "command above, then re-run this orchestrator with the same "
                  "--config - it resumes automatically. The atmosphere stage "
                  "below is the pause point: it fails until the .atm exists.")

    # ----------------------------------------------------------- stage 7 ----
    def stage_atm(self):
        """Locate + integrity-check the native WindNinja .atm."""
        self.stage("atm")
        if self.dry:
            atms = sorted(respath(self.wind_root).glob("*.atm"))
            if not atms:
                print(f"find_wn_atm: none under {self.wind_root.resolve()} "
                      f"(write_farsite_atm=true is injected; check the WindNinja "
                      f"run log)")
                print("[dry-run] this fails a real run until WindNinja has "
                      "produced a .atm (the declared pause point)")
                self.atm_path = self.wind_root / "windninja.atm"   # placeholder
                return
            if len(atms) > 1:
                print(f"[dry-run] ambiguous .atm under {self.wind_root.resolve()}: "
                      + ", ".join(p.name for p in atms))
            atm = atms[0]
        else:
            atm = find_wn_atm(self.wind_root)
        self.atm_path = atm
        print(f"atm: {atm.resolve()}")
        n_rows, n_ok, missing, corrupt = verify_atm(atm)
        if missing or corrupt:
            die(f"atm integrity failed: {len(missing)} missing + {len(corrupt)} "
                f"corrupt grid(s) under {atm.parent} - re-copy the grids from a "
                f"clean generation and re-run")
        print(f"atm verified: {n_rows} rows, {n_ok} grids OK")

    # ----------------------------------------------------------- stage 8 ----
    def stage_weather(self):
        """HRRR -> .wxs (or reuse an existing wxs when weather.enable=false)."""
        wea = self.cfg["weather"]
        name = "weather"
        if wea["enable"]:
            argv = [sys.executable, str(TOOL_DIR / "hrrr_to_wxs.py"),
                    "--dem", str(self.lcp),
                    "--start", f"{self.utc_start:%Y-%m-%dT%H:%M}Z",
                    "--end", f"{self.utc_end:%Y-%m-%dT%H:%M}Z",
                    "--row-timezone", self.tz_name,
                    "--run-root", str(self.wind_root),
                    "--cache-dir", str(self.cache_dir),
                    "--lead-days", str(self.cfg["simulation"].get("lead_days", 0)),
                    "--elevation-tol-ft", str(wea.get("elevation_tol_ft", 500)),
                    "--threads", str(wea.get("threads", 8)),
                    "--out", str(self.wxs_path)]
            anchor = self._anchor
            if anchor is not None and anchor[0] is not None and anchor[1] is not None:
                argv += ["--lat", f"{anchor[0]:.6f}", "--lon", f"{anchor[1]:.6f}"]
            self.run_cmd(name, argv)
            wxs = self.wxs_path
        else:
            wxs = wea["wxs"] or die("weather.enable=false requires [weather] wxs")
            wxs = respath(wxs)
            if not wxs.is_file():
                die(f"[weather] wxs not found: {wxs}")
            print(f"[{name}] weather disabled (enable=false); reusing wxs "
                  f"{wxs.resolve()}")
        self.wxs = wxs
        return wxs

    # ------------------------------------------------------------ stage 9 ----
    def _farsite_paths(self):
        """The run dir's `-FarsiteInputs`/`-FarsiteCmd` path pair (both the
        create and the read mode derive their files from the same slug)."""
        return (self.run_dir / f"{self.slug}-FarsiteInputs.txt",
                self.run_dir / f"{self.slug}-FarsiteCmd.txt")

    def stage_assemble(self):
        """FARSITE inputs file + command file."""
        self.stage("farsite-assemble")
        sim = self.cfg["simulation"]
        far = self.cfg["farsite"]
        # wxs -> RAWS block
        if Path(self.wxs).is_file():
            raws_elev, rows = wxs_to_raws(self.wxs)
        elif self.dry:
            raws_elev, rows = 0, []
            print(f"[dry-run] wxs not present yet ({self.wxs}); RAWS rows "
                  f"are filled by the weather stage on a real run")
        else:
            die(f"weather .wxs missing: {self.wxs} (weather stage must run "
                f"or [weather] wxs must point at an existing file)")
        # fuel-moisture block: distinct band-4 models (+0), sample defaults
        overrides = dict(far.get("fuel_moistures") or {})
        if self.lcp.is_file():
            models = fuel_models(self.lcp)
        elif self.dry:
            print(f"[dry-run] LCP not produced yet ({self.lcp}); fuel-model "
                  f"block will carry its distinct band-4 values on a real run")
            models = sorted({0} | set(overrides))
        else:
            die(f"LCP not found for the fuel-moisture block: {self.lcp}")
        lines = [f"FUEL_MOISTURES_DATA: {len(models)}"]
        for m in models:
            if m in overrides:
                lines.append(f"{m} {overrides[m]}")
            else:
                lines.append(f"{m} {_FUEL_MOISTURE_DEFAULTS}")
        lines += [
            f"FARSITE_TIMESTEP: {far['timestep']}",
            f"FARSITE_DISTANCE_RES: {far['distance_res']}",
            f"FARSITE_PERIMETER_RES: {far['perimeter_res']}",
            f"FARSITE_SPOT_GRID_RESOLUTION: {far['spot_grid_resolution']}",
            f"FARSITE_SPOT_PROBABILITY: {far['spot_probability']}",
            f"FARSITE_SPOT_IGNITION_DELAY: {far['spot_ignition_delay']}",
            f"FARSITE_MINIMUM_SPOT_DISTANCE: {far['minimum_spot_distance']}",
            f"FARSITE_ACCELERATION_ON: {far['acceleration_on']}",
            f"FARSITE_FILL_BARRIERS: {far['fill_barriers']}",
        ]
        periods = sim.get("burn_periods") or []
        if periods:
            local_periods = _burn_periods_local(periods, self.std_off)
            lines.append(f"FARSITE_BURN_PERIODS: {len(local_periods)}")
            lines.extend(local_periods)
        lines += [
            f"FARSITE_START_TIME: {ftime(self.local_start)}",
            f"FARSITE_END_TIME: {ftime(self.local_end)}",
            f"FOLIAR_MOISTURE_CONTENT: {far['foliar_moisture_content']}",
            f"CROWN_FIRE_METHOD: {far['crown_fire_method']}",
            f"RAWS_ELEVATION: {raws_elev}",
            "RAWS_UNITS: English",
            f"RAWS: {len(rows)}",
            *rows,
            f"FARSITE_ATM_FILE: {self.atm_path.resolve() if not self.dry else self.atm_path}",
        ]
        inputs_path, cmd_path = self._farsite_paths()
        self.write_file(inputs_path, "\n".join(lines) + "\n", what="FARSITE inputs file")
        # command file: single line, all fields absolute
        out_base = respath(far["out_base"]) if far.get("out_base") \
            else self.run_dir / "farsite-out" / self.slug
        cmd_line = " ".join([
            str(self.lcp.resolve()), str(inputs_path.resolve()),
            str(self.ignition_shp().resolve()), str(far.get("barrier", "0")),
            str(out_base.resolve()), str(far["outputs_type"])])
        if not self.dry:
            out_base.parent.mkdir(parents=True, exist_ok=True)
        self.write_file(cmd_path, cmd_line + "\n", what="FARSITE command file")
        print(f"out base: {out_base.resolve()}")
        self.out_base = out_base
        return inputs_path, cmd_path

    # ------------------------------------------------------- stage 9b ----
    def stage_read(self):
        """FARSITE read mode (enable=false): locate + verify the prior
        -FarsiteInputs/-FarsiteCmd and hand them to runfarsite unchanged.

        Nothing is created or touched; unlike the windy-create path this
        fails loudly when the files to reuse are missing so a read of nothing
        can't masquerade as a run."""
        self.stage("farsite-read")
        inputs_path, cmd_path = self._farsite_paths()
        if self.dry:
            print(f"[dry-run] read mode: would reuse {inputs_path.name} + "
                  f"{cmd_path.name} without writing")
            return inputs_path, cmd_path
        if not cmd_path.is_file():
            die(f"read mode ([farsite] enable=false): no existing FARSITE "
                f"command file at {cmd_path}; run once with enable=true to "
                "create it")
        if not inputs_path.is_file():
            die(f"read mode ([farsite] enable=false): no existing FARSITE "
                f"inputs file at {inputs_path}; run once with enable=true to "
                "create it")
        try:
            fields = shlex.split(cmd_path.read_text().strip())
        except (OSError, ValueError):
            fields = []
        if len(fields) >= 2:
            listed = respath(fields[1])
            if not listed.is_file():
                die(f"read mode: {cmd_path.name} references inputs "
                    f"{listed}, which is missing ({listed})")
        print(f"read mode: reusing {inputs_path.name} + {cmd_path.name} "
              "(no assembly; existing files left unchanged)")
        return inputs_path, cmd_path

    # ----------------------------------------------------------- stage 10 ---
    def stage_run(self, cmd_path):
        """Invoke runfarsite when [farsite] command is set.

        The inputs/cmd files come from stage_assemble (enable=true, created)
        or stage_read (enable=false, existing); whether runfarsite actually
        runs is decided here by command, like [windninja] command."""
        far = self.cfg["farsite"]
        command = str(far.get("command") or "").strip()
        if not command:
            print("\n[stage: farsite-run] [farsite] command empty: runfarsite "
                  "not invoked (write/read the files only - run the "
                  "-FarsiteCmd.txt yourself, or set [farsite] command)")
            return
        cwd = respath(far["cwd"]) if far.get("cwd") else REPO_ROOT
        self.run_cmd("farsite-run",
                     [*split_command(command), str(cmd_path)], cwd=cwd,
                     native=True)
        base = self.out_base
        if base is None:
            try:                       # read mode: out base lives in the cmd file
                fields = shlex.split(Path(cmd_path).read_text().strip())
                if len(fields) >= 5:
                    base = respath(fields[4])
            except (OSError, ValueError):
                pass
        print(f"farsite done; outputs base: {base or cmd_path}")

    # ---------------------------------------------------- stage 4b ----
    def stage_ignition(self):
        """Pre-flight: keep the FARSITE ignition seed on burnable LCP.

        WFIGS/IRWIN seeds are real ignition points, but the LCP fuel code at the
        exact 30 m pixel can be non-burnable (urban/water/nodata); FARSITE would
        then report no growth. Nudge to the nearest burnable cell (notified +
        recorded in fire.json). The weather/elevation anchor stays at the
        original WFIGS coordinate.

        The seed's shape type picks the fuel check: a POINT seed may be nudged
        to the nearest burnable cell, a POLYGON seed (realdata_ignition's
        observed start frame) is only counted and never moved.
        """
        self.stage("farsite-ignition")
        lcp = Path(self.lcp) if self.lcp else None
        ign = self.ignition_shp()
        fire_json = self.run_dir / "fire.json"
        if not (lcp and lcp.is_file() and ign.is_file() and fire_json.is_file()):
            print("skip: need LCP + ignition.shp + fire.json")
            return
        # 0) WFIGS-origin containment sanity check (before the fuel nudge, so
        #    it tests the true origin). A seed well outside the mapped final
        #    perimeter is a WFIGS/FRAP data mismatch (e.g. POST 2024 ~2.3 km
        #    off), not something to auto-heal: die pointing at a PNG so the
        #    user can see origin-vs-perimeter at a glance.
        ref_shp = self.run_dir / "reference_perimeter.shp"
        if not self.cfg["fire"]["enable"]:
            fj_src = self.cfg["fire"]["fire_json"]
            ref_shp = respath(fj_src).parent / "reference_perimeter.shp" \
                if fj_src else ref_shp
        try:
            prc = ensure_ignition_within_perimeter(
                fire_json, ref_shp,
                tolerance_m=float(self.cfg["fire"]["origin_tolerance_m"]),
                plot_path=self.run_dir / "ignition_outside_perimeter.png",
                dry=self.dry)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 - a failed check shouldn't stop the run
            print(f"ignition perimeter check skipped: {e}")
            prc = None
        if prc is not None and not prc.get("inside") \
                and prc["distance_m"] > prc.get("tolerance_m", 100.0):
            png = self.run_dir / "ignition_outside_perimeter.png"
            tol = prc.get("tolerance_m", 100.0)
            why = (f"WFIGS origin ({prc['lat']:.6f}, {prc['lon']:.6f}) is "
                   f"{prc['distance_m']:.0f} m outside the CAL FIRE reference "
                   f"perimeter (nearest point "
                   f"{prc['nearest_lon']:.6f}, {prc['nearest_lat']:.6f}).")
            if self.dry:
                print(f"[dry-run] {why}")
                print(f"[dry-run] real run would write {png.resolve()} and abort: "
                      f"set [fire] lat/lon to a verified origin, or raise "
                      f"[fire] origin_tolerance_m (now {tol:g} m)")
            else:
                die(f"{why}\n"
                    f"Tolerance is [fire] origin_tolerance_m = {tol:g} m. Set "
                    f"[fire] lat/lon from a field-verified origin, or raise the "
                    f"tolerance.\n"
                    f"See the seed-vs-perimeter map: {png.resolve()}")
        import shapefile
        try:
            shape_type = shapefile.Reader(str(ign)).shapeType
        except Exception as e:  # noqa: BLE001 - unreadable .shp can't be checked
            print(f"ignition burnability preflight skipped: {e}")
            return
        polygon = shape_type in (shapefile.POLYGON, shapefile.POLYGONZ)
        try:
            if polygon:
                rec = ensure_polygon_ignition_burnable(lcp, ign, fire_json,
                                                       dry=self.dry)
            else:
                rec = ensure_ignition_burnable(lcp, ign, fire_json, dry=self.dry)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 - a failed preflight shouldn't stop the run
            print(f"ignition burnability preflight skipped: {e}")
            return
        if polygon:
            print(f"polygon ignition: {rec['burnable_cells']} burnable LCP cells "
                  f"of {rec['cells']}; geometry unchanged")
            return
        if rec["burnable"]:
            print(f"ignition seed cell burnable (fuel {rec['seed_fuel']}); no adjustment")
            return
        s = rec["seed_latlon"] or {}
        a = rec["adjusted_latlon"] or {}
        orig = f"({s['lat']:.6f}, {s['lon']:.6f})" if s.get("lat") is not None else "n/a"
        print(f"ignition seed fuel {rec['seed_fuel']} is non-burnable; "
              f"nudging {rec['offset_m']:.0f} m to fuel {rec['adjusted_fuel']} at "
              f"({a['lat']:.6f}, {a['lon']:.6f})")
        print(f"  original WFIGS seed: {orig}")
        if self.dry:
            print("[dry-run] would rewrite ignition.shp and record fire.json "
                  "'ignition_adjusted' on a real run")

    # ---------------------------------------------------------------- run ---
    def run(self):
        self.init_paths()
        if self.cfg["landscape"].get("bbox_from"):
            # auto-bbox derives the LFPS box from the reference perimeter, so
            # the fire must resolve first; its seed CRS targets the EPSG:5070
            # landscape that stage_landscape is about to produce.
            fj = self.stage_fire()
            self.stage_landscape()
        else:
            self.stage_landscape()
            fj = self.stage_fire()
        self.stage_ignition()
        self.stage_window(fj)
        self.stage_windninja()
        self.stage_atm()
        self.stage_weather()
        if self.cfg["farsite"]["enable"]:
            inputs_path, cmd_path = self.stage_assemble()   # create the files
        else:
            inputs_path, cmd_path = self.stage_read()       # reuse existing
        self.stage_run(cmd_path)                            # command gates runfarsite
        print("\ndone")


def main(argv=None):
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    runner = Runner(cfg, dry=args.dry_run)
    if args.dry_run:
        print(f"orchestrate --dry-run for {args.config}")
    runner.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
